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


if __name__ == "__main__":
    unittest.main()
