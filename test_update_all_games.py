#!/usr/bin/env python3
"""Unit & integration tests for update_all_games.py and install_schedule.sh."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clone_serving as cs
import nas_common as nc
import refresh_clones as rc_mod
import update_all_games as uag


def _cp(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


class _SilentLogger(nc.RunLogger):
    def __init__(self, tmp_dir: Path) -> None:
        super().__init__(tmp_dir)
        self.lines: list[str] = []

    def log(self, message: str) -> None:
        self.lines.append(str(message))


class TestUpdateAllGames(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.logger = _SilentLogger(self.tmp_path / "logs")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parse_kpartx_and_select_largest_ntfs_skips_msr(self) -> None:
        kpartx_out = (
            "add map vg_raid0-lv_game_masterp1 (253:10): 0 32768 linear 253:1 2048\n"
            "add map vg_raid0-lv_game_masterp2 (253:11): 0 3350000000 linear 253:1 34816\n"
        )
        parts = uag.parse_kpartx_output(kpartx_out)
        self.assertEqual(
            parts,
            [
                "/dev/mapper/vg_raid0-lv_game_masterp1",
                "/dev/mapper/vg_raid0-lv_game_masterp2",
            ],
        )

        types_map = {
            "/dev/mapper/vg_raid0-lv_game_masterp1": "",
            "/dev/mapper/vg_raid0-lv_game_masterp2": "ntfs",
        }
        sizes_map = {
            "/dev/mapper/vg_raid0-lv_game_masterp1": 16 * 1024 * 1024,
            "/dev/mapper/vg_raid0-lv_game_masterp2": 1600 * 1024**3,
        }
        with (
            patch.object(uag, "probe_blkid_type", side_effect=lambda d: types_map[d]),
            patch.object(uag, "get_blockdev_size", side_effect=lambda d: sizes_map[d]),
        ):
            chosen = uag.select_largest_ntfs_partition(parts)
        self.assertEqual(chosen, "/dev/mapper/vg_raid0-lv_game_masterp2")

    def test_case_insensitive_subdir_resolution(self) -> None:
        mnt = self.tmp_path / "mnt"
        (mnt / "HoYo").mkdir(parents=True)
        (mnt / "steamlibrary").mkdir(parents=True)
        self.assertEqual(uag.resolve_case_insensitive_subdir(mnt, "hoyo"), mnt / "HoYo")
        self.assertEqual(
            uag.resolve_case_insensitive_subdir(mnt, "SteamLibrary"), mnt / "steamlibrary"
        )

    def test_detect_systemd_unit_from_env_and_cgroup(self) -> None:
        with patch.dict(os.environ, {"NAS_GAME_UPDATER_UNIT": "nas-game-updater-steam.service"}):
            self.assertEqual(uag.detect_systemd_unit(), "nas-game-updater-steam.service")

        with (
            patch.dict(os.environ, {"NAS_GAME_UPDATER_UNIT": ""}),
            patch.object(
                Path,
                "read_text",
                return_value="0::/system.slice/nas-game-updater-hoyo.service\n",
            ),
        ):
            self.assertEqual(uag.detect_systemd_unit(), "nas-game-updater-hoyo.service")

        with (
            patch.dict(os.environ, {"NAS_GAME_UPDATER_UNIT": ""}),
            patch.object(Path, "read_text", side_effect=OSError),
        ):
            self.assertEqual(uag.detect_systemd_unit(), "")

    def test_master_mount_kpartx_lifecycle_and_teardown(self) -> None:
        cfg = uag.OrchestratorConfig(mount_dir=self.tmp_path / "game_master")
        calls: list[list[str]] = []
        mounted_state = {"is_mounted": False}

        def fake_run_capture(cmd: list[str], env=None, timeout=None):
            calls.append(list(cmd))
            if cmd[0] == "mountpoint":
                return _cp(0 if mounted_state["is_mounted"] else 1)
            if cmd[0] == "kpartx" and "-avs" in cmd:
                return _cp(
                    0,
                    "add map vg_raid0-lv_game_masterp1 (253:10): 0 32768 linear 253:1 2048\n"
                    "add map vg_raid0-lv_game_masterp2 (253:11): 0 3350000000 linear 253:1 34816\n",
                )
            if cmd[0] == "mount":
                mounted_state["is_mounted"] = True
                return _cp(0)
            if cmd[0] == "fstrim":
                return _cp(0, "/mnt/game_master: 12.5 GiB trimmed")
            if cmd[0] == "umount":
                mounted_state["is_mounted"] = False
                return _cp(0)
            return _cp(0)

        master_info = nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.62, None)
        blkid_map = {
            "/dev/vg_raid0/lv_game_master": "",
            "/dev/mapper/vg_raid0-lv_game_masterp1": "",
            "/dev/mapper/vg_raid0-lv_game_masterp2": "ntfs",
        }
        with (
            patch.object(nc, "run_capture", side_effect=fake_run_capture),
            patch.object(nc, "is_mountpoint", side_effect=lambda _p: mounted_state["is_mounted"]),
            patch.object(nc, "get_lv_info", return_value=master_info),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(uag, "probe_blkid_type", side_effect=lambda d: blkid_map[d]),
            patch.object(uag, "get_blockdev_size", return_value=10**12),
            patch.object(nc, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
            patch.object(uag, "detect_ntfs_driver", return_value=("ntfs3", "iocharset=utf8")),
            patch.object(uag.shutil, "which", side_effect=lambda name: f"/sbin/{name}"),
        ):
            with uag.MasterVolumeMount(cfg, self.logger) as mnt:
                self.assertEqual(mnt, cfg.mount_dir)
                self.assertTrue(mounted_state["is_mounted"])

        self.assertFalse(mounted_state["is_mounted"])
        cmd_names = [c[0] for c in calls]
        self.assertIn("kpartx", cmd_names)
        self.assertIn("fstrim", cmd_names)
        self.assertIn("sync", cmd_names)
        self.assertIn("umount", cmd_names)
        umount_idx = max(i for i, c in enumerate(calls) if c[0] == "umount")
        kpartx_del_idx = max(i for i, c in enumerate(calls) if c[0] == "kpartx" and "-dvs" in c)
        self.assertGreater(kpartx_del_idx, umount_idx)

    def test_master_mount_losetup_fallback_when_no_kpartx(self) -> None:
        cfg = uag.OrchestratorConfig(mount_dir=self.tmp_path / "game_master_loop")
        calls: list[list[str]] = []
        mounted_state = {"is_mounted": False}

        def fake_run_capture(cmd: list[str], env=None, timeout=None):
            calls.append(list(cmd))
            if cmd[0] == "losetup" and "--partscan" in cmd:
                return _cp(0, "/dev/loop7\n")
            if cmd[0] == "lsblk" and "/dev/loop7" in cmd:
                return _cp(0, "/dev/loop7 loop\n/dev/loop7p1 part\n")
            if cmd[0] == "mount":
                mounted_state["is_mounted"] = True
                return _cp(0)
            if cmd[0] == "umount":
                mounted_state["is_mounted"] = False
                return _cp(0)
            return _cp(0)

        master_info = nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.62, None)
        with (
            patch.object(nc, "run_capture", side_effect=fake_run_capture),
            patch.object(nc, "is_mountpoint", side_effect=lambda _p: mounted_state["is_mounted"]),
            patch.object(nc, "get_lv_info", return_value=master_info),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(
                uag,
                "probe_blkid_type",
                side_effect=lambda d: "ntfs" if d == "/dev/loop7p1" else "",
            ),
            patch.object(uag, "get_blockdev_size", return_value=10**12),
            patch.object(nc, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
            patch.object(uag, "detect_ntfs_driver", return_value=("ntfs3", "iocharset=utf8")),
            patch.object(
                uag.shutil,
                "which",
                side_effect=lambda name: None if name == "kpartx" else f"/sbin/{name}",
            ),
        ):
            with uag.MasterVolumeMount(cfg, self.logger):
                self.assertTrue(mounted_state["is_mounted"])

        self.assertTrue(any(c[:2] == ["losetup", "-d"] and "/dev/loop7" in c for c in calls))

    def test_master_mount_retries_transient_kpartx_teardown_busy(self) -> None:
        cfg = uag.OrchestratorConfig(mount_dir=self.tmp_path / "game_master_retry")
        kpartx_del_attempts = {"n": 0}
        mounted_state = {"is_mounted": False}

        def fake_run_capture(cmd: list[str], env=None, timeout=None):
            if cmd[0] == "kpartx" and "-avs" in cmd:
                return _cp(0, "add map vg_raid0-lv_game_masterp1 (253:10): 0 1000 linear 253:1 2048\n")
            if cmd[0] == "mount":
                mounted_state["is_mounted"] = True
                return _cp(0)
            if cmd[0] == "umount":
                mounted_state["is_mounted"] = False
                return _cp(0)
            if cmd[0] == "kpartx" and "-dvs" in cmd:
                kpartx_del_attempts["n"] += 1
                if kpartx_del_attempts["n"] == 1:
                    return _cp(1, "", "device-mapper: remove ioctl failed: Device or resource busy")
                return _cp(0)
            return _cp(0)

        master_info = nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.62, None)
        with (
            patch.object(nc, "run_capture", side_effect=fake_run_capture),
            patch.object(nc, "is_mountpoint", side_effect=lambda _p: mounted_state["is_mounted"]),
            patch.object(nc, "get_lv_info", return_value=master_info),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(
                uag,
                "probe_blkid_type",
                side_effect=lambda d: "ntfs" if d.endswith("p1") else "",
            ),
            patch.object(uag, "get_blockdev_size", return_value=10**12),
            patch.object(nc, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
            patch.object(uag, "detect_ntfs_driver", return_value=("ntfs3", "iocharset=utf8")),
            patch.object(uag.shutil, "which", side_effect=lambda name: f"/sbin/{name}"),
            patch.object(uag.time, "sleep"),
        ):
            with uag.MasterVolumeMount(cfg, self.logger):
                self.assertTrue(mounted_state["is_mounted"])

        self.assertEqual(kpartx_del_attempts["n"], 2)

    def test_kpartx_teardown_falls_back_to_individual_maps(self) -> None:
        cfg = uag.OrchestratorConfig(mount_dir=self.tmp_path / "game_master_maps")
        mounted_state = {"is_mounted": False}
        removed: list[str] = []
        p1_attempts = {"n": 0}
        map_holders = [
            ("vg_raid0-lv_game_master1", "dm-13"),
            ("vg_raid0-lv_game_master2", "dm-14"),
        ]

        def fake_run_capture(cmd: list[str], env=None, timeout=None):
            if cmd[0] == "kpartx" and "-avs" in cmd:
                return _cp(
                    0,
                    "add map vg_raid0-lv_game_master1 (253:13): 0 1000 linear 253:1 2048\n"
                    "add map vg_raid0-lv_game_master2 (253:14): 0 2000 linear 253:1 4096\n",
                )
            if cmd[0] == "mount":
                mounted_state["is_mounted"] = True
                return _cp(0)
            if cmd[0] == "umount":
                mounted_state["is_mounted"] = False
                return _cp(0)
            if cmd[0] == "kpartx" and "-dvs" in cmd:
                # kpartx stops at the first busy map and never detaches the second.
                return _cp(1, "", "vg_raid0-lv_game_master1 is in use. Not removing")
            if cmd[0] == "dmsetup" and cmd[1] == "remove":
                name = cmd[2]
                if name.endswith("1"):
                    p1_attempts["n"] += 1
                    if p1_attempts["n"] == 1:
                        return _cp(
                            1,
                            "",
                            "device-mapper: remove ioctl failed: Device or resource busy",
                        )
                removed.append(name)
                return _cp(0)
            return _cp(0)

        master_info = nc.LvInfo(
            "vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.62, None
        )
        blkid_map = {
            "/dev/vg_raid0/lv_game_master": "",
            "/dev/mapper/vg_raid0-lv_game_master1": "",
            "/dev/mapper/vg_raid0-lv_game_master2": "ntfs",
        }
        with (
            patch.object(nc, "run_capture", side_effect=fake_run_capture),
            patch.object(nc, "is_mountpoint", side_effect=lambda _p: mounted_state["is_mounted"]),
            patch.object(nc, "get_lv_info", return_value=master_info),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(nc, "find_sysfs_dm_holders", return_value=map_holders),
            patch.object(uag, "_dm_map_name", return_value="vg_raid0-lv_game_master"),
            patch.object(uag, "probe_blkid_type", side_effect=lambda d: blkid_map[d]),
            patch.object(uag, "get_blockdev_size", return_value=10**12),
            patch.object(nc, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
            patch.object(uag, "detect_ntfs_driver", return_value=("ntfs3", "iocharset=utf8")),
            patch.object(uag.shutil, "which", side_effect=lambda name: f"/sbin/{name}"),
            patch.object(uag.time, "sleep"),
        ):
            with uag.MasterVolumeMount(cfg, self.logger):
                self.assertTrue(mounted_state["is_mounted"])

        self.assertFalse(mounted_state["is_mounted"])
        self.assertEqual(
            removed,
            ["vg_raid0-lv_game_master2", "vg_raid0-lv_game_master1"],
        )

    def test_master_mount_cleans_stale_kpartx_maps_before_mount(self) -> None:
        cfg = uag.OrchestratorConfig(mount_dir=self.tmp_path / "game_master_stale")
        mounted_state = {"is_mounted": False}
        lv_calls = {"n": 0}
        removed: list[str] = []
        map_holders = [
            ("vg_raid0-lv_game_master1", "dm-13"),
            ("vg_raid0-lv_game_master2", "dm-14"),
        ]
        open_info = nc.LvInfo(
            "vg_raid0", "lv_game_master", "Vwi-aotz--", "", "thinpool_game", 50.62, None
        )
        closed_info = nc.LvInfo(
            "vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.62, None
        )

        def fake_lv_info(_vg: str, _lv: str):
            lv_calls["n"] += 1
            return open_info if lv_calls["n"] == 1 else closed_info

        def fake_run_capture(cmd: list[str], env=None, timeout=None):
            if cmd[0] == "kpartx" and "-avs" in cmd:
                return _cp(
                    0,
                    "add map vg_raid0-lv_game_master1 (253:13): 0 1000 linear 253:1 2048\n"
                    "add map vg_raid0-lv_game_master2 (253:14): 0 2000 linear 253:1 4096\n",
                )
            if cmd[0] == "mount":
                mounted_state["is_mounted"] = True
                return _cp(0)
            if cmd[0] == "umount":
                mounted_state["is_mounted"] = False
                return _cp(0)
            if cmd[0] == "dmsetup" and cmd[1] == "remove":
                removed.append(cmd[2])
                return _cp(0)
            return _cp(0)

        blkid_map = {
            "/dev/vg_raid0/lv_game_master": "",
            "/dev/mapper/vg_raid0-lv_game_master1": "",
            "/dev/mapper/vg_raid0-lv_game_master2": "ntfs",
        }
        with (
            patch.object(nc, "run_capture", side_effect=fake_run_capture),
            patch.object(nc, "is_mountpoint", side_effect=lambda _p: mounted_state["is_mounted"]),
            patch.object(nc, "get_lv_info", side_effect=fake_lv_info),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(nc, "find_sysfs_dm_holders", return_value=map_holders),
            patch.object(
                cs,
                "inspect_lv_holders",
                return_value=nc.OpenLvHolders(dm_holders=map_holders),
            ),
            patch.object(uag, "_dm_map_name", return_value="vg_raid0-lv_game_master"),
            patch.object(uag, "probe_blkid_type", side_effect=lambda d: blkid_map[d]),
            patch.object(uag, "get_blockdev_size", return_value=10**12),
            patch.object(nc, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
            patch.object(uag, "detect_ntfs_driver", return_value=("ntfs3", "iocharset=utf8")),
            patch.object(uag.shutil, "which", side_effect=lambda name: f"/sbin/{name}"),
            patch.object(uag.time, "sleep"),
        ):
            with uag.MasterVolumeMount(cfg, self.logger):
                self.assertTrue(mounted_state["is_mounted"])

        self.assertFalse(mounted_state["is_mounted"])
        self.assertEqual(
            removed,
            ["vg_raid0-lv_game_master1", "vg_raid0-lv_game_master2"],
        )
        self.assertGreaterEqual(lv_calls["n"], 2)

    def test_detach_kpartx_maps_reports_partitions_still_in_use(self) -> None:
        holders = [("vg_raid0-lv_game_master1", "dm-13")]
        with (
            patch.object(nc, "find_sysfs_dm_holders", return_value=holders),
            patch.object(uag, "_dm_map_name", return_value="vg_raid0-lv_game_master"),
            patch.object(
                nc,
                "run_capture",
                return_value=_cp(
                    1, "", "device-mapper: remove ioctl failed: Device or resource busy"
                ),
            ),
        ):
            detached, err = uag.detach_kpartx_maps("/dev/vg_raid0/lv_game_master")

        self.assertFalse(detached)
        self.assertIn("vg_raid0-lv_game_master1", err)
        self.assertIn("still in use", err)

    def test_detach_kpartx_maps_succeeds_when_no_maps_remain(self) -> None:
        with (
            patch.object(nc, "find_sysfs_dm_holders", return_value=[]),
            patch.object(uag, "_dm_map_name", return_value="vg_raid0-lv_game_master"),
        ):
            detached, err = uag.detach_kpartx_maps("/dev/vg_raid0/lv_game_master")

        self.assertTrue(detached)
        self.assertEqual(err, "")

    def test_detach_kpartx_maps_removes_zfs_zvol_non_dm_partition_maps(self) -> None:
        # ZFS ZVOLs (/dev/zvol/zpool_games/lv_game_pc1 -> /dev/zd16) are non-DM devices,
        # so _dm_map_name returns "" while kpartx creates /dev/mapper/lv_game_pc1p1.
        holders_state = [[("lv_game_pc1p1", "dm-0")], []]
        removed: list[str] = []

        def fake_holders(_dev: str):
            return holders_state.pop(0) if holders_state else []

        def fake_run_capture(cmd: list[str], env=None, timeout=None):
            if cmd[:2] == ["dmsetup", "remove"]:
                removed.append(cmd[2])
            return _cp(0)

        with (
            patch.object(nc, "find_sysfs_dm_holders", side_effect=fake_holders),
            patch.object(uag, "_dm_map_name", return_value=""),
            patch.object(nc, "run_capture", side_effect=fake_run_capture),
        ):
            detached, err = uag.detach_kpartx_maps("/dev/zvol/zpool_games/lv_game_pc1")

        self.assertTrue(detached)
        self.assertEqual(err, "")
        self.assertEqual(removed, ["lv_game_pc1p1"])

        with (
            patch.object(uag, "_dm_map_name", return_value=""),
            patch.object(nc, "read_text_safe", return_value=""),
        ):
            self.assertTrue(
                uag._are_stale_kpartx_maps(
                    "/dev/zvol/zpool_games/lv_game_pc1",
                    nc.OpenLvHolders(dm_holders=[("lv_game_pc1p1", "dm-0")]),
                )
            )
            self.assertFalse(
                uag._are_stale_kpartx_maps(
                    "/dev/zvol/zpool_games/lv_game_pc1",
                    nc.OpenLvHolders(dm_holders=[("unrelated_crypt", "dm-9")]),
                )
            )

    def test_master_mount_reports_other_mountpoint_and_open_lv_holders(self) -> None:
        cfg = uag.OrchestratorConfig(mount_dir=self.tmp_path / "game_master_open")
        open_master = nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-aotz--", "", "thinpool_game", 50.62, None)

        with (
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "get_lv_info", return_value=open_master),
            patch.object(
                nc,
                "find_mounted_children",
                return_value=[("/dev/mapper/vg_raid0-lv_game_masterp2", "/mnt/manual_ntfs")],
            ),
        ):
            with self.assertRaises(nc.SafetyAbortError) as ctx:
                with uag.MasterVolumeMount(cfg, self.logger):
                    pass
        self.assertIn("/mnt/manual_ntfs", str(ctx.exception))

        fake_holders = nc.OpenLvHolders(
            lio_backstores=[("iblock_0/game_master", "/dev/vg_raid0/lv_game_master")]
        )
        with (
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "get_lv_info", return_value=open_master),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(cs, "inspect_lv_holders", return_value=fake_holders),
        ):
            with self.assertRaises(nc.SafetyAbortError) as ctx2:
                with uag.MasterVolumeMount(cfg, self.logger):
                    pass
        self.assertIn("lio-backstore: iblock_0/game_master", str(ctx2.exception))
        self.assertIn("targetcli", str(ctx2.exception))

    def test_prepare_fco_status_file_sets_root_group_0640_and_replaces_stale(self) -> None:
        status_path = self.tmp_path / "fco_vm_status.log"
        status_path.write_text("stale content", encoding="utf-8")
        fchown_calls: list[tuple[int, int]] = []
        fchmod_calls: list[int] = []

        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(nc, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
            patch.object(uag.os, "fchown", side_effect=lambda _fd, uid, gid: fchown_calls.append((uid, gid))),
            patch.object(uag.os, "fchmod", side_effect=lambda _fd, mode: fchmod_calls.append(mode)),
        ):
            uag._prepare_fco_status_file(status_path, "nasuser", self.logger)

        self.assertTrue(status_path.is_file())
        self.assertEqual(status_path.read_text(encoding="utf-8"), "")
        self.assertEqual(fchown_calls, [(0, 1000)])
        self.assertEqual(fchmod_calls, [0o640])

    def test_orchestrate_enforces_strict_phase_order_and_refreshes_idle_only(self) -> None:
        repo = self.tmp_path / "repo"
        (repo / "hoyo_sophon").mkdir(parents=True)
        (repo / "steamcmd").mkdir(parents=True)
        (repo / "fco").mkdir(parents=True)
        (repo / "hoyo_sophon" / "hoyo_nas_updater.py").write_text("", encoding="utf-8")
        (repo / "steamcmd" / "update_steam_library.py").write_text("", encoding="utf-8")
        (repo / "fco" / "update-fco.sh").write_text("", encoding="utf-8")

        mnt = self.tmp_path / "mnt"
        (mnt / "hoyo").mkdir(parents=True)
        (mnt / "SteamLibrary").mkdir(parents=True)

        cfg = uag.OrchestratorConfig(
            repo_dir=repo,
            mount_dir=mnt,
            log_dir=self.tmp_path / "logs",
            run_as_user="nasuser",
        )

        events: list[str] = []

        class FakeMount:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self) -> Path:
                events.append("mount")
                return mnt

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                events.append("unmount")

        def fake_stream(cmd: list[str], _logger, prefix: str = "", env=None) -> int:
            events.append(f"run:{prefix}:{cmd[-1]}")
            return 0

        def fake_refresh(_cfg, _logger):
            events.append("refresh_clones")
            return [
                nc.StepResult("lv_game_pc1", "OK", "ok"),
                nc.StepResult("lv_game_pc2", "SKIPPED", "Active iSCSI session"),
                nc.StepResult("lv_game_pc3", "OK", "ok"),
            ]

        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 48.0, 38.0)
        closed_master = nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.6, None)

        def fake_lv_info(_vg: str, lv: str):
            return healthy_pool if lv == "thinpool_game" else closed_master

        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", side_effect=fake_lv_info),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(nc, "build_user_command", side_effect=lambda cmd, run_as_user, extra_env=None: (cmd, {})),
            patch.object(nc, "run_streaming", side_effect=fake_stream),
            patch.object(rc_mod, "refresh_all_clones", side_effect=fake_refresh),
        ):
            rc = uag.orchestrate(cfg, self.logger)

        self.assertEqual(rc, 0)
        self.assertEqual(
            events,
            [
                "mount",
                f"run:[HoYo]:{mnt / 'hoyo'}",
                "run:[Steam]:auto",
                "unmount",
                f"run:[FCO]:{repo / 'fco' / 'update-fco.sh'}",
                "refresh_clones",
            ],
        )
        self.assertTrue(any("lv_game_pc2" in ln and "SKIPPED" in ln for ln in self.logger.lines))

    def test_orchestrate_aborts_when_tiny10_is_running(self) -> None:
        cfg = uag.OrchestratorConfig(log_dir=self.tmp_path / "logs")
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 48.0, 38.0)
        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="RUNNING"),
        ):
            rc = uag.orchestrate(cfg, self.logger)
        self.assertEqual(rc, 1)
        self.assertTrue(any("RUNNING" in line for line in self.logger.lines))

    def test_orchestrate_skips_clones_when_disabled_and_skips_quiesce_when_all_disabled(self) -> None:
        repo = self.tmp_path / "repo_skip_clones"
        (repo / "hoyo_sophon").mkdir(parents=True)
        (repo / "steamcmd").mkdir(parents=True)
        (repo / "fco").mkdir(parents=True)
        (repo / "hoyo_sophon" / "hoyo_nas_updater.py").write_text("", encoding="utf-8")
        (repo / "steamcmd" / "update_steam_library.py").write_text("", encoding="utf-8")
        (repo / "fco" / "update-fco.sh").write_text("", encoding="utf-8")

        mnt = self.tmp_path / "mnt_skip_clones"
        (mnt / "hoyo").mkdir(parents=True)
        (mnt / "SteamLibrary").mkdir(parents=True)

        cfg = uag.OrchestratorConfig(
            repo_dir=repo,
            mount_dir=mnt,
            log_dir=self.tmp_path / "logs",
            run_as_user="nasuser",
            run_clones=False,
        )

        events: list[str] = []

        class FakeMount:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self) -> Path:
                events.append("mount")
                return mnt

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                events.append("unmount")

        def fake_stream(cmd: list[str], _logger, prefix: str = "", env=None) -> int:
            events.append(f"run:{prefix}:{cmd[-1]}")
            return 0

        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 48.0, 38.0)
        closed_master = nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.6, None)

        def fake_lv_info(_vg: str, lv: str):
            return healthy_pool if lv == "thinpool_game" else closed_master

        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", side_effect=fake_lv_info),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(nc, "build_user_command", side_effect=lambda cmd, run_as_user, extra_env=None: (cmd, {})),
            patch.object(nc, "run_streaming", side_effect=fake_stream),
            patch.object(rc_mod, "refresh_all_clones") as mock_refresh,
        ):
            rc = uag.orchestrate(cfg, self.logger)

        self.assertEqual(rc, 0)
        mock_refresh.assert_not_called()
        self.assertEqual(
            events,
            [
                "mount",
                f"run:[HoYo]:{mnt / 'hoyo'}",
                "run:[Steam]:auto",
                "unmount",
                f"run:[FCO]:{repo / 'fco' / 'update-fco.sh'}",
            ],
        )

        all_off_cfg = uag.OrchestratorConfig(
            log_dir=self.tmp_path / "logs",
            run_hoyo=False,
            run_steam=False,
            run_fco=False,
            run_clones=False,
        )
        logger_off = _SilentLogger(self.tmp_path / "logs")
        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(cs, "MasterIscsiQuiesce") as mock_quiesce,
        ):
            rc_off = uag.orchestrate(all_off_cfg, logger_off)
        self.assertEqual(rc_off, 0)
        mock_quiesce.assert_not_called()

    def test_resolve_run_clones_and_arg_parser(self) -> None:
        self.assertTrue(uag.resolve_run_clones(None, None, {}))
        self.assertFalse(uag.resolve_run_clones(None, None, {"AUTO_REFRESH_CLONES": "false"}))
        self.assertTrue(uag.resolve_run_clones(None, True, {"AUTO_REFRESH_CLONES": "false"}))
        self.assertFalse(uag.resolve_run_clones(None, False, {"AUTO_REFRESH_CLONES": "true"}))
        self.assertFalse(uag.resolve_run_clones({"clones"}, False, {}))
        self.assertTrue(uag.resolve_run_clones({"clones"}, None, {"AUTO_REFRESH_CLONES": "false"}))
        self.assertFalse(uag.resolve_run_clones({"hoyo"}, None, {"AUTO_REFRESH_CLONES": "true"}))
        self.assertTrue(uag.resolve_run_clones({"hoyo"}, True, {}))
        with self.assertRaises(ValueError):
            uag.resolve_run_clones(None, None, {"AUTO_REFRESH_CLONES": "invalid"})

        parser = uag.build_arg_parser()
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx1:
                parser.parse_args(["--refresh-clones", "--skip-clones"])
            self.assertEqual(ctx1.exception.code, 2)
            with self.assertRaises(SystemExit) as ctx2:
                parser.parse_args(["--refresh-clones", "--no-refresh-clones"])
            self.assertEqual(ctx2.exception.code, 2)

        lock_path = self.tmp_path / "updater.lock"
        log_dir = self.tmp_path / "logs"
        seen_cfgs: list[uag.OrchestratorConfig] = []

        def fake_orchestrate(cfg: uag.OrchestratorConfig, _logger: nc.RunLogger) -> int:
            seen_cfgs.append(cfg)
            return 0

        with (
            patch.dict(os.environ, {"AUTO_REFRESH_CLONES": "false"}, clear=False),
            patch.object(uag, "orchestrate", side_effect=fake_orchestrate),
        ):
            rc = uag.main(["--lock-file", str(lock_path), "--log-dir", str(log_dir)])
        self.assertEqual(rc, 0)
        self.assertFalse(seen_cfgs[0].run_clones)

        with (
            patch.dict(os.environ, {"AUTO_REFRESH_CLONES": "false"}, clear=False),
            patch.object(uag, "orchestrate", side_effect=fake_orchestrate),
        ):
            rc_empty = uag.main(
                ["--clones", "", "--lock-file", str(lock_path), "--log-dir", str(log_dir)]
            )
        self.assertEqual(rc_empty, 0)
        self.assertEqual(seen_cfgs[-1].clones, ())

        with (
            patch.dict(os.environ, {"AUTO_REFRESH_CLONES": "bogus"}, clear=False),
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as ctx_bad_env,
        ):
            uag.main(["--lock-file", str(lock_path), "--log-dir", str(log_dir)])
        self.assertEqual(ctx_bad_env.exception.code, 2)

    def test_orchestrate_changed_exit_code_and_refresh_clones_if_changed(self) -> None:
        repo = self.tmp_path / "repo_if_changed"
        (repo / "hoyo_sophon").mkdir(parents=True)
        (repo / "steamcmd").mkdir(parents=True)
        (repo / "hoyo_sophon" / "hoyo_nas_updater.py").write_text("", encoding="utf-8")
        (repo / "steamcmd" / "update_steam_library.py").write_text("", encoding="utf-8")

        mnt = self.tmp_path / "mnt_if_changed"
        (mnt / "hoyo").mkdir(parents=True)
        (mnt / "SteamLibrary").mkdir(parents=True)

        class FakeMount:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self) -> Path:
                return mnt

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                pass

        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 48.0, 38.0)
        closed_master = nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.6, None)

        def fake_lv_info(_vg: str, lv: str):
            return healthy_pool if lv == "thinpool_game" else closed_master

        # 1) rc=0 (no changes) -> clones skipped when clones_only_if_changed=True
        cfg_noop = uag.OrchestratorConfig(
            repo_dir=repo,
            mount_dir=mnt,
            log_dir=self.tmp_path / "logs",
            run_as_user="nasuser",
            run_hoyo=False,
            run_steam=True,
            run_fco=False,
            run_clones=True,
            clones_only_if_changed=True,
        )
        logger_noop = _SilentLogger(self.tmp_path / "logs")
        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", side_effect=fake_lv_info),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(nc, "build_user_command", side_effect=lambda cmd, run_as_user, extra_env=None: (cmd, {})),
            patch.object(nc, "run_streaming", return_value=0),
            patch.object(rc_mod, "refresh_all_clones") as mock_refresh_noop,
        ):
            rc = uag.orchestrate(cfg_noop, logger_noop)
        self.assertEqual(rc, 0)
        mock_refresh_noop.assert_not_called()
        self.assertTrue(any("no game files changed" in ln for ln in logger_noop.lines))

        # 2) rc=20 -> StepResult UPDATED -> clones refreshed
        cfg_changed = uag.OrchestratorConfig(
            repo_dir=repo,
            mount_dir=mnt,
            log_dir=self.tmp_path / "logs",
            run_as_user="nasuser",
            run_hoyo=True,
            run_steam=False,
            run_fco=False,
            run_clones=True,
            clones_only_if_changed=True,
        )
        logger_changed = _SilentLogger(self.tmp_path / "logs")
        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", side_effect=fake_lv_info),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(nc, "build_user_command", side_effect=lambda cmd, run_as_user, extra_env=None: (cmd, {})),
            patch.object(nc, "run_streaming", return_value=uag.CHANGED_EXIT_CODE),
            patch.object(rc_mod, "refresh_all_clones", return_value=[nc.StepResult("lv_game_pc1", "OK", "ok")]) as mock_refresh_changed,
        ):
            rc = uag.orchestrate(cfg_changed, logger_changed)
        self.assertEqual(rc, 0)
        mock_refresh_changed.assert_called_once()
        self.assertTrue(any("HoYo" in ln and "UPDATED" in ln for ln in logger_changed.lines))

    def test_main_lock_wait_and_log_prefix(self) -> None:
        lock_path = self.tmp_path / "wait.lock"
        log_dir = self.tmp_path / "logs"

        # Invalid --log-prefix rejected
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx_bad:
            uag.main(["--log-prefix", "../evil"])
        self.assertEqual(ctx_bad.exception.code, 2)

        acquire_calls: list[float] = []

        class FakeLock:
            def __init__(self, path: Path) -> None:
                self.active_path = path

            def acquire(self, timeout: float = 0.0, poll_interval: float = 5.0) -> bool:
                acquire_calls.append(timeout)
                return len(acquire_calls) >= 2

            def release(self) -> None:
                pass

        seen_prefixes: list[str] = []

        class SpyLogger(nc.RunLogger):
            def __init__(self, d: Path, retention: int = 30, owner_user: str | None = None, file_prefix: str = "update") -> None:
                seen_prefixes.append(file_prefix)
                super().__init__(d, retention=retention, owner_user=owner_user, file_prefix=file_prefix)

        with (
            patch.object(nc, "ExclusiveLock", FakeLock),
            patch.object(nc, "RunLogger", SpyLogger),
            patch.object(uag, "orchestrate", return_value=0),
            redirect_stdout(io.StringIO()) as out,
        ):
            rc = uag.main(
                [
                    "--lock-file",
                    str(lock_path),
                    "--log-dir",
                    str(log_dir),
                    "--lock-wait",
                    "120",
                    "--log-prefix",
                    "steam-update",
                    "--refresh-clones-if-changed",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(acquire_calls, [0.0, 120.0])
        self.assertEqual(seen_prefixes, ["steam-update"])
        self.assertIn("Waiting up to 120s for lock", out.getvalue())
        self.assertTrue(list(log_dir.glob("steam-update-*.log")))

    def test_install_schedule_print_systemd_and_cron_and_times(self) -> None:
        installer = Path(__file__).resolve().parent / "install_schedule.sh"
        repo_dir = Path(__file__).resolve().parent
        dot_env = self.tmp_path / ".env"
        dot_env.write_text("NAS_RUN_AS_USER=nasuser\n", encoding="utf-8")
        base_env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in {
                "AUTO_REFRESH_CLONES",
                "CONFIG_PATH",
                "SYSTEMD_DIR",
                "LOCK_WAIT_SEC",
                "VM_UPDATE_TIMES",
                "UPDATE_TIMES",
                "STEAM_UPDATE_INTERVAL_MIN",
                "HOYO_UPDATE_INTERVAL_MIN",
                "ON_CALENDAR",
                "CRON_SCHEDULE",
                "RUN_AS_USER",
                "NAS_RUN_AS_USER",
                "NAS_ENV_FILE",
            }
        }
        base_env["NAS_ENV_FILE"] = str(dot_env)

        res_sd = subprocess.run(
            ["bash", str(installer), "--print"],
            env=base_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("VM_UPDATE_TIMES=04:00,06:00,08:00", res_sd.stdout)
        self.assertIn("STEAM_UPDATE_INTERVAL_MIN=10", res_sd.stdout)
        self.assertIn("HOYO_UPDATE_INTERVAL_MIN=10", res_sd.stdout)
        self.assertIn("GARENA_SCHEDULE_MODE=interval", res_sd.stdout)
        self.assertIn("GARENA_UPDATE_TIMES=04:00", res_sd.stdout)
        self.assertIn("GARENA_UPDATE_INTERVAL_MIN=30", res_sd.stdout)
        self.assertIn("AUTO_REFRESH_CLONES=true", res_sd.stdout)
        self.assertIn(f"EnvironmentFile=-{repo_dir}/.env", res_sd.stdout)
        self.assertIn("EnvironmentFile=-/etc/default/nas-game-updater", res_sd.stdout)
        for target in ("vm", "steam", "hoyo", "garena"):
            self.assertIn(f"nas-game-updater-{target}.service", res_sd.stdout)
            self.assertIn(f"nas-game-updater-{target}.timer", res_sd.stdout)
        self.assertNotIn("$'\\n'", res_sd.stdout)
        self.assertIn("OnCalendar=*-*-* 04,06,08:00:00", res_sd.stdout)
        self.assertIn("OnCalendar=*-*-* *:00/10:00", res_sd.stdout)
        self.assertIn("OnCalendar=*-*-* *:00/30:00", res_sd.stdout)
        self.assertIn("Persistent=false", res_sd.stdout)
        self.assertIn(
            "--skip-hoyo --skip-agl --skip-steam --skip-garena --lock-wait 14400 --log-prefix vm-update --run-as nasuser",
            res_sd.stdout,
        )
        self.assertIn(
            "--skip-hoyo --skip-agl --skip-fco --skip-garena --refresh-clones-if-changed --lock-wait 14400 --log-prefix steam-update --run-as nasuser",
            res_sd.stdout,
        )
        self.assertIn(
            "--skip-agl --skip-steam --skip-fco --skip-garena --refresh-clones-if-changed --lock-wait 14400 --log-prefix hoyo-update --run-as nasuser",
            res_sd.stdout,
        )
        self.assertIn(
            "--skip-hoyo --skip-agl --skip-steam --skip-fco --refresh-clones-if-changed --lock-wait 14400 --log-prefix garena-update --run-as nasuser",
            res_sd.stdout,
        )

        # Explicit RUN_AS_USER env var overrides .env
        res_override = subprocess.run(
            ["bash", str(installer), "--print"],
            env={**base_env, "RUN_AS_USER": "overrideuser"},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("--log-prefix vm-update --run-as overrideuser", res_override.stdout)

        res_cron = subprocess.run(
            ["bash", str(installer), "--cron", "--print"],
            env=base_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertNotIn("--log-prefix vm-update", res_cron.stdout)
        self.assertIn("*/10 * * * *", res_cron.stdout)

        res_cron_vm = subprocess.run(
            ["bash", str(installer), "--cron", "--enable-vm", "--print"],
            env=base_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("0 4,6,8 * * *", res_cron_vm.stdout)
        self.assertIn("*/10 * * * *", res_cron_vm.stdout)
        self.assertIn("AUTO_REFRESH_CLONES=true", res_cron_vm.stdout)
        self.assertIn("--log-prefix vm-update", res_cron_vm.stdout)
        self.assertIn("--log-prefix steam-update", res_cron_vm.stdout)
        self.assertIn("--log-prefix hoyo-update", res_cron_vm.stdout)

        # Install-time custom VM times + Steam/HoYo intervals
        res_custom_sd = subprocess.run(
            [
                "bash",
                str(installer),
                "--print",
                "--vm-times",
                "02:00,5:30AM,9am",
                "--steam-interval",
                "15",
                "--hoyo-interval",
                "2h",
            ],
            env=base_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("VM_UPDATE_TIMES=02:00,05:30,09:00", res_custom_sd.stdout)
        self.assertIn("STEAM_UPDATE_INTERVAL_MIN=15", res_custom_sd.stdout)
        self.assertIn("HOYO_UPDATE_INTERVAL_MIN=120", res_custom_sd.stdout)
        self.assertIn("OnCalendar=*-*-* 02,09:00:00", res_custom_sd.stdout)
        self.assertIn("OnCalendar=*-*-* 05:30:00", res_custom_sd.stdout)
        self.assertIn("OnCalendar=*-*-* *:00/15:00", res_custom_sd.stdout)
        self.assertIn("OnCalendar=*-*-* 00/02:00:00", res_custom_sd.stdout)

        res_custom_cron = subprocess.run(
            [
                "bash",
                str(installer),
                "--cron",
                "--enable-vm",
                "--print",
                "--times",
                "02:00,5:30,09:00",
                "--steam-interval",
                "30m",
                "--hoyo-interval",
                "24h",
            ],
            env=base_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("0 2,9 * * *", res_custom_cron.stdout)
        self.assertIn("30 5 * * *", res_custom_cron.stdout)
        self.assertIn("*/30 * * * *", res_custom_cron.stdout)
        self.assertIn("0 0 * * *", res_custom_cron.stdout)

        # Invalid time and invalid interval rejected cleanly
        res_bad_time = subprocess.run(
            ["bash", str(installer), "--print", "--times", "25:00"],
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res_bad_time.returncode, 0)
        self.assertIn("Invalid", res_bad_time.stderr)

        res_bad_interval = subprocess.run(
            ["bash", str(installer), "--print", "--steam-interval", "7"],
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res_bad_interval.returncode, 0)
        self.assertIn("Allowed values", res_bad_interval.stderr)

    def test_install_schedule_config_only_and_post_install_updates(self) -> None:
        installer = Path(__file__).resolve().parent / "install_schedule.sh"
        dot_env = self.tmp_path / "sched.env"
        dot_env.write_text("NAS_RUN_AS_USER=nasuser\n", encoding="utf-8")
        base_env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in {
                "AUTO_REFRESH_CLONES",
                "CONFIG_PATH",
                "SYSTEMD_DIR",
                "LOCK_WAIT_SEC",
                "VM_UPDATE_TIMES",
                "UPDATE_TIMES",
                "STEAM_UPDATE_INTERVAL_MIN",
                "HOYO_UPDATE_INTERVAL_MIN",
                "ON_CALENDAR",
                "CRON_SCHEDULE",
                "RUN_AS_USER",
                "NAS_RUN_AS_USER",
                "NAS_ENV_FILE",
            }
        }
        base_env["NAS_ENV_FILE"] = str(dot_env)

        res_help = subprocess.run(
            ["bash", str(installer), "--help"],
            env=base_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("--disable-clone-refresh", res_help.stdout)
        self.assertIn("--vm-times", res_help.stdout)
        self.assertIn("--steam-interval", res_help.stdout)
        self.assertIn("--hoyo-interval", res_help.stdout)
        self.assertIn("VM_UPDATE_TIMES", res_help.stdout)

        cfg_path = self.tmp_path / "default" / "nas-game-updater"
        systemd_dir = self.tmp_path / "systemd"
        cfg_env = {
            **base_env,
            "CONFIG_PATH": str(cfg_path),
            "SYSTEMD_DIR": str(systemd_dir),
        }

        # 1) Create default config
        res_create = subprocess.run(
            ["bash", str(installer), "--config-only"],
            env=cfg_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertTrue(cfg_path.is_file())
        cfg_text = cfg_path.read_text(encoding="utf-8")
        self.assertIn("AUTO_REFRESH_CLONES=true", cfg_text)
        self.assertIn("VM_UPDATE_TIMES=04:00,06:00,08:00", cfg_text)
        self.assertIn("STEAM_UPDATE_INTERVAL_MIN=10", cfg_text)
        self.assertIn("HOYO_UPDATE_INTERVAL_MIN=10", cfg_text)
        self.assertIn("Created", res_create.stdout)

        # 2) Preserve existing file when no explicit override flag passed
        custom_text = (
            "# Custom header\n"
            "STEAM_USER=alice\n"
            "AUTO_REFRESH_CLONES=false\n"
            "export AUTO_REFRESH_CLONES=true\n"
        )
        cfg_path.write_text(custom_text, encoding="utf-8")
        res_keep = subprocess.run(
            ["bash", str(installer), "--config-only"],
            env=cfg_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(cfg_path.read_text(encoding="utf-8"), custom_text)
        self.assertIn("Kept existing", res_keep.stdout)

        # 3) Explicit --disable-clone-refresh updates in place without adding unwanted keys
        subprocess.run(
            ["bash", str(installer), "--config-only", "--disable-clone-refresh"],
            env=cfg_env,
            capture_output=True,
            text=True,
            check=True,
        )
        updated_lines = cfg_path.read_text(encoding="utf-8").splitlines()
        self.assertIn("# Custom header", updated_lines)
        self.assertIn("STEAM_USER=alice", updated_lines)
        self.assertEqual(
            [line for line in updated_lines if "AUTO_REFRESH_CLONES=" in line],
            ["AUTO_REFRESH_CLONES=false"],
        )

        # 4) Existing config with legacy UPDATE_TIMES + --steam-interval 15
        cfg_path.write_text("STEAM_USER=bob\nUPDATE_TIMES=05:00,07:00\n", encoding="utf-8")
        res_show_legacy = subprocess.run(
            ["bash", str(installer), "--show-schedule"],
            env=cfg_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("05:00,07:00", res_show_legacy.stdout)

        subprocess.run(
            ["bash", str(installer), "--config-only", "--steam-interval", "15"],
            env=cfg_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(
            cfg_path.read_text(encoding="utf-8"),
            "STEAM_USER=bob\nUPDATE_TIMES=05:00,07:00\nSTEAM_UPDATE_INTERVAL_MIN=15\n",
        )

        # 5) Mock systemd install (migrating legacy unit) + post-install updates
        bin_dir = self.tmp_path / "mock_bin"
        bin_dir.mkdir()
        sys_log = self.tmp_path / "systemctl.log"
        fake_systemctl = bin_dir / "systemctl"
        fake_systemctl.write_text(
            f"#!/usr/bin/env bash\n"
            f"printf '%s\\n' \"$*\" >> {str(sys_log)!r}\n"
            f"if [[ \"$1\" == \"is-enabled\" || \"$1\" == \"is-active\" ]]; then exit 0; fi\n"
            f"exit 0\n",
            encoding="utf-8",
        )
        fake_systemctl.chmod(0o755)

        cron_store = self.tmp_path / "mock_crontab"
        fake_crontab = bin_dir / "crontab"
        fake_crontab.write_text(
            f"#!/usr/bin/env bash\n"
            f"if [[ \"$1\" == \"-l\" ]]; then\n"
            f"  if [[ -f {str(cron_store)!r} ]]; then cat {str(cron_store)!r}; fi\n"
            f"  exit 0\n"
            f"elif [[ \"$1\" == \"-r\" ]]; then\n"
            f"  rm -f {str(cron_store)!r}\n"
            f"  exit 0\n"
            f"elif [[ \"$1\" == \"-\" ]]; then\n"
            f"  cat > {str(cron_store)!r}\n"
            f"  exit 0\n"
            f"fi\n"
            f"exit 1\n",
            encoding="utf-8",
        )
        fake_crontab.chmod(0o755)

        mock_env = {**cfg_env, "PATH": f"{bin_dir}:{base_env.get('PATH', '')}"}

        systemd_dir.mkdir(parents=True, exist_ok=True)
        legacy_svc = systemd_dir / "nas-game-updater.service"
        legacy_tmr = systemd_dir / "nas-game-updater.timer"
        legacy_svc.write_text("[Service]\n", encoding="utf-8")
        legacy_tmr.write_text("[Timer]\n", encoding="utf-8")

        # Initial install with defaults removes legacy unit and installs 3 targets
        cfg_path.unlink(missing_ok=True)
        res_install = subprocess.run(
            ["bash", str(installer)],
            env=mock_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("Migrated and removed legacy", res_install.stdout)
        self.assertFalse(legacy_svc.exists())
        self.assertFalse(legacy_tmr.exists())

        vm_timer = systemd_dir / "nas-game-updater-vm.timer"
        steam_timer = systemd_dir / "nas-game-updater-steam.timer"
        hoyo_timer = systemd_dir / "nas-game-updater-hoyo.timer"
        vm_svc = systemd_dir / "nas-game-updater-vm.service"
        self.assertIn("OnCalendar=*-*-* 04,06,08:00:00", vm_timer.read_text(encoding="utf-8"))
        self.assertIn("OnCalendar=*-*-* *:00/10:00", steam_timer.read_text(encoding="utf-8"))
        self.assertIn("OnCalendar=*-*-* *:00/10:00", hoyo_timer.read_text(encoding="utf-8"))
        self.assertIn("TimeoutStartSec=infinity", vm_svc.read_text(encoding="utf-8"))

        # Post-install --set-vm-times (plus legacy UPDATE_TIMES cleanup) and --set-steam-interval
        cfg_path.write_text(
            "UPDATE_TIMES=04:00\nSTEAM_UPDATE_INTERVAL_MIN=10\nHOYO_UPDATE_INTERVAL_MIN=10\nAUTO_REFRESH_CLONES=true\n",
            encoding="utf-8",
        )
        sys_log.write_text("", encoding="utf-8")
        subprocess.run(
            ["bash", str(installer), "--targets", "vm", "--set-vm-times", "3AM,6:30AM,9AM"],
            env=mock_env,
            capture_output=True,
            text=True,
            check=True,
        )
        cfg_after_vm = cfg_path.read_text(encoding="utf-8")
        self.assertIn("VM_UPDATE_TIMES=03:00,06:30,09:00", cfg_after_vm)
        self.assertNotIn("\nUPDATE_TIMES=", "\n" + cfg_after_vm)
        vm_timer_text = vm_timer.read_text(encoding="utf-8")
        self.assertIn("OnCalendar=*-*-* 03,09:00:00", vm_timer_text)
        self.assertIn("OnCalendar=*-*-* 06:30:00", vm_timer_text)
        sys_calls = sys_log.read_text(encoding="utf-8")
        self.assertIn("daemon-reload", sys_calls)
        self.assertIn("restart nas-game-updater-vm.timer", sys_calls)
        self.assertNotIn("restart nas-game-updater-steam.timer", sys_calls)

        subprocess.run(
            ["bash", str(installer), "--targets", "steam", "--set-steam-interval", "30"],
            env=mock_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("STEAM_UPDATE_INTERVAL_MIN=30", cfg_path.read_text(encoding="utf-8"))
        self.assertIn("OnCalendar=*-*-* *:00/30:00", steam_timer.read_text(encoding="utf-8"))

        # Post-install manual edit of CONFIG_PATH + --update-schedule
        cfg_path.write_text(
            "VM_UPDATE_TIMES=01:15,07:15\nSTEAM_UPDATE_INTERVAL_MIN=20\nHOYO_UPDATE_INTERVAL_MIN=60\nAUTO_REFRESH_CLONES=false\n",
            encoding="utf-8",
        )
        subprocess.run(
            ["bash", str(installer), "--update-schedule"],
            env=mock_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("OnCalendar=*-*-* 01,07:15:00", vm_timer.read_text(encoding="utf-8"))
        self.assertIn("OnCalendar=*-*-* *:00/20:00", steam_timer.read_text(encoding="utf-8"))
        self.assertIn("OnCalendar=*-*-* 00/01:00:00", hoyo_timer.read_text(encoding="utf-8"))

        # --show-schedule reads CONFIG_PATH
        res_show = subprocess.run(
            ["bash", str(installer), "--show-schedule"],
            env=mock_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("01:15,07:15", res_show.stdout)
        self.assertIn("OnCalendar=*-*-* 01,07:15:00", res_show.stdout)
        self.assertIn("every 20 minute(s)", res_show.stdout)
        self.assertIn("every 60 minute(s)", res_show.stdout)

        # Cron install + post-install --cron --targets vm --set-times preserves AUTO_REFRESH_CLONES=false
        subprocess.run(
            ["bash", str(installer), "--cron", "--enable-vm", "--disable-clone-refresh"],
            env=mock_env,
            capture_output=True,
            text=True,
            check=True,
        )
        subprocess.run(
            ["bash", str(installer), "--cron", "--targets", "vm", "--set-times", "02:30,05:30"],
            env=mock_env,
            capture_output=True,
            text=True,
            check=True,
        )
        cron_text = cron_store.read_text(encoding="utf-8")
        self.assertIn("30 2,5 * * *", cron_text)
        self.assertIn("*/20 * * * *", cron_text)
        self.assertIn("0 */1 * * *", cron_text)
        self.assertIn("AUTO_REFRESH_CLONES=false", cron_text)

        # --cron --set-vm-times must actually write VM cron lines even without --enable-vm
        subprocess.run(
            ["bash", str(installer), "--cron", "--set-vm-times", "03:00,07:00"],
            env=mock_env,
            capture_output=True,
            text=True,
            check=True,
        )
        cron_text_vm = cron_store.read_text(encoding="utf-8")
        self.assertIn("0 3,7 * * *", cron_text_vm)

        # --cron --update-schedule must apply CONFIG_PATH edits to existing cron targets
        cfg_path.write_text(
            "VM_UPDATE_TIMES=01:00,09:00\n"
            "STEAM_UPDATE_INTERVAL_MIN=15\n"
            "HOYO_UPDATE_INTERVAL_MIN=20\n"
            "GARENA_SCHEDULE_MODE=daily\n"
            "GARENA_UPDATE_TIMES=04:30\n"
            "GARENA_UPDATE_INTERVAL_MIN=30\n"
            "AUTO_REFRESH_CLONES=false\n",
            encoding="utf-8",
        )
        subprocess.run(
            ["bash", str(installer), "--cron", "--update-schedule"],
            env=mock_env,
            capture_output=True,
            text=True,
            check=True,
        )
        cron_text_cfg = cron_store.read_text(encoding="utf-8")
        self.assertIn("0 1,9 * * *", cron_text_cfg)
        self.assertIn("*/15 * * * *", cron_text_cfg)
        self.assertIn("*/20 * * * *", cron_text_cfg)
        self.assertIn("30 4 * * *", cron_text_cfg)
        self.assertIn("AUTO_REFRESH_CLONES=false", cron_text_cfg)

        # --remove removes all 3 targets + legacy
        subprocess.run(
            ["bash", str(installer), "--remove"],
            env=mock_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertFalse(vm_timer.exists())
        self.assertFalse(steam_timer.exists())
        self.assertFalse(hoyo_timer.exists())

    def test_discard_detection_noatime_and_skip_fstrim_when_unchanged(self) -> None:
        sys_block = self.tmp_path / "sys_class_block"
        (sys_block / "dm-7" / "queue").mkdir(parents=True)
        (sys_block / "dm-7" / "queue" / "discard_max_bytes").write_text("0\n", encoding="utf-8")
        (sys_block / "dm-8" / "queue").mkdir(parents=True)
        (sys_block / "dm-8" / "queue" / "discard_max_bytes").write_text("4194304\n", encoding="utf-8")

        with patch.object(uag.os.path, "realpath", return_value="/dev/dm-7"):
            self.assertFalse(
                uag.block_device_supports_discard("/dev/mapper/vg-lv", sys_class_block=sys_block)
            )
        with patch.object(uag.os.path, "realpath", return_value="/dev/dm-8"):
            self.assertTrue(
                uag.block_device_supports_discard("/dev/mapper/vg-lv", sys_class_block=sys_block)
            )
        self.assertTrue(
            uag.block_device_supports_discard("/dev/mapper/nonexistent", sys_class_block=sys_block)
        )

        with patch.object(Path, "read_text", return_value="nodev\tsysfs\n\tntfs3\n"):
            drv, opts = uag.detect_ntfs_driver()
        self.assertEqual(drv, "ntfs3")
        self.assertIn("noatime", opts)

        # Verify MasterVolumeMount skips fstrim when skip_fstrim_reason is set and uses sync -f
        cfg = uag.OrchestratorConfig(mount_dir=self.tmp_path / "game_master_notrim")
        calls: list[list[str]] = []
        mounted_state = {"is_mounted": False}

        def fake_run_capture(cmd: list[str], env=None, timeout=None):
            calls.append(list(cmd))
            if cmd[0] == "mount":
                mounted_state["is_mounted"] = True
                return _cp(0)
            if cmd[0] == "umount":
                mounted_state["is_mounted"] = False
                return _cp(0)
            return _cp(0)

        master_info = nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.0, None)
        with (
            patch.object(nc, "run_capture", side_effect=fake_run_capture),
            patch.object(nc, "is_mountpoint", side_effect=lambda _p: mounted_state["is_mounted"]),
            patch.object(nc, "get_lv_info", return_value=master_info),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(uag, "probe_blkid_type", return_value="ntfs"),
            patch.object(nc, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
            patch.object(uag, "detect_ntfs_driver", return_value=("ntfs3", "iocharset=utf8,noatime")),
            patch.object(uag.shutil, "which", side_effect=lambda name: f"/sbin/{name}"),
        ):
            mgr = uag.MasterVolumeMount(cfg, self.logger)
            with mgr:
                mgr.skip_fstrim_reason = "no game files changed"

        cmd_names = [c[0] for c in calls]
        self.assertNotIn("fstrim", cmd_names)
        self.assertIn(["sync", "-f", str(cfg.mount_dir)], calls)

    def test_prealloc_only_on_rw_ntfs3_and_maintenance_mount_aborts_orchestrate(self) -> None:
        import maintenance_mount as mm

        master_info = nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.0, None)
        for ro_flag, expect_prealloc in ((False, True), (True, False)):
            cfg = uag.OrchestratorConfig(
                mount_dir=self.tmp_path / f"mnt_ro_{ro_flag}",
                dry_run=False,
            )
            calls: list[list[str]] = []
            mounted_state = {"is_mounted": False}

            def fake_run_capture(cmd: list[str], env=None, timeout=None):
                calls.append(list(cmd))
                if cmd[0] == "mount":
                    mounted_state["is_mounted"] = True
                elif cmd[0] == "umount":
                    mounted_state["is_mounted"] = False
                return _cp(0)

            with (
                patch.object(nc, "run_capture", side_effect=fake_run_capture),
                patch.object(nc, "is_mountpoint", side_effect=lambda _p: mounted_state["is_mounted"]),
                patch.object(nc, "get_lv_info", return_value=master_info),
                patch.object(nc, "find_mounted_children", return_value=[]),
                patch.object(uag, "probe_blkid_type", return_value="ntfs"),
                patch.object(nc, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
                patch.object(uag, "detect_ntfs_driver", return_value=("ntfs3", "iocharset=utf8,noatime")),
                patch.object(uag.shutil, "which", return_value=None),
            ):
                with uag.MasterVolumeMount(cfg, self.logger, read_only=ro_flag):
                    pass

            mount_cmds = [c for c in calls if c[0] == "mount"]
            self.assertEqual(len(mount_cmds), 1)
            opts = mount_cmds[0][mount_cmds[0].index("-o") + 1].split(",")
            self.assertEqual("prealloc" in opts, expect_prealloc)

        # Maintenance mount guard aborts _orchestrate_inner before touching VM or mounting
        maint_dir = self.tmp_path / "maint_state"
        maint_dir.mkdir(parents=True)
        (maint_dir / "master.json").write_text(
            '{"version":1,"target":"master","vg":"vg_raid0","lv":"lv_custom_master"}\n',
            encoding="utf-8",
        )
        cfg_abort = uag.OrchestratorConfig(
            vg="vg_raid0",
            master_lv="lv_custom_master",
            mount_dir=self.tmp_path / "mnt_abort",
            dry_run=False,
            maintenance_state_dir=maint_dir,
        )
        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(nc, "check_thinpool_headroom") as mock_pool,
            patch.object(uag, "MasterVolumeMount") as mock_mount,
        ):
            rc = uag._orchestrate_inner(cfg_abort, self.logger, 0.0)
        self.assertEqual(rc, 1)
        mock_pool.assert_not_called()
        mock_mount.assert_not_called()
        self.assertTrue(any("maintenance-mounted" in line for line in self.logger.lines))

    def test_orchestrate_fco_wine_runs_in_phase1_and_install_schedule_scales_limits(self) -> None:
        repo = self.tmp_path / "repo_wine"
        (repo / "hoyo_sophon").mkdir(parents=True)
        (repo / "steamcmd").mkdir(parents=True)
        (repo / "wine").mkdir(parents=True)
        (repo / "fco").mkdir(parents=True)
        (repo / "hoyo_sophon" / "hoyo_nas_updater.py").write_text("", encoding="utf-8")
        (repo / "steamcmd" / "update_steam_library.py").write_text("", encoding="utf-8")
        (repo / "wine" / "fco_update_wine.py").write_text("", encoding="utf-8")
        (repo / "fco" / "update-fco.sh").write_text("", encoding="utf-8")

        mnt = self.tmp_path / "mnt_wine"
        (mnt / "hoyo").mkdir(parents=True)
        (mnt / "SteamLibrary").mkdir(parents=True)

        cfg = uag.OrchestratorConfig(
            repo_dir=repo,
            mount_dir=mnt,
            log_dir=self.tmp_path / "logs",
            run_as_user="nasuser",
            run_hoyo=False,
            run_steam=True,
            run_fco=True,
            run_clones=True,
            clones_only_if_changed=True,
            fco_backend="wine",
        )

        events: list[str] = []

        class FakeMount:
            def __init__(self, _cfg, _logger) -> None:
                self.skip_fstrim_reason = None

            def __enter__(self) -> Path:
                events.append("mount")
                return mnt

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                events.append(f"unmount:skip={self.skip_fstrim_reason}")

        def fake_stream(cmd: list[str], _logger, prefix: str = "", env=None, **_kw) -> int:
            events.append(f"run:{prefix}:{Path(cmd[1]).name}")
            if prefix == "[FCO]":
                return uag.CHANGED_EXIT_CODE
            return 0

        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 48.0, 38.0)
        closed_master = nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.6, None)

        def fake_lv_info(_vg: str, lv: str):
            return healthy_pool if lv == "thinpool_game" else closed_master

        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", side_effect=fake_lv_info),
            patch.object(nc, "get_incus_vm_state", return_value="NOT_INSTALLED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(nc, "build_user_command", side_effect=lambda cmd, run_as_user, extra_env=None: (cmd, {})),
            patch.object(nc, "run_streaming", side_effect=fake_stream),
            patch.object(uag.mcc, "bump_master_generation") as mock_bump,
            patch.object(rc_mod, "refresh_all_clones", return_value=[nc.StepResult("lv_game_pc1", "OK", "ok")]) as mock_refresh,
        ):
            rc = uag.orchestrate(cfg, self.logger)

        self.assertEqual(rc, 0)
        self.assertEqual(
            events,
            [
                "mount",
                "run:[Steam]:update_steam_library.py",
                "run:[FCO]:fco_update_wine.py",
                "unmount:skip=None",
            ],
        )
        mock_bump.assert_called_once()
        mock_refresh.assert_called_once()

        # install_schedule.sh uses Wine-appropriate memory/tasks limits when FCO_BACKEND=wine
        installer = Path(__file__).resolve().parent / "install_schedule.sh"
        wine_env = {**os.environ, "RUN_AS_USER": "nasuser", "FCO_BACKEND": "wine"}
        res_wine = subprocess.run(
            ["bash", str(installer), "--print", "--targets", "vm"],
            env=wine_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("FC Online / Wine", res_wine.stdout)
        self.assertIn("MemoryMax=2560M", res_wine.stdout)
        self.assertIn("TasksMax=256", res_wine.stdout)

        # Root runtime directory setup uses stat.S_ISDIR and sets 0755 ownership without NameError
        rt_dir = self.tmp_path / "run_fco_wine"
        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(nc, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
            patch.object(uag.os, "fchown") as mock_chown,
            patch.object(uag.os, "fchmod") as mock_chmod,
        ):
            prepared = uag._prepare_fco_wine_runtime_dir("nasuser", self.logger, runtime_dir=rt_dir)
        self.assertEqual(prepared, rt_dir)
        self.assertTrue(rt_dir.is_dir())
        mock_chown.assert_called_once()
        mock_chmod.assert_called_once()
        self.assertEqual(mock_chmod.call_args.args[1], 0o755)

    def test_garena_schedule_custom_interval_daily_and_vm_disabled_by_default(self) -> None:
        installer = Path(__file__).resolve().parent / "install_schedule.sh"
        dot_env = self.tmp_path / "garena.env"
        dot_env.write_text("NAS_RUN_AS_USER=nasuser\n", encoding="utf-8")
        base_env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in {
                "AUTO_REFRESH_CLONES",
                "CONFIG_PATH",
                "SYSTEMD_DIR",
                "LOCK_WAIT_SEC",
                "VM_UPDATE_TIMES",
                "UPDATE_TIMES",
                "STEAM_UPDATE_INTERVAL_MIN",
                "HOYO_UPDATE_INTERVAL_MIN",
                "GARENA_SCHEDULE_MODE",
                "GARENA_UPDATE_TIMES",
                "GARENA_UPDATE_INTERVAL_MIN",
                "RUN_AS_USER",
                "NAS_RUN_AS_USER",
                "NAS_ENV_FILE",
            }
        }
        base_env["NAS_ENV_FILE"] = str(dot_env)

        # Custom user-defined X=45 minutes uses monotonic OnUnitActiveSec=45min
        res_45 = subprocess.run(
            ["bash", str(installer), "--print", "--targets", "garena", "--garena-interval", "45"],
            env=base_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("GARENA_SCHEDULE_MODE=interval", res_45.stdout)
        self.assertIn("GARENA_UPDATE_INTERVAL_MIN=45", res_45.stdout)
        self.assertIn("OnBootSec=2min", res_45.stdout)
        self.assertIn("OnUnitActiveSec=45min", res_45.stdout)
        self.assertNotIn("$'\\n'", res_45.stdout)

        # Daily mode at specific time(s)
        res_daily = subprocess.run(
            ["bash", str(installer), "--print", "--targets", "garena", "--garena-times", "04:00,16:30"],
            env=base_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("GARENA_SCHEDULE_MODE=daily", res_daily.stdout)
        self.assertIn("GARENA_UPDATE_TIMES=04:00,16:30", res_daily.stdout)
        self.assertIn("OnCalendar=*-*-* 04:00:00", res_daily.stdout)
        self.assertIn("OnCalendar=*-*-* 16:30:00", res_daily.stdout)

        # Default install disables legacy VM timer and enables steam, hoyo, garena
        cfg_path = self.tmp_path / "default_g" / "nas-game-updater"
        systemd_dir = self.tmp_path / "systemd_g"
        bin_dir = self.tmp_path / "mock_bin_g"
        bin_dir.mkdir()
        sys_log = self.tmp_path / "systemctl_g.log"
        fake_systemctl = bin_dir / "systemctl"
        fake_systemctl.write_text(
            f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> {str(sys_log)!r}\nexit 0\n",
            encoding="utf-8",
        )
        fake_systemctl.chmod(0o755)
        mock_env = {
            **base_env,
            "CONFIG_PATH": str(cfg_path),
            "SYSTEMD_DIR": str(systemd_dir),
            "PATH": f"{bin_dir}:{base_env.get('PATH', '')}",
        }
        subprocess.run(["bash", str(installer)], env=mock_env, capture_output=True, text=True, check=True)
        calls = sys_log.read_text(encoding="utf-8")
        self.assertIn("disable --now nas-game-updater-vm.timer", calls)
        self.assertIn("enable --now nas-game-updater-garena.timer", calls)
        self.assertIn("enable --now nas-game-updater-steam.timer", calls)
        self.assertIn("enable --now nas-game-updater-hoyo.timer", calls)
        self.assertTrue((systemd_dir / "nas-game-updater-garena.timer").is_file())

    def test_run_garena_update_skips_uninstalled_and_updates_installed(self) -> None:
        repo = self.tmp_path / "repo_g"
        (repo / "fco").mkdir(parents=True)
        (repo / "fco" / "fco_gpipe_tui.py").write_text("", encoding="utf-8")
        mnt = self.tmp_path / "mnt_g"
        mnt.mkdir()
        cfg = uag.OrchestratorConfig(
            repo_dir=repo,
            mount_dir=mnt,
            garena_subdir="32837",
            run_as_user="nasuser",
            run_hoyo=False,
            run_steam=False,
            run_garena=True,
            run_fco=False,
            run_clones=False,
        )

        # Not installed -> SKIPPED
        res_skip = uag.run_garena_update(cfg, mnt, self.logger)
        self.assertEqual(res_skip.status, "SKIPPED")

        # Installed -> invokes fco_gpipe_tui.py --sync --progress-markers
        (mnt / "32837" / ".gpipe").mkdir(parents=True)
        seen_cmds: list[list[str]] = []

        def fake_stream(cmd, _logger, prefix="", env=None, term_grace_sec=None):
            seen_cmds.append(list(cmd))
            return uag.CHANGED_EXIT_CODE

        with (
            patch.object(nc, "build_user_command", side_effect=lambda cmd, run_as_user, extra_env=None: (cmd, {})),
            patch.object(nc, "run_streaming", side_effect=fake_stream),
        ):
            res_upd = uag.run_garena_update(cfg, mnt, self.logger)
        self.assertEqual(res_upd.status, "UPDATED")
        self.assertEqual(len(seen_cmds), 1)
        self.assertIn("--sync", seen_cmds[0])
        self.assertIn("--progress-markers", seen_cmds[0])

    def test_fco_vm_changed_exit_code_contract_and_no_bump_on_noop(self) -> None:
        repo = self.tmp_path / "repo_fco_contract"
        (repo / "fco").mkdir(parents=True)
        (repo / "fco" / "update-fco.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")

        seen_extra_envs: list[dict[str, str]] = []

        def fake_build(cmd, run_as_user, extra_env=None):
            seen_extra_envs.append(dict(extra_env or {}))
            return cmd, {}

        cfg = uag.OrchestratorConfig(
            repo_dir=repo,
            mount_dir=self.tmp_path / "mnt_fco",
            log_dir=self.tmp_path / "logs",
            vg="zpool_games",
            storage_backend="zfs",
            fco_backend="vm",
            run_as_user="nasuser",
            run_hoyo=False,
            run_steam=False,
            run_garena=False,
            run_fco=True,
            run_clones=True,
            clones_only_if_changed=True,
        )

        import zfs_backend as zb

        # 1) rc=0 (no update) -> OK, NO master gen bump, NO @gen snapshot, NO clone refresh
        fake_pool = {
            "name": "zpool_games",
            "cap_percent": 20.0,
            "alloc_bytes": 2 * 10**11,
            "free_bytes": 10**12,
            "health": "ONLINE",
        }
        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(zb, "query_pool_headroom", return_value=fake_pool),
            patch.object(zb, "create_pre_mutation_snapshot"),
            patch.object(zb, "shrink_arc_before_vm_start", return_value={"shrunk": False}),
            patch.object(zb, "ensure_master_generation_snapshot") as mock_snap_noop,
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag.cs, "MasterIscsiQuiesce", return_value=unittest.mock.MagicMock(__enter__=unittest.mock.MagicMock(), __exit__=unittest.mock.MagicMock(return_value=False))),
            patch.object(uag.cs, "verify_master_quiescent"),
            patch.object(uag.wr, "recover_swapped_links_if_needed"),
            patch.object(uag, "_prepare_fco_status_file"),
            patch.object(nc, "build_user_command", side_effect=fake_build),
            patch.object(nc, "run_streaming", return_value=0),
            patch.object(nc, "udev_settle"),
            patch.object(uag.mcc, "bump_master_generation") as mock_bump_noop,
            patch.object(rc_mod, "refresh_all_clones") as mock_refresh_noop,
        ):
            rc_noop = uag._orchestrate_inner(cfg, self.logger, 0.0)
        self.assertEqual(rc_noop, 0)
        self.assertEqual(seen_extra_envs[-1].get("CHANGED_EXIT_CODE"), str(uag.CHANGED_EXIT_CODE))
        mock_bump_noop.assert_not_called()
        mock_snap_noop.assert_not_called()
        mock_refresh_noop.assert_not_called()

        # 2) rc=20 (UPDATED) -> UPDATED, bumps master gen, takes @gen snapshot, refreshes clones
        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(zb, "query_pool_headroom", return_value=fake_pool),
            patch.object(zb, "create_pre_mutation_snapshot"),
            patch.object(zb, "shrink_arc_before_vm_start", return_value={"shrunk": False}),
            patch.object(zb, "ensure_master_generation_snapshot") as mock_snap_upd,
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag.cs, "MasterIscsiQuiesce", return_value=unittest.mock.MagicMock(__enter__=unittest.mock.MagicMock(), __exit__=unittest.mock.MagicMock(return_value=False))),
            patch.object(uag.cs, "verify_master_quiescent"),
            patch.object(uag.wr, "recover_swapped_links_if_needed"),
            patch.object(uag, "_prepare_fco_status_file"),
            patch.object(nc, "build_user_command", side_effect=fake_build),
            patch.object(nc, "run_streaming", return_value=uag.CHANGED_EXIT_CODE),
            patch.object(nc, "udev_settle"),
            patch.object(uag.mcc, "bump_master_generation", return_value={"master_gen": 7}) as mock_bump_upd,
            patch.object(uag.mcc, "get_master_state", return_value={"master_gen": 7}),
            patch.object(rc_mod, "refresh_all_clones", return_value=[nc.StepResult("lv_game_pc1", "OK", "ok")]) as mock_refresh_upd,
        ):
            rc_upd = uag._orchestrate_inner(cfg, self.logger, 0.0)
        self.assertEqual(rc_upd, 0)
        mock_bump_upd.assert_called_once()
        mock_snap_upd.assert_called_once()
        self.assertEqual(mock_snap_upd.call_args.kwargs.get("generation"), 7)
        mock_refresh_upd.assert_called_once()

    def test_master_mount_uses_zfs_backend_for_lv_info_and_holders(self) -> None:
        cfg = uag.OrchestratorConfig(
            vg="zpool_games",
            master_lv="lv_game_master",
            mount_dir=self.tmp_path / "mnt_zfs",
            storage_backend="zfs",
        )
        open_zvol = nc.LvInfo("zpool_games", "lv_game_master", "Vwi-aotz--", "", "zpool_games")
        closed_zvol = nc.LvInfo("zpool_games", "lv_game_master", "Vwi-a-tz--", "", "zpool_games")
        lv_calls: list[str | None] = []
        holder_calls: list[tuple[str, str, str | None]] = []

        def fake_get_lv_info(vg: str, lv: str, *, backend: str | None = None):
            lv_calls.append(backend)
            return open_zvol if len(lv_calls) == 1 else closed_zvol

        def fake_inspect_holders(vg: str, lv: str, *, backend: str | None = None):
            holder_calls.append((vg, lv, backend))
            return nc.OpenLvHolders(dm_holders=[("lv_game_master1", "dm-0")])

        with (
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "get_lv_info", side_effect=fake_get_lv_info),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(cs, "inspect_lv_holders", side_effect=fake_inspect_holders),
            patch.object(uag, "_are_stale_kpartx_maps", return_value=True),
            patch.object(uag, "detach_kpartx_maps", return_value=(True, "")),
            patch.object(uag.MasterVolumeMount, "_expose_ntfs_device", return_value="/dev/zvol/zpool_games/lv_game_master-part2"),
            patch.object(nc, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
            patch.object(uag, "detect_ntfs_driver", return_value=("ntfs3", "")),
            patch.object(nc, "run_capture", return_value=_cp(0)),
            patch.object(uag.MasterVolumeMount, "_teardown"),
        ):
            with uag.MasterVolumeMount(cfg, self.logger):
                pass

        self.assertEqual(lv_calls, ["zfs", "zfs"])
        self.assertEqual(holder_calls, [("zpool_games", "lv_game_master", "zfs")])

        # Also verifies TypeError fallback when inspect_lv_holders mock lacks backend kwarg
        fallback_calls: list[tuple[str, str]] = []

        def legacy_inspect(vg: str, lv: str):
            fallback_calls.append((vg, lv))
            return nc.OpenLvHolders(lio_backstores=[("iblock_0/master", "/dev/zvol/zpool_games/lv_game_master")])

        with (
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "get_lv_info", return_value=open_zvol),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(cs, "inspect_lv_holders", side_effect=legacy_inspect),
            patch.object(uag, "_are_stale_kpartx_maps", return_value=False),
        ):
            with self.assertRaises(nc.SafetyAbortError):
                with uag.MasterVolumeMount(cfg, self.logger):
                    pass
        self.assertEqual(fallback_calls, [("zpool_games", "lv_game_master")])

    def test_orchestrator_config_resolves_default_subdirs_dynamically(self) -> None:
        with patch.dict(
            os.environ,
            {
                "NAS_HOYO_SUBDIR": "CustomHoyo",
                "NAS_STEAM_SUBDIR": "CustomSteam",
                "NAS_GARENA_SUBDIR": "CustomGarena",
            },
            clear=False,
        ):
            cfg = uag.OrchestratorConfig()
        self.assertEqual(cfg.hoyo_subdir, "CustomHoyo")
        self.assertEqual(cfg.steam_subdir, "CustomSteam")
        self.assertEqual(cfg.garena_subdir, "CustomGarena")


if __name__ == "__main__":
    unittest.main()
