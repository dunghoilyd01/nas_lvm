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


if __name__ == "__main__":
    unittest.main()
