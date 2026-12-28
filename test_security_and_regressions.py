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
            *(REPO_ROOT / "wine").glob("*.sh"),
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
        self.assertIn("Normalize-WindowsMountPath", client_ps1)
        self.assertIn("Test-PathsOverlap", client_ps1)
        self.assertIn("^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", client_ps1)
        self.assertIn("GameData", client_ps1)
        self.assertIn("Skipping untrusted or overlapping redirect target", client_ps1)
        # Checked-in PowerShell templates match the same protections
        disk_client = (REPO_ROOT / "client" / "setup-windows-client.ps1").read_text(encoding="utf-8")
        self.assertIn("Normalize-WindowsMountPath", disk_client)
        self.assertIn("Test-PathsOverlap", disk_client)
        self.assertIn("Skipping untrusted or overlapping redirect target", disk_client)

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


class AuditBugFixRegressionTests(unittest.TestCase):
    """Regression coverage for bugs identified during the full-codebase audit."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_manage_games_queue_preserves_explicit_public_branch(self) -> None:
        import manage_games as mg

        ops, opts, err = mg._build_ops_for_queue_item(
            {"kind": "install-steam", "params": {"appids": ["730"], "branch": "public"}}
        )
        self.assertEqual(err, "")
        self.assertEqual(ops, [("install-steam", "steam", "730")])
        self.assertEqual(opts["explicit_install_branch"], "public")

    def test_progress_tracker_updates_steam_target_id_across_multiple_apps(self) -> None:
        pf = self.root / "progress.json"
        tracker = nc.ProgressTracker(pf, action="install-steam", target_type="steam", target_id="570,730")
        tracker.feed_line("[PROGRESS] steam 1/2 appid=570 expected_bytes=100 name=Dota 2")
        self.assertEqual(tracker.data["target_id"], "570")
        tracker.feed_line("[PROGRESS] steam 2/2 appid=730 expected_bytes=200 name=CS2")
        self.assertEqual(tracker.data["target_id"], "730")
        self.assertEqual(tracker.data["target_name"], "CS2")

    def test_maintenance_unmount_aborts_on_win_redirect_restore_errors(self) -> None:
        import maintenance_mount as mm

        cfg = mm.MaintenanceConfig(state_dir=self.root / "maint")
        state = {"kind": mm.MASTER_TARGET, "lv": "lv_game_master", "mount_dir": str(self.root / "mnt"), "read_only": False}
        logger = mock.MagicMock()
        with (
            mock.patch.object(nc, "is_mountpoint", return_value=True),
            mock.patch.object(wr, "restore_out_mounted", return_value={"restored": [], "cleaned": 0, "errors": ["restore boom"]}),
            mock.patch.object(mm, "_umount") as umount_mock,
            mock.patch.object(mm, "_restore_exports") as restore_mock,
        ):
            with self.assertRaises(mm.MaintenanceMountError):
                mm._teardown_state(mm.MASTER_TARGET, cfg, state, logger)
        umount_mock.assert_not_called()
        restore_mock.assert_not_called()

    def test_clone_client_disconnect_tgt_passes_sid_and_cid(self) -> None:
        import clone_serving as cs

        tgt_show = (
            "Target 3: iqn.2026-01.lan.nas:game-pc1\n"
            "    LUN information:\n"
            "        LUN: 1\n"
            "            Backing store path: /dev/vg_raid0/lv_game_pc1\n"
            "    I_T nexus information:\n"
            "        I_T nexus: 7\n"
        )
        conn_show = (
            "Session: 7\n"
            "    Connection: 0\n"
            "        Initiator: iqn.1991-05.com.microsoft:pc1\n"
        )
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], timeout: int = 30, **kwargs):
            calls.append(list(cmd))
            if "--mode" in cmd and "target" in cmd and "show" in cmd:
                return subprocess.CompletedProcess(cmd, 0, tgt_show, "")
            if "--mode" in cmd and "conn" in cmd and "show" in cmd:
                return subprocess.CompletedProcess(cmd, 0, conn_show, "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch.object(cs.shutil, "which", return_value="/usr/sbin/tgtadm"),
            mock.patch.object(nc, "run_capture", side_effect=fake_run),
            mock.patch.object(nc, "udev_settle"),
            mock.patch.object(cs.time, "sleep"),
        ):
            with cs.CloneClientDisconnect("vg_raid0", "lv_game_pc1", mock.MagicMock(), rtslib_mod=None) as disc:
                self.assertEqual(disc._tgt_deleted, [(3, 7, 0)])

        del_cmds = [c for c in calls if "--op" in c and "delete" in c]
        self.assertEqual(len(del_cmds), 1)
        self.assertIn("--sid", del_cmds[0])
        self.assertEqual(del_cmds[0][del_cmds[0].index("--sid") + 1], "7")
        self.assertIn("--cid", del_cmds[0])
        self.assertEqual(del_cmds[0][del_cmds[0].index("--cid") + 1], "0")

    def test_watch_clones_dry_run_flag_precedes_subcommand_and_ai_triage_retries(self) -> None:
        import watch_clones as wc
        import ai_advisor as aia

        cfg = wc.WatcherConfig(
            clones=("lv_game_pc1",),
            lock_file=self.root / "lock",
            log_dir=self.root / "logs",
            clone_state_dir=self.root / "state",
            dry_run=True,
            debounce_sec=0.0,
            lock_retry_sec=5.0,
        )
        seen_cmds: list[list[str]] = []

        def fake_subproc(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            mock.patch.object(nc, "is_lock_busy", return_value=False),
            mock.patch.object(wc.subprocess, "run", side_effect=fake_subproc),
        ):
            self.assertEqual(wc.trigger_clone_auto_merge(cfg, "lv_game_pc1"), "OK")
            self.assertEqual(wc.trigger_clone_ai_triage(cfg, "lv_game_pc1"), "OK")

        for cmd, sub in zip(seen_cmds, ("auto-merge", "ai-triage")):
            self.assertLess(cmd.index("--dry-run"), cmd.index(sub))

        # AI triage LOCK_BUSY must retry ai_triage rather than dropping straight to refresh
        t = [0.0]
        sessions = [{"lv_game_pc1": ("iqn.pc1",)}, {"lv_game_pc1": ()}, {"lv_game_pc1": ()}]
        idx = [0]

        def q(_c):
            res = sessions[min(idx[0], len(sessions) - 1)]
            idx[0] += 1
            return res

        triage_results = iter(["LOCK_BUSY", "OK"])
        triage_calls: list[str] = []
        refresh_calls: list[str] = []

        def fake_triage(_c, lv):
            triage_calls.append(lv)
            return next(triage_results)

        def fake_refresh(_c, lv):
            refresh_calls.append(lv)
            return "OK"

        watcher = wc.CloneDisconnectWatcher(
            cfg,
            query_fn=q,
            refresh_fn=fake_refresh,
            clock_fn=lambda: t[0],
            logger_fn=lambda _m: None,
        )
        with (
            mock.patch.object(aia, "should_run_disconnect_triage", return_value=True),
            mock.patch.object(wc, "trigger_clone_ai_triage", side_effect=fake_triage),
            mock.patch.object(wc.mm, "managed_targets", return_value=[]),
        ):
            watcher.step()  # initial ACTIVE
            watcher.step()  # disconnect -> DISCONNECTING
            t[0] = 1.0
            watcher.step()  # debounce elapsed -> triage LOCK_BUSY -> RETRY_WAIT (ai_triage)
            self.assertEqual(triage_calls, ["lv_game_pc1"])
            self.assertEqual(refresh_calls, [])
            self.assertEqual(watcher.states["lv_game_pc1"].pending_action, "ai_triage")
            t[0] = 10.0
            watcher.step()  # retry -> triage OK -> refresh
            self.assertEqual(triage_calls, ["lv_game_pc1", "lv_game_pc1"])
            self.assertEqual(refresh_calls, ["lv_game_pc1"])

    def test_refresh_clones_discard_dry_run_preserves_hold_file(self) -> None:
        import clone_serving as cs
        import refresh_clones as rc

        state = self.root / "state"
        mcc.ensure_hold("lv_game_pc1", 1800, base=state)
        self.assertTrue(mcc.get_hold("lv_game_pc1", state)["active"])
        cfg = rc.RefreshConfig(
            clones=("lv_game_pc1",),
            dry_run=True,
            discard=True,
            clone_state_dir=state,
            maintenance_state_dir=self.root / "maint",
        )
        with (
            mock.patch.object(wr, "recover_swapped_links_if_needed"),
            mock.patch.object(cs, "verify_master_quiescent"),
            mock.patch.object(cs, "_import_rtslib", return_value=None),
            mock.patch.object(rc, "refresh_single_clone", return_value=nc.StepResult("lv_game_pc1", "DRY_RUN", "dry")),
        ):
            rc.refresh_all_clones(cfg, mock.MagicMock())
        self.assertTrue(mcc.get_hold("lv_game_pc1", state)["active"])

    def test_ai_advisor_target_folder_and_win_redirects_block_game_roots_and_merge_once(self) -> None:
        import ai_advisor as aia

        # Root-level file inside a Steam or HoYo game folder must stay a file path, never collapse to game root
        self.assertEqual(
            aia._target_folder_for_path("SteamLibrary/steamapps/common/MyGame/UserSettings.ini"),
            "SteamLibrary/steamapps/common/MyGame/UserSettings.ini",
        )
        self.assertEqual(
            aia._target_folder_for_path("hoyo/Genshin/settings.ini"),
            "hoyo/Genshin/settings.ini",
        )
        self.assertEqual(
            aia._target_folder_for_path("MyGame/config.ini"),
            "MyGame/config.ini",
        )
        self.assertEqual(
            aia._target_folder_for_path("SteamLibrary/steamapps/common/MyGame/Saved/Config/Game.ini"),
            "SteamLibrary/steamapps/common/MyGame/Saved/Config",
        )

        # win_redirects rejects library roots and game install roots
        for bad in (
            "SteamLibrary",
            "SteamLibrary/steamapps",
            "SteamLibrary/steamapps/common",
            "SteamLibrary/steamapps/common/MyGame",
            "hoyo",
            "hoyo/Genshin",
            "TopLevelGame",
        ):
            with self.assertRaises(wr.WinRedirectError, msg=f"Should reject {bad!r}"):
                wr.normalize_master_rel_path(bad)

        # Approving merge_once via approve_decision_by_id must raise instead of faking applied=True
        base = self.root / "ai_state"
        rec = aia.record_decision(
            {
                "id": "dec-merge-once-1",
                "status": "advisory_logged",
                "action": "merge_once",
                "category": "shared_game_asset",
                "target_path": "SteamLibrary/steamapps/common/MyGame/Saved/Resources",
                "applied": False,
            },
            base=base,
        )
        with self.assertRaises(aia.AiAdvisorError):
            aia.approve_decision_by_id(rec["id"], base=base)

        # Master PS1 skips client_only and protects regular files; client PS1 gates MKDIR on $DriveReady
        entries = [
            {
                "id": "co1",
                "kind": "client_only",
                "master_rel_path": "SteamLibrary/steamapps/common/MyGame/UserSettings.ini",
                "windows_target": r"C:\GameData\MyGame\UserSettings.ini",
                "seed_defaults": True,
                "enabled": True,
            },
            {
                "id": "cfg1",
                "kind": "config",
                "master_rel_path": "SteamLibrary/steamapps/common/MyGame/Saved/Config",
                "windows_target": r"C:\GameData\MyGame\Config",
                "seed_defaults": True,
                "enabled": True,
            },
        ]
        master_ps1 = wr.generate_windows_master_setup_ps1(entries)
        self.assertNotIn("co1", master_ps1)
        self.assertIn("-PathType Leaf", master_ps1)
        client_ps1 = wr.generate_windows_client_bootstrap_ps1(entries)
        self.assertIn("if (-not $DriveReady)", client_ps1)
        self.assertIn("local target '$target' is an existing directory", client_ps1)

    def test_storage_manager_double_slash_raid_pe_suffix_and_multi_pv_disk(self) -> None:
        # Leading double slash must not bypass system directory guards
        for bad in ("//", "//etc/systemd", "///usr/local"):
            with self.assertRaises(sm.StorageError, msg=f"validate_mount_path should reject {bad!r}"):
                sm.validate_mount_path(bad)
            with self.assertRaises(sm.StorageError, msg=f"validate_mount_root_path should reject {bad!r}"):
                sm.validate_mount_root_path(bad)

        # LVM RAID faulty members strip (PE) extent suffix
        health = sm.classify_lvm_raid_health(
            {
                "vg_name": "vg_raid0",
                "lv_name": "lv_data",
                "raid_type": "raid1",
                "raid_health": "refresh needed",
                "lv_attr": "rwi-a-r-p-",
                "raid_members": [{"sub_lv": "lv_data_rimage_1", "devices": ["/dev/sdb(0),/dev/sdc(128)"], "is_faulty": True}],
            }
        )
        self.assertEqual(health["faulty_members"], ["/dev/sdb", "/dev/sdc"])

        # Two empty PVs of the same 2-PV VG on one disk must raise LVM_VG_DESTRUCTIVE when force_stop_array=False
        disks = [
            {
                "name": "/dev/sdb",
                "size_bytes": 10**11,
                "protected": False,
                "mounts": [],
                "partitions": [
                    {"name": "/dev/sdb1", "size_bytes": 5 * 10**10, "mounts": []},
                    {"name": "/dev/sdb2", "size_bytes": 5 * 10**10, "mounts": []},
                ],
            }
        ]
        pvs = [
            {"pv_name": "/dev/sdb1", "vg_name": "vg_duo", "pv_used_bytes": 0, "pv_size_bytes": 5 * 10**10},
            {"pv_name": "/dev/sdb2", "vg_name": "vg_duo", "pv_used_bytes": 0, "pv_size_bytes": 5 * 10**10},
        ]
        vgs = [{"vg_name": "vg_duo", "pv_count": 2}]
        with (
            mock.patch.object(sm, "parse_proc_mounts", return_value=[]),
            mock.patch.object(nc, "find_mounted_children", return_value=[]),
        ):
            with self.assertRaises(sm.StorageError) as ctx:
                sm.delete_disk_partition_table(
                    "/dev/sdb",
                    detach_raid_member=True,
                    force_stop_array=False,
                    dry_run=True,
                    disks=disks,
                    pvs=pvs,
                    vgs=vgs,
                    lvs=[],
                    md_arrays=[],
                )
            self.assertEqual(ctx.exception.code, "LVM_VG_DESTRUCTIVE")

    def test_steam_cli_rejects_empty_and_zero_install_arg(self) -> None:
        lib = self.root / "SteamLibrary"
        lib.mkdir()
        for bad_val in ("", " , ", "0"):
            res = subprocess.run(
                [sys.executable, str(REPO_ROOT / "steamcmd" / "update_steam_library.py"), str(lib), "--install", bad_val],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res.returncode, 0, f"--install {bad_val!r} should fail CLI validation")

    def test_hoyo_backends_non_utf8_chunk_and_scanner_incomplete_and_staging_rollback(self) -> None:
        import hoyo_nas.scanner as hoyo_scanner
        import hoyo_nas.engine as hoyo_engine

        # Non-UTF-8 byte in a >=4-byte chunk must NOT drop the entire chunk
        lines: list[str] = []
        hoyo_backends.run_streaming_command(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'hello \\xff world\\n'); sys.stdout.buffer.flush()"],
            log_cb=lines.append,
        )
        self.assertTrue(any("hello" in ln and "world" in ln for ln in lines), f"Unexpected lines: {lines}")

        # scan_installed_games skips directories with install_status=incomplete even if config.ini has game_version
        groot = self.root / "hoyo"
        gdir = groot / "Genshin Impact game"
        gdir.mkdir(parents=True)
        (gdir / "config.ini").write_text("[General]\ngame_version=5.0.0\n", encoding="utf-8")
        (gdir / ".hoyo_nas_meta.json").write_text(
            json.dumps({"biz": "hk4e_global", "game_version": "5.0.0", "install_status": "incomplete"}),
            encoding="utf-8",
        )
        entry = hoyo_api.RemoteGameCatalogEntry(
            region="OSREL",
            game_id="gopR6Cufr3",
            biz="hk4e_global",
            name="Genshin Impact",
            exe_file_name="GenshinImpact.exe",
            default_install_dir="Genshin Impact game",
            audio_pkg_scan_dir="",
        )
        self.assertEqual(hoyo_scanner.scan_installed_games(groot, [entry]), {})

        # _run_with_optional_staging rolls back on SystemExit (BaseException)
        eng = hoyo_engine.HoyoNasEngine(groot, api=mock.MagicMock(), staging_reflink=True)
        target = self.root / "game_dir"
        target.mkdir()
        (target / "ok.txt").write_text("alive", encoding="utf-8")

        def fake_cp(cmd, **kwargs):
            if "-a" in cmd:
                shutil.copytree(cmd[-2], cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def boom(_staging: Path) -> None:
            raise SystemExit(143)

        with mock.patch.object(subprocess, "run", side_effect=fake_cp):
            with self.assertRaises(SystemExit):
                eng._run_with_optional_staging(target, boom, log_cb=lambda _m: None)
        self.assertTrue((target / "ok.txt").is_file())
        self.assertFalse((target.parent / f"{target.name}.staging").exists())

    def test_cockpit_html_css_js_and_api_regressions(self) -> None:
        # 1. cockpit/index.html has zero duplicate IDs
        html = (REPO_ROOT / "cockpit" / "index.html").read_text(encoding="utf-8")
        ids = re.findall(r'\bid="([^"]+)"', html)
        self.assertEqual(len(ids), len(set(ids)), "Duplicate element IDs found in cockpit/index.html")

        # 2. cockpit/styles.css defines .alert-danger and --font-mono and avoids undefined vars
        css = (REPO_ROOT / "cockpit" / "styles.css").read_text(encoding="utf-8")
        self.assertIn(".alert-danger", css)
        self.assertIn("--font-mono:", css)
        self.assertNotIn("var(--text-primary)", css)
        self.assertNotIn("var(--bg-color)", css)

        # 3. cockpit/app.js uses stdinText for saveWinRedirects and accepts extraClass in createPill
        app_js = (REPO_ROOT / "cockpit" / "app.js").read_text(encoding="utf-8")
        self.assertNotRegex(app_js, r'\bstdin\s*:')
        self.assertIn("function createPill(text, variant, extraClass)", app_js)
        self.assertIn("renderModifyModalBranches({ forceCustom: true })", app_js)
        self.assertIn("renderDirectInstallBranches({ forceCustom: true })", app_js)

        # 4. cockpit-incus/app.js closes stdin (false) and checks validateCustomUrl as boolean
        incus_js = (REPO_ROOT / "cockpit-incus" / "app.js").read_text(encoding="utf-8")
        self.assertIn("proc.input(stdinText, false)", incus_js)
        self.assertNotIn("proc.input(stdinText, true)", incus_js)
        self.assertIn("if (H.validateCustomUrl(storedCustomUrl))", incus_js)

        # 5. validate_steam_appids single=True allows read-only query of SHARED_REDIST_APPIDS
        self.assertEqual(cockpit_api.validate_steam_appids("228980", single=True), ("228980",))
        with self.assertRaises(cockpit_api.ApiError):
            cockpit_api.validate_steam_appids("228980", forbid_shared_redist=True)

        # 6. cmd_vm_power uses _NullLogger for win_redirects crash recovery (never pollutes stdout JSON)
        api_src = (REPO_ROOT / "cockpit" / "nas_cockpit_api.py").read_text(encoding="utf-8")
        self.assertNotIn('file_prefix="winlink-recover"', api_src)


if __name__ == "__main__":
    unittest.main()
