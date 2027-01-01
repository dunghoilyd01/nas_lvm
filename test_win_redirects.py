#!/usr/bin/env python3
"""Unit tests for win_redirects.py (Windows mklink /J <-> Linux symlink rename-stash)."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nas_common as nc
import win_redirects as wr


class _SilentLogger:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def log(self, msg: str) -> None:
        self.lines.append(str(msg))


class WinRedirectsRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_defaults_loaded_when_unconfigured_and_custom_roundtrip(self) -> None:
        reg = wr.get_redirects(self.base)
        self.assertEqual(reg["source"], "default")
        ids = [e["id"] for e in reg["entries"]]
        self.assertIn("wuwa_config", ids)
        self.assertIn("wuwa_pso", ids)
        self.assertIn("steam_shadercache", ids)

        saved = wr.set_redirects(
            [
                {
                    "id": "custom_cfg",
                    "kind": "config",
                    "master_rel_path": "SteamLibrary/steamapps/common/Game/Config",
                    "windows_target": r"C:\GameData\Game\Config",
                    "seed_defaults": True,
                }
            ],
            self.base,
        )
        self.assertEqual(saved["source"], "custom")
        self.assertEqual(len(saved["entries"]), 1)
        self.assertEqual(saved["entries"][0]["id"], "custom_cfg")
        self.assertTrue(saved["entries"][0]["linux_target"].endswith("/linux_redirects/custom_cfg"))

        reset = wr.reset_redirects(self.base)
        self.assertEqual(reset["source"], "default")

    def test_validation_rejects_nested_traversal_and_bad_windows_targets(self) -> None:
        bad_cases = [
            [{"id": "../bad", "kind": "config", "master_rel_path": "a/b", "windows_target": r"C:\GameData\a"}],
            [{"id": "ok", "kind": "config", "master_rel_path": "../escape", "windows_target": r"C:\GameData\a"}],
            [{"id": "ok", "kind": "config", "master_rel_path": "a/b", "windows_target": "/etc/passwd"}],
            [{"id": "ok", "kind": "config", "master_rel_path": "a/b", "windows_target": r"C:\GameData\a;rm -rf"}],
            [
                {"id": "p1", "kind": "config", "master_rel_path": "Game/Saved", "windows_target": r"C:\GameData\a"},
                {"id": "p2", "kind": "shader_cache", "master_rel_path": "Game/Saved/PSO", "windows_target": r"C:\GameData\b"},
            ],
        ]
        for entries in bad_cases:
            with self.subTest(entries=entries):
                with self.assertRaises(wr.WinRedirectError):
                    wr.set_redirects(entries, self.base)


class WinLinkSwapperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.mnt = self.root / "mnt"
        self.mnt.mkdir()
        self.logger = _SilentLogger()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_rename_stash_preserves_exact_inode_and_restores_on_unmount(self) -> None:
        saved_dir = self.mnt / "SteamLibrary" / "steamapps" / "common" / "Wuthering Waves" / "Client" / "Saved"
        saved_dir.mkdir(parents=True)
        cfg_link = saved_dir / "Config"
        pso_link = saved_dir / "PSO"
        # Simulate Windows mklink /J reparse links exposed as symlinks by ntfs3.
        os.symlink("C:/GameData/WuWa/Config", cfg_link)
        os.symlink("C:/GameData/WuWa/PSO", pso_link)
        orig_cfg_ino = cfg_link.lstat().st_ino
        orig_pso_ino = pso_link.lstat().st_ino

        # Regular (non-symlink) LocalStorage dir must NOT be touched.
        local_dir = saved_dir / "LocalStorage"
        local_dir.mkdir()
        (local_dir / "existing.db").write_bytes(b"keep-me")

        swap_res = wr.swap_in_mounted(self.mnt, base=self.state, logger=self.logger)
        self.assertEqual(sorted(r["id"] for r in swap_res["swapped"]), ["wuwa_config", "wuwa_pso"])
        self.assertTrue(wr.needs_recovery(self.state))
        self.assertTrue((self.mnt / wr.MASTER_MANIFEST_NAME).is_file())

        # During mount: paths are live Linux symlinks pointing to real host ext4 dirs.
        self.assertTrue(cfg_link.is_symlink())
        self.assertTrue(cfg_link.is_dir())
        linux_cfg = Path(os.readlink(cfg_link))
        self.assertTrue(linux_cfg.is_dir())
        (linux_cfg / "DefaultEngine.ini").write_text("[Engine]\nKey=1\n", encoding="utf-8")
        (linux_cfg / "debug.log").write_text("noise\n", encoding="utf-8")

        # Stashed Windows links hold the EXACT original inodes.
        self.assertEqual((self.mnt / wr.STASH_DIR_NAME / "wuwa_config").lstat().st_ino, orig_cfg_ino)
        self.assertEqual((self.mnt / wr.STASH_DIR_NAME / "wuwa_pso").lstat().st_ino, orig_pso_ino)

        # Simulate SteamCMD validate replacing PSO symlink with a real directory.
        pso_link.unlink()
        pso_link.mkdir()
        (pso_link / "temp_shader.bin").write_bytes(b"tmp")

        restore_res = wr.restore_out_mounted(self.mnt, base=self.state, logger=self.logger)
        self.assertEqual(restore_res["errors"], [])
        self.assertEqual(len(restore_res["restored"]), 2)
        self.assertFalse(wr.needs_recovery(self.state))
        self.assertFalse((self.mnt / wr.STASH_DIR_NAME).exists())

        # Exact original Windows link inodes & targets are back intact.
        self.assertEqual(cfg_link.lstat().st_ino, orig_cfg_ino)
        self.assertEqual(os.readlink(cfg_link), "C:/GameData/WuWa/Config")
        self.assertEqual(pso_link.lstat().st_ino, orig_pso_ino)
        self.assertEqual(os.readlink(pso_link), "C:/GameData/WuWa/PSO")

        # Seed defaults copied DefaultEngine.ini but excluded debug.log.
        self.assertTrue((self.mnt / wr.DEFAULTS_DIR_NAME / "wuwa_config" / "DefaultEngine.ini").is_file())
        self.assertFalse((self.mnt / wr.DEFAULTS_DIR_NAME / "wuwa_config" / "debug.log").exists())
        # Untouched regular directory preserved completely.
        self.assertEqual((local_dir / "existing.db").read_bytes(), b"keep-me")

    def test_crash_recovery_restores_stashed_links_and_clears_sentinel(self) -> None:
        steam_dir = self.mnt / "SteamLibrary" / "steamapps"
        steam_dir.mkdir(parents=True)
        sc_link = steam_dir / "shadercache"
        os.symlink("C:/GameData/Steam/shadercache", sc_link)
        orig_ino = sc_link.lstat().st_ino

        wr.swap_in_mounted(self.mnt, base=self.state, logger=self.logger)
        self.assertTrue(wr.needs_recovery(self.state))

        # Simulate crash recovery before refresh_clones / VM start.
        class FakeMount:
            def __init__(self, cfg, logger, read_only=False) -> None:
                self.cfg = cfg
                self.read_only = read_only

            def __enter__(self) -> Path:
                return self_mnt

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

        self_mnt = self.mnt
        fake_cfg = type("Cfg", (), {"vg": "vg_raid0", "master_lv": "lv_game_master", "mount_dir": self.mnt, "dry_run": False})()
        import update_all_games as uag

        with mock.patch.object(uag, "MasterVolumeMount", FakeMount):
            recovered = wr.recover_swapped_links_if_needed(fake_cfg, self.logger, base=self.state)

        self.assertTrue(recovered)
        self.assertFalse(wr.needs_recovery(self.state))
        self.assertEqual(sc_link.lstat().st_ino, orig_ino)
        self.assertEqual(os.readlink(sc_link), "C:/GameData/Steam/shadercache")

    def test_uninstalled_game_cleans_up_orphaned_stash_cleanly(self) -> None:
        steam_dir = self.mnt / "SteamLibrary" / "steamapps"
        steam_dir.mkdir(parents=True)
        sc_link = steam_dir / "shadercache"
        os.symlink("C:/GameData/Steam/shadercache", sc_link)
        wr.swap_in_mounted(self.mnt, base=self.state, logger=self.logger)

        # Game/parent folder removed while mounted.
        sc_link.unlink()
        steam_dir.rmdir()

        res = wr.restore_out_mounted(self.mnt, base=self.state, logger=self.logger)
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["cleaned"], ["steam_shadercache"])
        self.assertFalse(wr.needs_recovery(self.state))

    def test_windows_powershell_script_generators_and_cli(self) -> None:
        reg = wr.get_redirects(self.state)
        master_ps1 = wr.generate_windows_master_setup_ps1(reg["entries"], drive_letter="D:")
        self.assertIn("mklink /J", master_ps1)
        self.assertIn("C:\\GameData\\WuWa\\Config", master_ps1)
        self.assertIn("[string]$GameDrive = 'D:'", master_ps1)

        client_ps1 = wr.generate_windows_client_bootstrap_ps1(reg["entries"], drive_letter="D:")
        self.assertIn(".nas_redirects.json", client_ps1)
        self.assertIn("NAS-GameData-Bootstrap", client_ps1)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = wr.main(
                [
                    "--state-dir",
                    str(self.state),
                    "add",
                    "--id",
                    "pgr_cfg",
                    "--kind",
                    "config",
                    "--master-path",
                    "SteamLibrary/steamapps/common/PGR/Config",
                    "--windows-target",
                    r"C:\GameData\PGR\Config",
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertTrue(any(e["id"] == "pgr_cfg" for e in payload["redirects"]["entries"]))

    def test_linux_client_nas_games_mount_swap_and_restore(self) -> None:
        import subprocess

        script = Path(__file__).resolve().parent / "client" / "nas-games-mount"
        self.assertTrue(script.is_file())

        # Prepare a fake mounted clone with .nas_redirects.json, .nas_defaults, and a Windows link.
        saved_dir = self.mnt / "SteamLibrary" / "steamapps" / "common" / "Wuthering Waves" / "Client" / "Saved"
        saved_dir.mkdir(parents=True)
        cfg_link = saved_dir / "Config"
        os.symlink("C:/GameData/WuWa/Config", cfg_link)
        orig_ino = cfg_link.lstat().st_ino

        def_dir = self.mnt / ".nas_defaults" / "wuwa_config"
        def_dir.mkdir(parents=True)
        (def_dir / "Seed.ini").write_text("seed=1\n", encoding="utf-8")

        wr.sync_master_manifest(self.mnt, wr.get_redirects(self.state)["entries"])
        local_data = self.root / "local-ssd-gamedata"
        env = dict(os.environ)
        env["MNT"] = str(self.mnt)
        env["LOCAL_DATA_ROOT"] = str(local_data)
        env["OWNER"] = f"{os.getuid()}:{os.getgid()}"

        res_swap = subprocess.run(
            ["sh", str(script), "--swap-only"],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(res_swap.returncode, 0, msg=res_swap.stderr)
        self.assertTrue(cfg_link.is_symlink())
        self.assertEqual(os.readlink(cfg_link), str(local_data / "wuwa_config"))
        self.assertTrue((local_data / "wuwa_config" / "Seed.ini").is_file())
        self.assertEqual((self.mnt / ".nas_winlinks_client" / "wuwa_config").lstat().st_ino, orig_ino)

        res_restore = subprocess.run(
            ["sh", str(script), "--restore-only"],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(res_restore.returncode, 0, msg=res_restore.stderr)
        self.assertEqual(cfg_link.lstat().st_ino, orig_ino)
        self.assertEqual(os.readlink(cfg_link), "C:/GameData/WuWa/Config")
        self.assertFalse((self.mnt / ".nas_winlinks_client").exists())

    def test_client_local_paths_txt_roundtrip_and_master_sync(self) -> None:
        raw = (
            "# Custom client-local list\n"
            "shader_cache | SteamLibrary/steamapps/common/NewRPG/Saved/PSO\n"
            "config | SteamLibrary/steamapps/common/NewRPG/Saved/Config | C:\\GameData\\NewRPG\\Config | true | newrpg_cfg | ai:qwen3:1.7b\n"
            "client_only | SteamLibrary/steamapps/common/NewRPG/user.ini\n"
        )
        saved = wr.set_client_local_paths_text(raw, self.state)
        self.assertEqual(len(saved["entries"]), 3)
        self.assertTrue((self.state / wr.CLIENT_LOCAL_PATHS_FILENAME).is_file())
        self.assertIn("ai:qwen3:1.7b", saved["text"])

        # Mirror to master volume writes BOTH .nas_redirects.json and .nas_client_local_paths.txt
        changed = wr.sync_master_manifest(self.mnt, saved["entries"], logger=self.logger)
        self.assertTrue(changed)
        self.assertTrue((self.mnt / wr.MASTER_MANIFEST_NAME).is_file())
        self.assertTrue((self.mnt / wr.MASTER_CLIENT_LOCAL_FILENAME).is_file())
        self.assertIn("NewRPG/Saved/PSO", (self.mnt / wr.MASTER_CLIENT_LOCAL_FILENAME).read_text(encoding="utf-8"))

        # Windows client script includes .nas_client_local_paths.txt dynamic parser, File Explorer picker, and Junction creation
        win_script = (Path(__file__).resolve().parent / "client" / "setup-windows-client.ps1").read_text(encoding="utf-8-sig")
        self.assertEqual(
            win_script,
            wr.generate_windows_client_bootstrap_ps1(wr.DEFAULT_WIN_REDIRECTS),
            "client/setup-windows-client.ps1 must stay in sync with generate_windows_client_bootstrap_ps1()",
        )
        self.assertIn(".nas_client_local_paths.txt", win_script)
        self.assertIn("Parse-ClientLocalPathsFile", win_script)
        self.assertIn("New-Item -ItemType Junction", win_script)
        self.assertIn("Find-MountedNasGameDrive", win_script)
        self.assertIn("Show-ExplorerFolderPicker", win_script)
        self.assertIn("Request-InteractiveFolderPath", win_script)
        self.assertIn("FOS_PICKFOLDERS", win_script)
        self.assertIn("DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7", win_script)
        self.assertIn("System.Windows.Forms.FolderBrowserDialog", win_script)
        self.assertIn("Read-Host", win_script)
        self.assertIn("$PSBoundParameters.ContainsKey('GameDrive')", win_script)
        self.assertIn("[string]$InstallDir = ''", win_script)
        self.assertIn("Test-NasVolumeMounted", win_script)
        self.assertIn("Win32_Volume", win_script)
        self.assertIn("Test-PathsOverlap", win_script)

    def test_linux_client_reads_txt_and_redirects_regular_dirs_missing_dirs_and_files(self) -> None:
        import subprocess

        script = Path(__file__).resolve().parent / "client" / "nas-games-mount"
        game_saved = self.mnt / "SteamLibrary" / "steamapps" / "common" / "NewRPG" / "Saved"
        cfg_dir = game_saved / "Config"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "GameUserSettings.ini").write_text("Res=1440p\n", encoding="utf-8")
        ini_file = self.mnt / "SteamLibrary" / "steamapps" / "common" / "NewRPG" / "user.ini"
        ini_file.write_text("Vol=80\n", encoding="utf-8")
        # Note: game_saved / "PSO" intentionally does not exist yet on disk

        txt = (
            "config | SteamLibrary/steamapps/common/NewRPG/Saved/Config | C:\\GameData\\NewRPG\\Config | true | newrpg_cfg | ai:qwen3:1.7b\n"
            "shader_cache | SteamLibrary/steamapps/common/NewRPG/Saved/PSO | C:\\GameData\\NewRPG\\PSO | false | newrpg_pso | ai:qwen3:1.7b\n"
            "client_only | SteamLibrary/steamapps/common/NewRPG/user.ini | C:\\GameData\\NewRPG\\user.ini | true | newrpg_ini | ai:qwen3:1.7b\n"
        )
        (self.mnt / wr.MASTER_CLIENT_LOCAL_FILENAME).write_text(txt, encoding="utf-8")

        local_data = self.root / "local-ssd-newrpg"
        env = dict(os.environ)
        env["MNT"] = str(self.mnt)
        env["LOCAL_DATA_ROOT"] = str(local_data)
        env["OWNER"] = f"{os.getuid()}:{os.getgid()}"

        res_swap = subprocess.run(["sh", str(script), "--swap-only"], env=env, text=True, capture_output=True, check=False)
        self.assertEqual(res_swap.returncode, 0, msg=res_swap.stderr)

        # 1. Existing regular config dir was seeded to local SSD and symlinked
        self.assertTrue(cfg_dir.is_symlink())
        self.assertEqual(os.readlink(cfg_dir), str(local_data / "newrpg_cfg"))
        self.assertEqual((local_data / "newrpg_cfg" / "GameUserSettings.ini").read_text(encoding="utf-8"), "Res=1440p\n")

        # 2. Missing PSO folder was proactively symlinked to local SSD
        pso_dir = game_saved / "PSO"
        self.assertTrue(pso_dir.is_symlink())
        self.assertEqual(os.readlink(pso_dir), str(local_data / "newrpg_pso"))

        # 3. Single client-local file was seeded & symlinked
        self.assertTrue(ini_file.is_symlink())
        self.assertEqual(os.readlink(ini_file), str(local_data / "newrpg_ini" / "user.ini"))
        self.assertEqual((local_data / "newrpg_ini" / "user.ini").read_text(encoding="utf-8"), "Vol=80\n")

        # Restore cleanly puts back regular dir & file and removes proactively created PSO symlink
        res_restore = subprocess.run(["sh", str(script), "--restore-only"], env=env, text=True, capture_output=True, check=False)
        self.assertEqual(res_restore.returncode, 0, msg=res_restore.stderr)
        self.assertFalse(cfg_dir.is_symlink())
        self.assertTrue(cfg_dir.is_dir())
        self.assertFalse(pso_dir.exists() or pso_dir.is_symlink())
        self.assertFalse(ini_file.is_symlink())
        self.assertTrue(ini_file.is_file())
        self.assertFalse((self.mnt / ".nas_winlinks_client").exists())

    def test_linux_client_watcher_reconciles_late_paths_and_preserves_new_files(self) -> None:
        import subprocess
        import time

        script = Path(__file__).resolve().parent / "client" / "nas-games-mount"
        local_data = self.root / "local-ssd-watch"
        runtime = self.root / "runtime"
        runtime.mkdir()
        fake_bin = self.root / "watch_fake_bin"
        fake_bin.mkdir()
        mountpoint = fake_bin / "mountpoint"
        mountpoint.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        mountpoint.chmod(0o755)

        txt = self.mnt / wr.MASTER_CLIENT_LOCAL_FILENAME
        txt.write_text(
            "config | hoyo/Star Rail Games/StarRail_Data/SDKCaches/HoYoPass | "
            "C:\\GameData\\HoYoPass | false | hsr_login | default\n",
            encoding="utf-8",
        )

        env = dict(os.environ)
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
        env["MNT"] = str(self.mnt)
        env["LOCAL_DATA_ROOT"] = str(local_data)
        env["OWNER"] = f"{os.getuid()}:{os.getgid()}"
        env["WATCH_INTERVAL"] = "0.05"
        env["WATCH_PID_FILE"] = str(runtime / "watch.pid")
        env["LINK_LOCK_FILE"] = str(runtime / "watch.lock")
        env["WATCH_LOG"] = str(runtime / "watch.log")
        env["AGL_PERSIST"] = str(self.root / "agl-empty-watch")
        env["HRL_ROOT"] = str(self.root / "hrl-absent-watch")
        env["HRL_CONFIG"] = str(self.root / "hrl-absent-watch" / "config.json")
        env["HRL_BINDS_STATE_FILE"] = str(runtime / "hrl-binds")

        proc = subprocess.Popen(
            ["sh", str(script), "--watch"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        try:
            def wait_for(predicate, timeout: float = 5.0) -> None:
                deadline = time.time() + timeout
                while time.time() < deadline:
                    if predicate():
                        return
                    time.sleep(0.05)
                self.fail("watcher did not reconcile redirect path before timeout")

            # Parent directories do not exist at start: local folder is created,
            # but no NAS symlink can be placed yet.
            wait_for(lambda: (local_data / "hsr_login").is_dir())
            game_root = self.mnt / "hoyo" / "Star Rail Games" / "StarRail_Data"
            sdk_caches = game_root / "SDKCaches"
            hoyo_pass = sdk_caches / "HoYoPass"

            # Simulate the game creating the whole parent chain + login token after mount.
            token_dir = hoyo_pass / "7C579BEC01DF94CA35CE996D8A279043"
            token_dir.mkdir(parents=True)
            (token_dir / "HYPass_2").write_text("login-token\n", encoding="utf-8")

            wait_for(lambda: hoyo_pass.is_symlink())
            self.assertEqual(os.readlink(hoyo_pass), str(local_data / "hsr_login"))
            self.assertEqual(
                (local_data / "hsr_login" / "7C579BEC01DF94CA35CE996D8A279043" / "HYPass_2").read_text(encoding="utf-8"),
                "login-token\n",
            )
            self.assertTrue((self.mnt / ".nas_winlinks_client" / "hsr_login" / "7C579BEC01DF94CA35CE996D8A279043" / "HYPass_2").is_file())

            # A redirect added to the list while mounted must also be picked up live.
            second_cfg = self.mnt / "GameTwo" / "Saved" / "Config"
            second_cfg.mkdir(parents=True)
            (second_cfg / "Settings.ini").write_text("lang=en\n", encoding="utf-8")
            with txt.open("a", encoding="utf-8") as fh:
                fh.write(
                    "config | GameTwo/Saved/Config | C:\\GameData\\GameTwo\\Config | "
                    "false | game_two_cfg | default\n"
                )
            wait_for(lambda: second_cfg.is_symlink())
            self.assertEqual(os.readlink(second_cfg), str(local_data / "game_two_cfg"))
            self.assertEqual(
                (local_data / "game_two_cfg" / "Settings.ini").read_text(encoding="utf-8"),
                "lang=en\n",
            )
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

        res_restore = subprocess.run(
            ["sh", str(script), "--restore-only"],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(res_restore.returncode, 0, msg=res_restore.stderr)
        self.assertFalse(hoyo_pass.is_symlink())
        self.assertTrue((hoyo_pass / "7C579BEC01DF94CA35CE996D8A279043" / "HYPass_2").is_file())
        self.assertTrue((local_data / "hsr_login" / "7C579BEC01DF94CA35CE996D8A279043" / "HYPass_2").is_file())

    def test_linux_client_hoyo_redirect_uses_agl_local_data_and_retargets_existing_symlink(self) -> None:
        import subprocess

        script = Path(__file__).resolve().parent / "client" / "nas-games-mount"
        local_data = self.root / "local-ssd-agl"
        agl_empty = self.root / "agl-empty"
        agl_persist = self.root / "agl"
        runtime = self.root / "runtime-agl"
        runtime.mkdir()
        hoyo_pass = self.mnt / "hoyo" / "Star Rail Games" / "StarRail_Data" / "SDKCaches" / "HoYoPass"
        hoyo_pass.mkdir(parents=True)
        (hoyo_pass / "seed-token.dat").write_text("seed\n", encoding="utf-8")
        (self.mnt / wr.MASTER_CLIENT_LOCAL_FILENAME).write_text(
            "config | hoyo/Star Rail Games/StarRail_Data/SDKCaches/HoYoPass | "
            "C:\\GameData\\HoYoPass | false | hsr_login | default\n",
            encoding="utf-8",
        )

        env = dict(os.environ)
        env["MNT"] = str(self.mnt)
        env["LOCAL_DATA_ROOT"] = str(local_data)
        env["OWNER"] = f"{os.getuid()}:{os.getgid()}"
        env["WATCH_PID_FILE"] = str(runtime / "watch.pid")
        env["LINK_LOCK_FILE"] = str(runtime / "watch.lock")
        env["WATCH_LOG"] = str(runtime / "watch.log")
        env["HRL_ROOT"] = str(self.root / "hrl-absent")
        env["HRL_CONFIG"] = str(self.root / "hrl-absent" / "config.json")
        env["HRL_BINDS_STATE_FILE"] = str(runtime / "hrl-binds")

        # Step 1: HRL-only desktop (no AGL game dir) keeps using LOCAL_DATA_ROOT.
        env["AGL_PERSIST"] = str(agl_empty)
        res1 = subprocess.run(["sh", str(script), "--swap-only"], env=env, text=True, capture_output=True, check=False)
        self.assertEqual(res1.returncode, 0, msg=res1.stderr)
        self.assertTrue(hoyo_pass.is_symlink())
        self.assertEqual(os.readlink(hoyo_pass), str(local_data / "hsr_login"))
        self.assertEqual((local_data / "hsr_login" / "seed-token.dat").read_text(encoding="utf-8"), "seed\n")

        # Step 2: AGL is installed later -> retarget in place onto writable persistent local_data.
        game_dir = agl_persist / "3a9f6afdc04e27f8-honkai_star_rail"
        game_dir.mkdir(parents=True)
        env["AGL_PERSIST"] = str(agl_persist)
        res2 = subprocess.run(["sh", str(script), "--swap-only"], env=env, text=True, capture_output=True, check=False)
        self.assertEqual(res2.returncode, 0, msg=res2.stderr)
        agl_target = game_dir / "local_data" / "hsr_login"
        self.assertTrue(hoyo_pass.is_symlink())
        self.assertEqual(os.readlink(hoyo_pass), str(agl_target))
        self.assertEqual((agl_target / "seed-token.dat").read_text(encoding="utf-8"), "seed\n")
        # Original directory must still be stashed untouched for clean Windows restore.
        self.assertTrue((self.mnt / ".nas_winlinks_client" / "hsr_login" / "seed-token.dat").is_file())

        res_restore = subprocess.run(
            ["sh", str(script), "--restore-only"], env=env, text=True, capture_output=True, check=False
        )
        self.assertEqual(res_restore.returncode, 0, msg=res_restore.stderr)
        self.assertFalse(hoyo_pass.is_symlink())
        self.assertTrue((hoyo_pass / "seed-token.dat").is_file())

    def test_linux_client_binds_hrl_game_paths_on_fresh_pc_and_unbinds(self) -> None:
        import subprocess

        script_text = (Path(__file__).resolve().parent / "client" / "nas-games-mount").read_text(encoding="utf-8")
        stripped = script_text.split('case "${1:-mount}" in', 1)[0]
        stripped_path = self.root / "nas-games-mount-functions.sh"
        stripped_path.write_text(stripped, encoding="utf-8")

        fake_bin = self.root / "hrl_fake_bin"
        fake_bin.mkdir()
        cmd_log = self.root / "hrl_cmds.log"
        mounted_list = self.root / "hrl_mounted.txt"
        mounted_list.write_text("", encoding="utf-8")
        for name, body in {
            "mountpoint": '#!/bin/sh\n[ "$1" = "-q" ] && t="$2" || t="$1"\ngrep -Fxq "$t" "$MOUNTED_LIST" 2>/dev/null\n',
            "mount": '#!/bin/sh\necho "mount $*" >> "$CMD_LOG"\n[ "$1" = "--bind" ] && echo "$3" >> "$MOUNTED_LIST"\nexit 0\n',
            "umount": '#!/bin/sh\necho "umount $*" >> "$CMD_LOG"\n[ -f "$MOUNTED_LIST" ] && grep -Fxv "$1" "$MOUNTED_LIST" > "$MOUNTED_LIST.tmp"; mv "$MOUNTED_LIST.tmp" "$MOUNTED_LIST" 2>/dev/null || true\nexit 0\n',
            "timeout": '#!/bin/sh\nshift\nexec "$@"\n',
            "logger": "#!/bin/sh\nexit 0\n",
        }.items():
            p = fake_bin / name
            p.write_text(body, encoding="utf-8")
            p.chmod(0o755)

        mnt = self.root / "hrl_mnt"
        (mnt / "hoyo" / "Star Rail Games").mkdir(parents=True)
        (mnt / "hoyo" / "Star Rail Game").mkdir(parents=True)
        local_data = self.root / "hrl_local_data"
        hrl_root = self.root / "hrl_root"
        hrl_root.mkdir()
        custom_global = self.root / "custom_hrl_location" / "HSR Global"
        hrl_config = hrl_root / "config.json"
        hrl_config.write_text(
            json.dumps({"game": {"path": {"global": str(custom_global)}}}),
            encoding="utf-8",
        )
        runtime = self.root / "hrl_runtime"
        runtime.mkdir()
        state_file = runtime / "hrl-binds"

        env = dict(os.environ)
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
        env["MNT"] = str(mnt)
        env["LOCAL_DATA_ROOT"] = str(local_data)
        env["AGL_PERSIST"] = str(self.root / "hrl_agl_absent")
        env["HRL_ROOT"] = str(hrl_root)
        env["HRL_CONFIG"] = str(hrl_config)
        env["CLIENT_HOME"] = str(self.root)
        env["OWNER"] = f"{os.getuid()}:{os.getgid()}"
        env["NAS_GAMES_RUNTIME_DIR"] = str(runtime)
        env["HRL_BINDS_STATE_FILE"] = str(state_file)
        env["MOUNTED_LIST"] = str(mounted_list)
        env["CMD_LOG"] = str(cmd_log)

        res = subprocess.run(
            [
                "sh",
                "-c",
                '. "$1"; bind_hrl_games; bind_hrl_games; unbind_hrl_games',
                "_",
                str(stripped_path),
            ],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        china_default = hrl_root / "HSR China"
        self.assertTrue(custom_global.is_dir())
        self.assertTrue(china_default.is_dir())
        cmds = cmd_log.read_text(encoding="utf-8")
        self.assertIn(f"mount --bind {mnt / 'hoyo' / 'Star Rail Games'} {custom_global}", cmds)
        self.assertIn(f"mount --bind {mnt / 'hoyo' / 'Star Rail Game'} {china_default}", cmds)
        self.assertEqual(cmds.count(f"mount --bind {mnt / 'hoyo' / 'Star Rail Games'} {custom_global}"), 1)
        self.assertIn(f"umount {custom_global}", cmds)
        self.assertIn(f"umount {china_default}", cmds)
        self.assertFalse(state_file.exists())

    def test_windows_scripts_sync_drive_root_single_file_and_junction_retarget(self) -> None:
        # H-12: master script uses $GameDriveRoot, literal Test-Path, and matches checked-in file.
        master_file = (
            Path(__file__).resolve().parent / "client" / "setup-master-junctions.ps1"
        ).read_text(encoding="utf-8-sig")
        generated_master = wr.generate_windows_master_setup_ps1(wr.DEFAULT_WIN_REDIRECTS)
        self.assertEqual(
            master_file,
            generated_master,
            "client/setup-master-junctions.ps1 must stay in sync with generate_windows_master_setup_ps1()",
        )
        self.assertIn("$GameDriveRoot = \"$GameDrive\\\"", generated_master)
        self.assertIn("Test-Path -LiteralPath $GameDriveRoot", generated_master)
        self.assertIn("Test-Path -LiteralPath $parentDir", generated_master)
        self.assertIn("Join-Path $GameDriveRoot $r.RelPath", generated_master)
        self.assertIn("Join-Path $GameDriveRoot '.nas_defaults'", generated_master)
        self.assertIn("Join-Path $GameDriveRoot '.nas_redirects.json'", generated_master)
        self.assertNotIn("Join-Path $GameDrive ", generated_master)

        # H-1: client script handles missing-on-volume single-file redirects & retargets junctions safely.
        client_ps1 = wr.generate_windows_client_bootstrap_ps1(wr.DEFAULT_WIN_REDIRECTS)
        self.assertIn("Normalize-JunctionComparePath", client_ps1)
        self.assertIn("$targetIsLeaf", client_ps1)
        self.assertIn("$looksLikeSingleFile", client_ps1)
        self.assertIn("[System.IO.Directory]::Delete($linkPath)", client_ps1)
        self.assertIn("[System.IO.File]::Delete($linkPath)", client_ps1)
        self.assertIn("$item.Target", client_ps1)

    def test_linux_client_nas_games_mount_unmount_and_login_cleanup(self) -> None:
        import subprocess

        script = Path(__file__).resolve().parent / "client" / "nas-games-mount"
        fake_bin = self.root / "fake_bin"
        fake_bin.mkdir()
        log_file = self.root / "cmds.log"

        def write_stub(name: str, body: str) -> None:
            p = fake_bin / name
            p.write_text("#!/bin/sh\n" + body, encoding="utf-8")
            p.chmod(0o755)

        write_stub("ping", "exit 0\n")
        write_stub("udevadm", "exit 0\n")
        write_stub("sync", "exit 0\n")
        write_stub("sleep", "exit 0\n")
        write_stub("timeout", 'shift\nexec "$@"\n')
        write_stub("ls", 'exec /bin/ls "$@"\n')
        write_stub(
            "mountpoint",
            'if [ "${FAKE_MOUNTED:-0}" = "1" ]; then exit 0; fi\nexit 1\n',
        )
        write_stub(
            "umount",
            f'echo "umount $*" >> "{log_file}"\n'
            'if [ "${FAKE_UMOUNT_FAIL:-0}" = "1" ]; then exit 1; fi\nexit 0\n',
        )
        write_stub(
            "mount",
            f'echo "mount $*" >> "{log_file}"\n'
            'if [ "${FAKE_MOUNT_FAIL:-0}" = "1" ]; then exit 1; fi\nexit 0\n',
        )
        write_stub(
            "iscsiadm",
            f'echo "iscsiadm $*" >> "{log_file}"\n'
            'if [ "$2" = "session" ]; then\n'
            '  if [ "${FAKE_HAD_SESSION:-0}" = "1" ]; then\n'
            '    echo "tcp: [1] 192.168.1.200:3260,1 ${TARGET} (non-flash)"\n'
            '    exit 0\n'
            '  fi\n'
            '  exit 21\n'
            'fi\n'
            'case " $* " in\n'
            '  *" --login "*) exit "${FAKE_LOGIN_RC:-0}" ;;\n'
            '  *" --logout "*) exit 0 ;;\n'
            'esac\nexit 0\n',
        )

        # Create a regular file to act as a non-block-device path for timeout test
        missing_dev = self.root / "no_such_dev"

        def run_mount_script(args: list[str], extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
            log_file.write_text("", encoding="utf-8")
            env = dict(os.environ)
            env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
            env["MNT"] = str(self.mnt)
            env["TARGET"] = "iqn.2026-01.lan.nas:game-pc1"
            env["PORTAL"] = "192.168.1.200:3260"
            env["DEV"] = str(missing_dev)
            env["AGL_PERSIST"] = str(self.root / "agl")
            env["STEAM_COMPAT_NAS"] = str(self.root / "compat")
            env.update(extra_env)
            return subprocess.run(
                ["sh", str(script), *args],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        # 1. umount failure must exit 1 and NEVER run iscsiadm --logout
        res1 = run_mount_script(["--unmount"], {"FAKE_MOUNTED": "1", "FAKE_UMOUNT_FAIL": "1"})
        self.assertEqual(res1.returncode, 1)
        self.assertNotIn("--logout", log_file.read_text(encoding="utf-8"))

        # 2. mount failure after do_mount initiated login must run iscsiadm --logout before exiting 1
        # Use a real block-check bypass via a fake `[`? No, `[ -b` uses shell builtin; pass /dev/null? No,
        # /dev/null is char device. Use timeout case for device-node wait failure, and test mount failure
        # using an existing block device if present or skip mount step if none; wait: we can check device timeout!
        res2 = run_mount_script(
            [],
            {"FAKE_MOUNTED": "0", "FAKE_HAD_SESSION": "0", "FAKE_LOGIN_RC": "0"},
        )
        self.assertEqual(res2.returncode, 1)
        self.assertIn("--login", log_file.read_text(encoding="utf-8"))
        self.assertIn("--logout", log_file.read_text(encoding="utf-8"))

        # 3. device wait failure when session ALREADY existed must NOT run iscsiadm --logout
        res3 = run_mount_script(
            [],
            {"FAKE_MOUNTED": "0", "FAKE_HAD_SESSION": "1", "FAKE_LOGIN_RC": "15"},
        )
        self.assertEqual(res3.returncode, 1)
        self.assertNotIn("--logout", log_file.read_text(encoding="utf-8"))

        # 4. mount failure when a block device is present (e.g. /dev/loop0 or /dev/ram0 if available)
        blk_dev = next((p for p in Path("/dev").glob("loop*") if p.is_block_device()), None)
        if blk_dev is not None:
            res4 = run_mount_script(
                [],
                {
                    "DEV": str(blk_dev),
                    "FAKE_MOUNTED": "0",
                    "FAKE_HAD_SESSION": "0",
                    "FAKE_LOGIN_RC": "0",
                    "FAKE_MOUNT_FAIL": "1",
                },
            )
            self.assertEqual(res4.returncode, 1)
            self.assertIn("--logout", log_file.read_text(encoding="utf-8"))

    def test_vbs_unicode_encoding_and_long_slug_hash_prevents_collision(self) -> None:
        import re
        ps1 = wr.generate_windows_client_bootstrap_ps1(wr.DEFAULT_WIN_REDIRECTS)
        self.assertIn("-Encoding Unicode", ps1)
        self.assertNotIn("-Encoding ASCII", ps1)

        # Extract parse_client_local_paths_txt from client/nas-games-mount and verify
        # two >48-char paths with identical trailing 48 chars produce distinct IDs.
        script = (Path(__file__).resolve().parent / "client" / "nas-games-mount").read_text(encoding="utf-8")
        m_idre = re.search(r"(ID_RE = .*?)\n", script)
        m_forbid = re.search(r"(FORBIDDEN_REL_RE = .*?)\n", script)
        m_safe = re.search(r"(def is_safe_id\(val: str\) -> bool:.*?return bool\(ID_RE\.fullmatch\(val\)\))", script, re.S)
        m_rel = re.search(r"(def normalize_safe_rel\(raw: str\).*?return \"/\"\.join\(parts\))", script, re.S)
        m_parse = re.search(r"(def parse_client_local_paths_txt\(path: Path\).*?\n    return out)", script, re.S)
        self.assertIsNotNone(m_idre)
        self.assertIsNotNone(m_forbid)
        self.assertIsNotNone(m_safe)
        self.assertIsNotNone(m_rel)
        self.assertIsNotNone(m_parse)
        ns = {"Path": Path, "re": re, "os": os, "BLOCKED_TOP": set()}
        exec(m_idre.group(1) + "\n" + m_forbid.group(1) + "\n" + m_safe.group(1) + "\n" + m_rel.group(1) + "\n" + m_parse.group(1), ns)
        with tempfile.TemporaryDirectory() as td:
            txt = Path(td) / ".nas_client_local_paths.txt"
            txt.write_text(
                "config | SteamLibrary/steamapps/common/GameOne/UnrealApp/Saved/Config/WindowsNoEditor\n"
                "config | SteamLibrary/steamapps/common/GameTwo/UnrealApp/Saved/Config/WindowsNoEditor\n",
                encoding="utf-8",
            )
            parsed = ns["parse_client_local_paths_txt"](txt)
        self.assertEqual(len(parsed), 2)
        self.assertNotEqual(parsed[0]["id"], parsed[1]["id"])
        self.assertLessEqual(len(parsed[0]["id"]), 48)
        self.assertLessEqual(len(parsed[1]["id"]), 48)

    def test_bind_steam_compat_symlink_guards_and_state_rollback(self) -> None:
        import re
        import subprocess
        script_path = Path(__file__).resolve().parent / "client" / "nas-games-mount"
        script = script_path.read_text(encoding="utf-8")
        m = re.search(r"bind_steam_compat\(\) \{.*?python3 - .*?<<'PYEOF'\n(.*?)\nPYEOF", script, re.S)
        self.assertIsNotNone(m)
        py_body = m.group(1)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mnt = root / "mnt"
            mnt.mkdir()
            outside = root / "outside_compat"
            local_target = root / "local_compat"
            local_target.mkdir()

            # 1. Path outside $MNT is skipped cleanly (exit 0)
            res_out = subprocess.run(
                [sys.executable, "-c", py_body, str(mnt), str(outside), str(local_target), "1000:1000", ".nas_winlinks_client"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_out.returncode, 0)
            self.assertIn("outside mount", res_out.stderr)

            # 2. Symlink stash_dir is refused cleanly (exit 0)
            compat = mnt / "SteamLibrary" / "steamapps" / "compatdata"
            compat.parent.mkdir(parents=True)
            (mnt / ".nas_winlinks_client").symlink_to(root / "evil_dir")
            res_sym = subprocess.run(
                [sys.executable, "-c", py_body, str(mnt), str(compat), str(local_target), "1000:1000", ".nas_winlinks_client"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_sym.returncode, 0)
            self.assertIn("refusing", res_sym.stderr)


if __name__ == "__main__":
    unittest.main()
