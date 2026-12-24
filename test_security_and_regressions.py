#!/usr/bin/env python3
"""
Repository-wide Security, Performance, Logic Regression & Static Guardrail Suite
================================================================================
Verifies fixes for security vulnerabilities, performance bugs, and reliability edge
cases across the entire NAS Game Updater codebase, and enforces static AST/syntax
invariants to prevent future regressions.
"""

from __future__ import annotations

import ast
import gzip
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent
for _p in (REPO_ROOT, REPO_ROOT / "cockpit", REPO_ROOT / "cockpit-incus", REPO_ROOT / "steamcmd", REPO_ROOT / "hoyo_sophon", REPO_ROOT / "fco"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import nas_common as nc
import win_redirects as wr
import merge_clone_changes as mcc
import watch_clones as wc
import maintenance_mount as mm
import storage_manager as sm
import nas_cockpit_api as cockpit_api
import incus_cockpit_api as incus_api
import update_steam_library as usl
import steam_store as ss
from hoyo_nas import api as hoyo_api, backends as hoyo_backends, engine as hoyo_engine, scanner as hoyo_scanner


class StaticSecurityGuardrailsTests(unittest.TestCase):
    """Repository-wide AST and syntax checks to prevent dangerous patterns from entering main."""

    def test_no_dangerous_python_calls_or_shell_true_in_production_code(self) -> None:
        violations: list[str] = []
        for py_path in sorted(REPO_ROOT.rglob("*.py")):
            if py_path.name.startswith("test_"):
                continue
            rel = py_path.relative_to(REPO_ROOT)
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(rel))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn = ast.unparse(node.func)
                    for kw in node.keywords:
                        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                            violations.append(f"{rel}:{node.lineno}: shell=True in {fn}")
                    if fn in {"eval", "exec", "os.system", "os.popen", "pickle.load", "pickle.loads"}:
                        violations.append(f"{rel}:{node.lineno}: forbidden call {fn}")
                elif isinstance(node, ast.ExceptHandler) and node.type is None:
                    violations.append(f"{rel}:{node.lineno}: bare except:")
        self.assertEqual(violations, [], "Static Python security violations found:\n" + "\n".join(violations))

    def test_no_dom_xss_sinks_in_cockpit_javascript(self) -> None:
        forbidden = re.compile(
            r"\b(innerHTML|outerHTML|insertAdjacentHTML|document\.write)\b|\beval\s*\(|\bnew\s+Function\s*\("
        )
        violations: list[str] = []
        for js_rel in ("cockpit/app.js", "cockpit/helpers.js", "cockpit-incus/app.js", "cockpit-incus/helpers.js"):
            js_path = REPO_ROOT / js_rel
            for lineno, line in enumerate(js_path.read_text(encoding="utf-8").splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith("//") or stripped.startswith("*"):
                    continue
                m = forbidden.search(line)
                if m:
                    violations.append(f"{js_rel}:{lineno}: forbidden DOM/eval sink '{m.group(0)}'")
        self.assertEqual(violations, [], "Cockpit JS XSS/eval violations:\n" + "\n".join(violations))

    def test_all_shell_scripts_pass_bash_syntax_check(self) -> None:
        if not shutil.which("bash"):
            self.skipTest("bash not available")
        scripts = [
            *REPO_ROOT.glob("*.sh"),
            *(REPO_ROOT / "cockpit").glob("*.sh"),
            *(REPO_ROOT / "cockpit-incus").glob("*.sh"),
            *(REPO_ROOT / "fco").glob("*.sh"),
            *(REPO_ROOT / "hoyo_sophon").glob("*.sh"),
            REPO_ROOT / "client" / "nas-games-mount",
            REPO_ROOT / "dev" / "nas",
        ]
        for script in sorted(scripts):
            if not script.is_file():
                continue
            res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, f"bash -n failed for {script}: {res.stderr}")


class CoreAndRedirectSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_run_logger_refuses_symlinked_log_file_and_dir(self) -> None:
        target = self.root / "sensitive.txt"
        target.write_text("SECRET\n", encoding="utf-8")
        log_dir = self.root / "logs"
        log_dir.mkdir()
        with mock.patch("nas_common.time.strftime", return_value="2026-12-24-120000"):
            symlink_log = log_dir / "update-2026-12-24-120000.log"
            symlink_log.symlink_to(target)
            logger = nc.RunLogger(log_dir, file_prefix="update")
            opened = logger.open()
            logger.close()
        self.assertIsNone(opened)
        self.assertEqual(target.read_text(encoding="utf-8"), "SECRET\n")

    def test_exclusive_lock_refuses_symlink_and_root_never_falls_back_to_tmp(self) -> None:
        real = self.root / "victim.txt"
        real.write_text("keep", encoding="utf-8")
        sym_lock = self.root / "test.lock"
        sym_lock.symlink_to(real)
        with mock.patch("nas_common.os.geteuid", return_value=0):
            lock = nc.ExclusiveLock(sym_lock)
            with self.assertRaises(RuntimeError):
                lock.acquire()
        self.assertEqual(real.read_text(encoding="utf-8"), "keep")

    def test_upsert_env_file_refuses_symlink(self) -> None:
        victim = self.root / "victim.env"
        victim.write_text("SAFE=1\n", encoding="utf-8")
        sym_env = self.root / "link.env"
        sym_env.symlink_to(victim)
        with self.assertRaises(ValueError):
            nc.upsert_env_file(sym_env, {"SAFE": "2"})
        self.assertEqual(victim.read_text(encoding="utf-8"), "SAFE=1\n")

    def test_win_redirects_blocks_tampered_on_volume_state_and_system_linux_targets(self) -> None:
        state_dir = self.root / "state"
        mnt = self.root / "mnt"
        mnt.mkdir()
        outside_secret = self.root / "outside_secret"
        outside_secret.mkdir()
        (outside_secret / "id_rsa").write_text("PRIVATE KEY", encoding="utf-8")
        outside_victim = self.root / "outside_victim"
        outside_victim.mkdir()
        (outside_victim / "important.txt").write_text("DO NOT DELETE", encoding="utf-8")

        # System dirs must be rejected as linux_target
        for bad_target in ("/etc", "/etc/cron.d", "/root", "/root/.ssh", "/usr/bin"):
            with self.assertRaises(wr.WinRedirectError):
                wr.normalize_linux_target(bad_target, "evil", state_dir)

        # .nas_redirects.json must be blocked as master_rel_path
        with self.assertRaises(wr.WinRedirectError):
            wr.normalize_master_rel_path(".nas_redirects.json")

        # Intermediate symlink traversal must be refused by _resolve_existing_ci
        (mnt / "SteamLibrary").symlink_to(outside_victim)
        with self.assertRaises(wr.WinRedirectError):
            wr._resolve_existing_ci(mnt, "SteamLibrary/important.txt")
        (mnt / "SteamLibrary").unlink()

        # Malicious on-volume .nas_winlinks/state.json trying path traversal + secret exfil
        stash_dir = mnt / wr.STASH_DIR_NAME
        stash_dir.mkdir()
        (stash_dir / "bad_rel").write_text("dummy", encoding="utf-8")
        (stash_dir / "exfil").write_text("dummy", encoding="utf-8")
        (mnt / "Game").mkdir()
        (mnt / "Game" / "Config").symlink_to(outside_secret)
        (stash_dir / wr.STASH_STATE_NAME).write_text(
            json.dumps(
                {
                    "version": 1,
                    "entries": {
                        "../escape": {
                            "id": "../escape",
                            "master_rel_path": "Game/Config",
                            "linux_target": str(outside_secret),
                            "seed_defaults": True,
                        },
                        "bad_rel": {
                            "id": "bad_rel",
                            "master_rel_path": "../outside_victim",
                            "linux_target": str(outside_secret),
                            "seed_defaults": False,
                        },
                        "exfil": {
                            "id": "exfil",
                            "master_rel_path": "Game/Config",
                            "linux_target": str(outside_secret),
                            "seed_defaults": True,
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        res = wr.restore_out_mounted(mnt, base=state_dir)
        self.assertTrue(len(res["errors"]) >= 2)
        self.assertTrue((outside_victim / "important.txt").is_file())
        # Untrusted linux_target MUST NOT have been copied into .nas_defaults
        self.assertFalse((mnt / wr.DEFAULTS_DIR_NAME / "exfil" / "id_rsa").exists())

    def test_win_redirects_powershell_scripts_validate_drive_and_targets(self) -> None:
        reg = wr.get_redirects(self.root / "state")
        client_ps1 = wr.generate_windows_client_bootstrap_ps1(reg["entries"], drive_letter="E:")
        self.assertIn("$GameDrive -notmatch '^[A-Za-z]:$'", client_ps1)
        self.assertIn("^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", client_ps1)
        self.assertIn("GameData", client_ps1)
        # Checked-in PowerShell templates match the same protections
        disk_client = (REPO_ROOT / "client" / "setup-windows-client.ps1").read_text(encoding="utf-8")
        self.assertIn("$GameDrive -notmatch '^[A-Za-z]:$'", disk_client)
        self.assertIn("Skipping untrusted redirect target", disk_client)

    def test_linux_client_nas_games_mount_blocks_traversal_and_absolute_paths(self) -> None:
        script = REPO_ROOT / "client" / "nas-games-mount"
        mnt = self.root / "mnt"
        mnt.mkdir()
        local_data = self.root / "local-data"
        victim = self.root / "victim_dir"
        victim.mkdir()
        (victim / "precious.txt").write_text("SAFE", encoding="utf-8")

        # Malicious .nas_redirects.json with traversal/absolute entry_id
        (mnt / ".nas_redirects.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "redirects": [
                        {"id": "../victim_dir", "master_rel_path": "Game/Cfg", "seed_defaults": True},
                        {"id": str(victim), "master_rel_path": "Game/Cfg2", "seed_defaults": True},
                    ],
                }
            ),
            encoding="utf-8",
        )
        # Malicious .nas_winlinks_client/state.json attempting rmtree on outside victim
        stash = mnt / ".nas_winlinks_client"
        stash.mkdir()
        (stash / "evil").write_text("x", encoding="utf-8")
        (stash / "state.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "entries": {
                        "evil": {
                            "id": "evil",
                            "master_rel_path": str(victim),
                            "local_target": "/tmp/x",
                        },
                        "evil2": {
                            "id": "evil2",
                            "master_rel_path": "../victim_dir",
                            "local_target": "/tmp/x",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        env = dict(os.environ)
        env["MNT"] = str(mnt)
        env["LOCAL_DATA_ROOT"] = str(local_data)
        env["OWNER"] = f"{os.getuid()}:{os.getgid()}"
        res1 = subprocess.run(["sh", str(script), "--swap-only"], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(res1.returncode, 0, msg=res1.stderr)
        res2 = subprocess.run(["sh", str(script), "--restore-only"], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(res2.returncode, 0, msg=res2.stderr)
        self.assertTrue((victim / "precious.txt").is_file())


class MergeWatcherAndStorageRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_merge_cleanup_never_rmtree_still_mounted_dir(self) -> None:
        mnt_dir = self.root / "fake_master_mount"
        mnt_dir.mkdir()
        precious = mnt_dir / "game_data.pak"
        precious.write_bytes(b"important")
        with mock.patch("nas_common.is_mountpoint", return_value=True):
            mcc._cleanup_empty_mount_dirs({mnt_dir})
        self.assertTrue(precious.is_file(), "Mounted directory contents must NEVER be deleted!")

    def test_merge_files_identical_content_rejects_symlinks(self) -> None:
        real = self.root / "real.bin"
        real.write_bytes(b"abc123")
        sym = self.root / "sym.bin"
        sym.symlink_to(real)
        self.assertFalse(mcc._files_identical_content(sym, real, 6))
        self.assertTrue(mcc._files_identical_content(real, real, 6))

    def test_watcher_retry_after_expired_hold_does_not_reenter_auto_merge_loop(self) -> None:
        state_dir = self.root / "clone_state"
        maint_dir = self.root / "maint_state"
        mcc.set_auto_merge("lv_game_pc1", True, base=state_dir)
        mcc.set_protection("lv_game_pc1", True, base=state_dir)

        t = [1000.0]
        sessions = {"lv_game_pc1": ["iqn.pc1"]}
        refresh_calls: list[str] = []
        merge_calls: list[str] = []
        refresh_outcomes = ["LOCK_BUSY", "OK"]

        def fake_refresh(_cfg, lv: str) -> str:
            refresh_calls.append(lv)
            return refresh_outcomes.pop(0)

        def fake_merge(_cfg, lv: str) -> str:
            merge_calls.append(lv)
            return "OK"

        cfg = wc.WatcherConfig(
            clones=("lv_game_pc1",),
            debounce_sec=5.0,
            lock_retry_sec=10.0,
            hold_seconds=60.0,
            clone_state_dir=state_dir,
            maintenance_state_dir=maint_dir,
        )
        watcher = wc.CloneDisconnectWatcher(
            cfg,
            query_fn=lambda _c: dict(sessions),
            refresh_fn=fake_refresh,
            auto_merge_fn=fake_merge,
            clock_fn=lambda: t[0],
            logger_fn=lambda _m: None,
        )
        with mock.patch.object(mcc, "_now", lambda: t[0]):
            watcher.step()  # initial ACTIVE
            # Disconnect -> debounce -> auto-merge -> HOLD_WAIT
            sessions["lv_game_pc1"] = []
            t[0] += 2.0
            watcher.step()
            t[0] += 6.0
            watcher.step()
            self.assertEqual(len(merge_calls), 1)
            self.assertEqual(watcher.states["lv_game_pc1"].state, "HOLD_WAIT")

            # Hold expires -> refresh hits LOCK_BUSY -> RETRY_WAIT
            t[0] += 70.0
            watcher.step()
            self.assertEqual(len(refresh_calls), 1)
            self.assertEqual(watcher.states["lv_game_pc1"].state, "RETRY_WAIT")

            # Retry wakes up -> MUST run refresh (not auto-merge again!)
            t[0] += 15.0
            watcher.step()
            self.assertEqual(len(merge_calls), 1, "Must not re-run auto-merge after hold expired")
            self.assertEqual(len(refresh_calls), 2)
            self.assertEqual(watcher.states["lv_game_pc1"].state, "IDLE")

    def test_watcher_does_not_spam_mark_clone_dirty_on_every_active_poll(self) -> None:
        state_dir = self.root / "clone_state"
        maint_dir = self.root / "maint_state"
        cfg = wc.WatcherConfig(
            clones=("lv_game_pc1",),
            clone_state_dir=state_dir,
            maintenance_state_dir=maint_dir,
        )
        t = [100.0]
        watcher = wc.CloneDisconnectWatcher(
            cfg,
            query_fn=lambda _c: {"lv_game_pc1": ["iqn.pc1"]},
            clock_fn=lambda: t[0],
            logger_fn=lambda _m: None,
        )
        with mock.patch("merge_clone_changes.mark_clone_dirty", wraps=mcc.mark_clone_dirty) as spy:
            watcher.step()  # initial ACTIVE (1 call)
            t[0] += 2.0
            watcher.step()  # still ACTIVE (0 additional calls!)
            t[0] += 2.0
            watcher.step()  # still ACTIVE (0 additional calls!)
            self.assertEqual(spy.call_count, 1)

    def test_storage_manager_smart_timeout_and_fstab_space_escape(self) -> None:
        with (
            mock.patch.object(sm.shutil, "which", return_value="/usr/sbin/smartctl"),
            mock.patch.object(
                nc, "run_capture", side_effect=subprocess.TimeoutExpired(["smartctl"], 15)
            ),
        ):
            rec = sm.query_disk_smart("/dev/sda", timeout=15)
        self.assertEqual(rec["health_status"], "warning")
        self.assertEqual(rec["health_label"], "SMART timeout")

        fstab = self.root / "fstab"
        sm._upsert_fstab_entry(fstab, "UUID=1234", "/mnt/my games", "ext4")
        content = fstab.read_text(encoding="utf-8")
        self.assertIn("/mnt/my\\040games", content)


class CockpitAndUpdatersRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_cockpit_cancel_job_refuses_non_updater_live_pid(self) -> None:
        # PID 1 (init/systemd) or current parent process is a live non-updater process
        fake_proc_bytes = b"/usr/sbin/sshd\x00-D\x00"
        with mock.patch.object(Path, "read_bytes", return_value=fake_proc_bytes):
            with self.assertRaises(cockpit_api.ApiError) as ctx:
                cockpit_api._verify_cancel_target_pid(999999)
        self.assertEqual(ctx.exception.code, "CANCEL_REFUSED")

    def test_cockpit_read_vm_log_refuses_symlink(self) -> None:
        secret = self.root / "secret.txt"
        secret.write_text("TOP_SECRET\n", encoding="utf-8")
        sym = self.root / "fco_vm_status.log"
        sym.symlink_to(secret)
        paths = cockpit_api.ApiPaths(
            repo_dir=REPO_ROOT,
            python_bin=sys.executable,
            run_as_user="testuser",
            schedule_config=self.root / "sched",
            watcher_config=self.root / "watch",
            systemd_dir=self.root / "systemd",
            log_dir=self.root / "logs",
            lock_file=self.root / "lock",
            vg="vg_nas",
            master_lv="lv_game_master",
            thinpool_lv="tp_games",
            vm_name="win11-fco",
            mount_dir=self.root / "mnt",
            vm_status_log=sym,
        )
        with self.assertRaises(cockpit_api.ApiError) as ctx:
            cockpit_api.cmd_read_vm_log(paths, "serial", None, 50)
        self.assertEqual(ctx.exception.code, "VALIDATION_ERROR")

    def test_hoyo_path_traversal_symlink_and_stale_cdn_downgrade_protection(self) -> None:
        # Stale CDN returning older version must NOT trigger UPDATE_AVAILABLE downgrade
        self.assertFalse(hoyo_engine._is_remote_newer("5.4.0", "5.5.0"))
        self.assertTrue(hoyo_engine._is_remote_newer("5.6.0", "5.5.0"))

        # clear_predownload_state must refuse traversal / absolute biz
        victim = self.root / "victim"
        victim.mkdir()
        (victim / "stay.txt").write_text("ok", encoding="utf-8")
        games_root = self.root / "hoyo"
        games_root.mkdir()
        hoyo_scanner.clear_predownload_state(games_root, str(victim))
        hoyo_scanner.clear_predownload_state(games_root, "../../victim")
        self.assertTrue((victim / "stay.txt").is_file())

        # overlay_directory_atomic must refuse symlinked destination subdir
        src = self.root / "payload"
        (src / "sub").mkdir(parents=True)
        (src / "sub" / "data.bin").write_bytes(b"hello")
        dst = self.root / "game"
        dst.mkdir()
        (dst / "sub").symlink_to(victim)
        with self.assertRaises(hoyo_backends.BackendError):
            hoyo_backends.overlay_directory_atomic(src, dst, lambda _m: None)
        self.assertFalse((victim / "data.bin").exists())

        # Bounded gzip decompression rejects bombs
        bomb = gzip.compress(b"A" * 2048)
        with self.assertRaises(hoyo_api.HoyoApiError):
            hoyo_api._decompress_gzip_bounded(bomb, max_bytes=1024)

    def test_steam_vdf_depth_installdir_branch_and_manifest_casing(self) -> None:
        # Deeply nested VDF raises ValueError instead of RecursionError
        deep = '"a" {\n' * 100 + '"k" "v"\n' + "}\n" * 100
        with self.assertRaises(ValueError):
            usl.parse_vdf(deep)

        # Unsafe installdir & branch tokens rejected
        self.assertFalse(usl._is_safe_installdir("../outside"))
        self.assertFalse(usl._is_safe_installdir("/etc"))
        with self.assertRaises(ValueError):
            usl._validate_steam_branch_token("beta validate +quit")
        with self.assertRaises(ValueError):
            usl._validate_steam_user_token("user\t+quit")

        # Post-update manifest prefers canonical lowercase over stale uppercase
        steamapps = self.root / "steamapps"
        steamapps.mkdir()
        upper = steamapps / "AppManifest_730.acf"
        lower = steamapps / "appmanifest_730.acf"
        upper.write_text("old", encoding="utf-8")
        os.utime(upper, (1000, 1000))
        lower.write_text("new", encoding="utf-8")
        os.utime(lower, (2000, 2000))
        app = usl.InstalledApp(
            appid="730",
            name="CS2",
            installdir="Counter-Strike",
            local_buildid="1",
            state_flags="4",
            branch="public",
            manifest_path=upper,
            had_platform_override=False,
            size_on_disk=100,
        )
        res = usl.CheckResult(
            app=app,
            remote_buildid="2",
            source="test",
            needs_update=True,
            reason="outdated",
        )
        self.assertEqual(usl._resolve_post_update_manifest(steamapps, res), lower)

    def test_fco_click_title_bar_does_not_double_scale_and_empty_pdata_skips_mir(self) -> None:
        import importlib
        import types

        clicked: list[tuple[int, int]] = []
        fake_pyautogui = types.ModuleType("pyautogui")
        fake_pyautogui.FAILSAFE = True
        fake_pyautogui.click = lambda x, y: clicked.append((x, y))
        fake_cv2 = types.ModuleType("cv2")
        fake_pil = types.ModuleType("PIL")
        fake_pil_img = types.ModuleType("PIL.Image")
        with mock.patch.dict(
            sys.modules,
            {
                "pyautogui": fake_pyautogui,
                "cv2": fake_cv2,
                "PIL": fake_pil,
                "PIL.Image": fake_pil_img,
            },
        ):
            fco_update = importlib.import_module("fco_update")
            with (
                mock.patch.object(fco_update, "_window_rect", return_value=(100, 200, 700, 600)),
                mock.patch.object(fco_update, "pyautogui", fake_pyautogui),
                mock.patch.object(fco_update.time, "sleep"),
            ):
                fco_update._click_title_bar(1234, scale=(2.0, 2.0))
            # x = 100 + (700-100)//3 = 300, y = 200 + TITLE_BAR_CLICK_OFFSET (NOT multiplied by 2.0!)
            self.assertEqual(clicked, [(300, 200 + fco_update.TITLE_BAR_CLICK_OFFSET)])

            empty_src = self.root / "empty_garena"
            empty_src.mkdir()
            with (
                mock.patch.object(fco_update, "GARENA_PDATA_SRC", str(empty_src)),
                mock.patch.object(fco_update, "GAME_PDATA_SYNC_DIR", str(self.root / "dst_pdata")),
                mock.patch.object(fco_update.subprocess, "run") as run_mock,
            ):
                fco_update.sync_garena_metadata()
            run_mock.assert_not_called()

    def test_install_watcher_rejects_newline_injection_in_clones(self) -> None:
        if not shutil.which("bash"):
            self.skipTest("bash not available")
        res = subprocess.run(
            ["bash", str(REPO_ROOT / "install_watcher.sh"), "--print", "--clones", "lv_game_pc1\nLD_PRELOAD=/tmp/pwn.so"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("must not contain newlines", res.stderr)


if __name__ == "__main__":
    unittest.main()
