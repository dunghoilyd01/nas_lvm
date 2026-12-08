#!/usr/bin/env python3
"""Comprehensive unit & integration tests for update_all_games.py and install_schedule.sh."""

from __future__ import annotations

from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import update_all_games as uag


def _cp(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


class _SilentLogger(uag.RunLogger):
    def __init__(self, tmp_dir: Path) -> None:
        super().__init__(tmp_dir)
        self.lines: list[str] = []

    def log(self, message: str) -> None:
        self.lines.append(str(message))


# ---------------------------------------------------------------------------
# Fake rtslib_fb hierarchy for LIO iSCSI clone refresh tests
# ---------------------------------------------------------------------------


class _FakeMappedLUN:
    def __init__(self, node_acl, mapped_lun: int, tpg_lun, write_protect: bool = False) -> None:
        self.node_acl = node_acl
        self.mapped_lun = int(mapped_lun)
        self.tpg_lun = tpg_lun
        self.write_protect = bool(write_protect)
        node_acl.mapped_luns.append(self)

    def delete(self) -> None:
        if self in self.node_acl.mapped_luns:
            self.node_acl.mapped_luns.remove(self)


class _FakeNodeACL:
    def __init__(self, node_wwn: str, session=None) -> None:
        self.node_wwn = node_wwn
        self.session = session
        self.mapped_luns: list[_FakeMappedLUN] = []


class _FakeLUN:
    def __init__(self, tpg, storage_object, lun: int) -> None:
        self.parent_tpg = tpg
        self.storage_object = storage_object
        self.lun = int(lun)
        self.deleted = False
        tpg.luns.append(self)

    def delete(self) -> None:
        self.deleted = True
        if self in self.parent_tpg.luns:
            self.parent_tpg.luns.remove(self)


class _FakeTPG:
    def __init__(self, target, tag: int = 1) -> None:
        self.parent_target = target
        self.tag = tag
        self.luns: list[_FakeLUN] = []
        self.node_acls: list[_FakeNodeACL] = []
        target.tpgs.append(self)


class _FakeFabric:
    def __init__(self, name: str = "iscsi") -> None:
        self.name = name


class _FakeTarget:
    def __init__(self, wwn: str, fabric: str = "iscsi") -> None:
        self.wwn = wwn
        self.fabric_module = _FakeFabric(fabric)
        self.tpgs: list[_FakeTPG] = []


class _FakeBlockSO:
    def __init__(
        self,
        name: str,
        dev: str,
        wwn: str | None = None,
        readonly: bool = False,
        attributes: dict | None = None,
        registry: list | None = None,
    ) -> None:
        self.plugin = "block"
        self.name = name
        self.udev_path = dev
        self.wwn = wwn or f"auto-wwn-{name}"
        self.readonly = readonly
        self.attributes = dict(attributes or {})
        self.deleted = False
        self._registry = registry
        if registry is not None:
            registry.append(self)

    def dump(self) -> dict:
        return {
            "plugin": self.plugin,
            "name": self.name,
            "dev": self.udev_path,
            "wwn": self.wwn,
            "readonly": self.readonly,
            "attributes": dict(self.attributes),
        }

    def set_attribute(self, key: str, val: str) -> None:
        self.attributes[key] = val

    def delete(self) -> None:
        self.deleted = True
        if self._registry is not None and self in self._registry:
            self._registry.remove(self)


def _make_fake_rtslib(storage_objects: list[_FakeBlockSO], targets: list[_FakeTarget]):
    mod = types.SimpleNamespace()
    mod.saved_count = 0

    class FakeRTSRoot:
        @property
        def storage_objects(self):
            return list(storage_objects)

        @property
        def targets(self):
            return list(targets)

        @property
        def tpgs(self):
            out = []
            for t in targets:
                out.extend(t.tpgs)
            return out

        def save_to_file(self) -> None:
            mod.saved_count += 1

    def create_block_so(name: str, dev: str, wwn: str | None = None, readonly: bool = False):
        return _FakeBlockSO(
            name=name,
            dev=dev,
            wwn=wwn,
            readonly=readonly,
            registry=storage_objects,
        )

    mod.RTSRoot = FakeRTSRoot
    mod.BlockStorageObject = create_block_so
    mod.LUN = _FakeLUN
    mod.MappedLUN = _FakeMappedLUN
    return mod


# ---------------------------------------------------------------------------
# Unit & Integration Tests
# ---------------------------------------------------------------------------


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

        # p1 is MSR (no filesystem), p2 is 1.56T NTFS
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

    def test_thinpool_headroom_guard(self) -> None:
        cfg = uag.OrchestratorConfig()
        healthy = uag.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 47.99, 38.36)
        with patch.object(uag, "get_lv_info", return_value=healthy):
            self.assertIsNotNone(uag.check_thinpool_headroom(cfg, self.logger))

        full_data = uag.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 96.5, 40.0)
        with patch.object(uag, "get_lv_info", return_value=full_data):
            with self.assertRaises(uag.SafetyAbortError):
                uag.check_thinpool_headroom(cfg, self.logger)

        full_meta = uag.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 50.0, 95.1)
        with patch.object(uag, "get_lv_info", return_value=full_meta):
            with self.assertRaises(uag.SafetyAbortError):
                uag.check_thinpool_headroom(cfg, self.logger)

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

        master_info = uag.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.62, None)
        blkid_map = {
            "/dev/vg_raid0/lv_game_master": "",
            "/dev/mapper/vg_raid0-lv_game_masterp1": "",
            "/dev/mapper/vg_raid0-lv_game_masterp2": "ntfs",
        }
        with (
            patch.object(uag, "run_capture", side_effect=fake_run_capture),
            patch.object(uag, "get_lv_info", return_value=master_info),
            patch.object(uag, "find_mounted_children", return_value=[]),
            patch.object(uag, "probe_blkid_type", side_effect=lambda d: blkid_map[d]),
            patch.object(uag, "get_blockdev_size", return_value=10**12),
            patch.object(uag, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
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
        # Ensure kpartx -dvs ran AFTER umount
        umount_idx = max(i for i, c in enumerate(calls) if c[0] == "umount")
        kpartx_del_idx = max(i for i, c in enumerate(calls) if c[0] == "kpartx" and "-dvs" in c)
        self.assertGreater(kpartx_del_idx, umount_idx)

    def test_master_mount_losetup_fallback_when_no_kpartx(self) -> None:
        cfg = uag.OrchestratorConfig(mount_dir=self.tmp_path / "game_master_loop")
        calls: list[list[str]] = []
        mounted_state = {"is_mounted": False}

        def fake_run_capture(cmd: list[str], env=None, timeout=None):
            calls.append(list(cmd))
            if cmd[0] == "mountpoint":
                return _cp(0 if mounted_state["is_mounted"] else 1)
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

        master_info = uag.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.62, None)
        with (
            patch.object(uag, "run_capture", side_effect=fake_run_capture),
            patch.object(uag, "get_lv_info", return_value=master_info),
            patch.object(uag, "find_mounted_children", return_value=[]),
            patch.object(
                uag,
                "probe_blkid_type",
                side_effect=lambda d: "ntfs" if d == "/dev/loop7p1" else "",
            ),
            patch.object(uag, "get_blockdev_size", return_value=10**12),
            patch.object(uag, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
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

    def test_lio_session_detection_catches_demo_mode_and_static_acls(self) -> None:
        cfgfs = self.tmp_path / "configfs"
        iqn = "iqn.2026-01.lan.nas-host:game-pc1"
        tpg = cfgfs / "iscsi" / iqn / "tpgt_1"
        tpg.mkdir(parents=True)

        # Initially idle
        self.assertEqual(uag.check_lio_tpg_active_sessions(iqn, 1, configfs_root=cfgfs), [])

        # Dynamic (demo-mode) session active
        (tpg / "dynamic_sessions").write_text("iqn.1991-05.com.microsoft:gaming-pc1\n", encoding="utf-8")
        dyn = uag.check_lio_tpg_active_sessions(iqn, 1, configfs_root=cfgfs)
        self.assertTrue(any(s.startswith("dynamic:") for s in dyn))
        (tpg / "dynamic_sessions").write_text("", encoding="utf-8")

        # Static ACL session active
        acl_dir = tpg / "acls" / "iqn.1991-05.com.microsoft:gaming-pc1"
        acl_dir.mkdir(parents=True)
        (acl_dir / "info").write_text(
            "InitiatorName: iqn.1991-05.com.microsoft:gaming-pc1\n"
            "Session State: TARG_SESS_STATE_LOGGED_IN\n",
            encoding="utf-8",
        )
        acl_sess = uag.check_lio_tpg_active_sessions(iqn, 1, configfs_root=cfgfs)
        self.assertTrue(any(s.startswith("acl:") for s in acl_sess))

        # Static ACL present, no active session
        (acl_dir / "info").write_text("No active iSCSI Session for Initiator Endpoint\n", encoding="utf-8")
        self.assertEqual(uag.check_lio_tpg_active_sessions(iqn, 1, configfs_root=cfgfs), [])

        # Fabric statistics fallback
        stats_dir = cfgfs / "iscsi" / iqn / "fabric_statistics" / "iscsi_instance"
        stats_dir.mkdir(parents=True)
        (stats_dir / "sessions").write_text("1\n", encoding="utf-8")
        self.assertEqual(
            uag.check_lio_tpg_active_sessions(iqn, 1, configfs_root=cfgfs),
            ["fabric_sessions:1"],
        )

    def test_lio_clone_refresh_preserves_wwn_and_skips_active_pc(self) -> None:
        cfg = uag.OrchestratorConfig(clones=("lv_game_pc1", "lv_game_pc2"))
        cfgfs = self.tmp_path / "configfs"

        storage_objects: list[_FakeBlockSO] = []
        targets: list[_FakeTarget] = []

        # PC1: idle, with explicit WWN and static ACL MappedLUN
        so1 = _FakeBlockSO(
            name="game_pc1",
            dev="/dev/vg_raid0/lv_game_pc1",
            wwn="11111111-2222-3333-4444-555555555555",
            attributes={"emulate_tpu": "1"},
            registry=storage_objects,
        )
        t1 = _FakeTarget("iqn.2026-01.lan.nas-host:game-pc1")
        tpg1 = _FakeTPG(t1, tag=1)
        lun1 = _FakeLUN(tpg1, so1, lun=0)
        acl1 = _FakeNodeACL("iqn.1991-05.com.microsoft:pc1", session=None)
        _FakeMappedLUN(acl1, mapped_lun=0, tpg_lun=lun1, write_protect=False)
        tpg1.node_acls.append(acl1)
        targets.append(t1)

        # PC2: busy (active demo-mode session in configfs)
        so2 = _FakeBlockSO(
            name="game_pc2",
            dev="/dev/vg_raid0/lv_game_pc2",
            wwn="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            registry=storage_objects,
        )
        t2 = _FakeTarget("iqn.2026-01.lan.nas-host:game-pc2")
        tpg2 = _FakeTPG(t2, tag=1)
        _FakeLUN(tpg2, so2, lun=0)
        targets.append(t2)
        (cfgfs / "iscsi" / t2.wwn / "tpgt_1").mkdir(parents=True)
        (cfgfs / "iscsi" / t2.wwn / "tpgt_1" / "dynamic_sessions").write_text(
            "iqn.1991-05.com.microsoft:pc2\n", encoding="utf-8"
        )

        fake_rtslib = _make_fake_rtslib(storage_objects, targets)
        lvm_cmds: list[list[str]] = []

        def fake_run_capture(cmd: list[str], env=None, timeout=None):
            lvm_cmds.append(list(cmd))
            return _cp(0)

        closed_clone = uag.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-a-tz--", "lv_game_master", "thinpool_game", 44.4, None)
        with (
            patch.object(uag, "run_capture", side_effect=fake_run_capture),
            patch.object(uag, "get_lv_info", return_value=closed_clone),
        ):
            res1 = uag._refresh_clone_via_lio(cfg, "lv_game_pc1", self.logger, fake_rtslib, cfgfs)
            res2 = uag._refresh_clone_via_lio(cfg, "lv_game_pc2", self.logger, fake_rtslib, cfgfs)

        assert res1 is not None and res2 is not None
        self.assertEqual(res1.status, "OK")
        self.assertEqual(res2.status, "SKIPPED")

        # Verify lvremove + lvcreate --setactivationskip n ran ONLY for pc1
        self.assertIn(["lvremove", "-y", "vg_raid0/lv_game_pc1"], lvm_cmds)
        self.assertIn(
            [
                "lvcreate",
                "--snapshot",
                "--setactivationskip",
                "n",
                "--name",
                "lv_game_pc1",
                "vg_raid0/lv_game_master",
            ],
            lvm_cmds,
        )
        self.assertFalse(any("lv_game_pc2" in " ".join(c) for c in lvm_cmds))

        # Verify PC1 backstore was re-attached with the EXACT original WWN and saved
        recreated_so1 = next(so for so in storage_objects if so.name == "game_pc1")
        self.assertIsNot(recreated_so1, so1)
        self.assertEqual(recreated_so1.wwn, "11111111-2222-3333-4444-555555555555")
        self.assertEqual(recreated_so1.attributes.get("emulate_tpu"), "1")
        self.assertEqual(len(tpg1.luns), 1)
        self.assertIs(tpg1.luns[0].storage_object, recreated_so1)
        self.assertEqual(fake_rtslib.saved_count, 1)

    def test_parse_tgtadm_and_refresh_idle_vs_busy(self) -> None:
        tgt_output = """
Target 1: iqn.2026-01.lan.nas-host:game-pc1
    System information:
        Driver: iscsi
        State: ready
    I_T nexus information:
    LUN information:
        LUN: 0
            Type: controller
            Backing store path: None
        LUN: 1
            Type: disk
            SCSI ID: IET 00010001
            SCSI SN: beaf11
            Backing store path: /dev/vg_raid0/lv_game_pc1
Target 2: iqn.2026-01.lan.nas-host:game-pc2
    I_T nexus information:
        I_T nexus: 4
            Initiator: iqn.1991-05.com.microsoft:pc2
    LUN information:
        LUN: 1
            Type: disk
            SCSI ID: IET 00020001
            SCSI SN: beaf21
            Backing store path: /dev/vg_raid0/lv_game_pc2
"""
        parsed = uag.parse_tgtadm_targets(tgt_output)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0].tid, 1)
        self.assertEqual(parsed[0].lun, 1)
        self.assertEqual(parsed[0].active_sessions, [])
        self.assertEqual(parsed[0].scsi_sn, "beaf11")
        self.assertEqual(len(parsed[1].active_sessions), 1)

        cfg = uag.OrchestratorConfig()
        cmds: list[list[str]] = []

        def fake_run_capture(cmd: list[str], env=None, timeout=None):
            cmds.append(list(cmd))
            if cmd[0] == "tgtadm" and "show" in cmd:
                return _cp(0, tgt_output)
            return _cp(0)

        idle_lv = uag.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-a-tz--", "lv_game_master", "thinpool_game", 44.0, None)
        with (
            patch.object(uag.shutil, "which", return_value="/usr/sbin/tgtadm"),
            patch.object(uag, "run_capture", side_effect=fake_run_capture),
            patch.object(uag, "get_lv_info", return_value=idle_lv),
        ):
            r1 = uag._refresh_clone_via_tgt(cfg, "lv_game_pc1", self.logger)
            r2 = uag._refresh_clone_via_tgt(cfg, "lv_game_pc2", self.logger)

        assert r1 is not None and r2 is not None
        self.assertEqual(r1.status, "OK")
        self.assertEqual(r2.status, "SKIPPED")
        self.assertTrue(any(c[0] == "tgtadm" and "delete" in c for c in cmds))
        self.assertTrue(any(c[0] == "tgtadm" and "new" in c for c in cmds))
        self.assertTrue(
            any(c[0] == "tgtadm" and "update" in c and "scsi_id=IET 00010001,scsi_sn=beaf11" in c for c in cmds)
        )

    def test_orchestrate_enforces_strict_phase_order(self) -> None:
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
            return [uag.StepResult(c, "OK", "ok") for c in cfg.clones]

        healthy_pool = uag.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 48.0, 38.0)
        closed_master = uag.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.6, None)

        def fake_lv_info(vg: str, lv: str):
            return healthy_pool if lv == "thinpool_game" else closed_master

        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(uag, "get_lv_info", side_effect=fake_lv_info),
            patch.object(uag, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "is_mountpoint", return_value=False),
            patch.object(uag, "find_mounted_children", return_value=[]),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(uag, "build_user_command", side_effect=lambda cmd, run_as_user, extra_env=None: (cmd, {})),
            patch.object(uag, "run_streaming", side_effect=fake_stream),
            patch.object(uag, "refresh_all_clones", side_effect=fake_refresh),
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

    def test_orchestrate_aborts_when_tiny10_is_running(self) -> None:
        cfg = uag.OrchestratorConfig(log_dir=self.tmp_path / "logs")
        healthy_pool = uag.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 48.0, 38.0)
        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(uag, "get_lv_info", return_value=healthy_pool),
            patch.object(uag, "get_incus_vm_state", return_value="RUNNING"),
        ):
            rc = uag.orchestrate(cfg, self.logger)
        self.assertEqual(rc, 1)
        self.assertTrue(any("RUNNING" in line for line in self.logger.lines))

    def test_install_schedule_print_systemd_and_cron(self) -> None:
        installer = Path(__file__).resolve().parent / "install_schedule.sh"

        res_sd = subprocess.run(
            ["bash", str(installer), "--print"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("AUTO_REFRESH_CLONES=true", res_sd.stdout)
        self.assertIn("EnvironmentFile=-/etc/default/nas-game-updater", res_sd.stdout)
        self.assertIn("OnCalendar=*-*-* 04,06,08:00:00", res_sd.stdout)
        self.assertIn("Persistent=false", res_sd.stdout)
        self.assertIn("update_all_games.py --run-as nasuser", res_sd.stdout)

        res_cron = subprocess.run(
            ["bash", str(installer), "--cron", "--print"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("0 4,6,8 * * *", res_cron.stdout)
        self.assertIn("AUTO_REFRESH_CLONES=true", res_cron.stdout)
        self.assertIn("update_all_games.py", res_cron.stdout)

    def test_parse_bool_flag_and_resolve_run_clones(self) -> None:
        for val in ("1", "true", "TRUE", " yes ", "on", "enable", "ENABLED"):
            self.assertTrue(uag.parse_bool_flag(val), f"expected True for {val!r}")
        for val in ("0", "false", "FALSE", " no ", "off", "disable", "Disabled"):
            self.assertFalse(uag.parse_bool_flag(val), f"expected False for {val!r}")
        self.assertTrue(uag.parse_bool_flag(None, default=True))
        self.assertFalse(uag.parse_bool_flag("   ", default=False))
        with self.assertRaises(ValueError):
            uag.parse_bool_flag("maybe")

        # Precedence matrix:
        # 1) Default env (unset) -> True
        self.assertTrue(uag.resolve_run_clones(None, None, {}))
        # 2) AUTO_REFRESH_CLONES=false disables Phase 3 by default
        self.assertFalse(uag.resolve_run_clones(None, None, {"AUTO_REFRESH_CLONES": "false"}))
        # 3) --refresh-clones overrides AUTO_REFRESH_CLONES=false
        self.assertTrue(uag.resolve_run_clones(None, True, {"AUTO_REFRESH_CLONES": "false"}))
        # 4) --skip-clones / --no-refresh-clones overrides AUTO_REFRESH_CLONES=true and --only clones
        self.assertFalse(uag.resolve_run_clones(None, False, {"AUTO_REFRESH_CLONES": "true"}))
        self.assertFalse(uag.resolve_run_clones({"clones"}, False, {}))
        # 5) --only clones / --refresh-only ignores AUTO_REFRESH_CLONES=false (keeps watch_clones working)
        self.assertTrue(uag.resolve_run_clones({"clones"}, None, {"AUTO_REFRESH_CLONES": "false"}))
        # 6) --only hoyo excludes clones even if AUTO_REFRESH_CLONES=true
        self.assertFalse(uag.resolve_run_clones({"hoyo"}, None, {"AUTO_REFRESH_CLONES": "true"}))
        # 7) --only hoyo + --refresh-clones enables clones explicitly
        self.assertTrue(uag.resolve_run_clones({"hoyo"}, True, {}))
        # 8) Invalid env raises ValueError unless overridden by explicit CLI flag or --only
        with self.assertRaises(ValueError):
            uag.resolve_run_clones(None, None, {"AUTO_REFRESH_CLONES": "invalid"})

    def test_arg_parser_rejects_conflicting_clone_flags_and_main_honors_env(self) -> None:
        parser = uag.build_arg_parser()
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx_conflict_1:
                parser.parse_args(["--refresh-clones", "--skip-clones"])
            self.assertEqual(ctx_conflict_1.exception.code, 2)

            with self.assertRaises(SystemExit) as ctx_conflict_2:
                parser.parse_args(["--refresh-clones", "--no-refresh-clones"])
            self.assertEqual(ctx_conflict_2.exception.code, 2)

        lock_path = self.tmp_path / "updater.lock"
        log_dir = self.tmp_path / "logs"
        seen_cfgs: list[uag.OrchestratorConfig] = []

        def fake_orchestrate(cfg: uag.OrchestratorConfig, _logger: uag.RunLogger) -> int:
            seen_cfgs.append(cfg)
            return 0

        with (
            patch.dict(os.environ, {"AUTO_REFRESH_CLONES": "false"}, clear=False),
            patch.object(uag, "orchestrate", side_effect=fake_orchestrate),
        ):
            rc = uag.main(["--lock-file", str(lock_path), "--log-dir", str(log_dir)])
        self.assertEqual(rc, 0)
        self.assertEqual(len(seen_cfgs), 1)
        self.assertFalse(seen_cfgs[0].run_clones)

        with (
            patch.dict(os.environ, {"AUTO_REFRESH_CLONES": "bogus"}, clear=False),
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as ctx_bad_env,
        ):
            uag.main(["--lock-file", str(lock_path), "--log-dir", str(log_dir)])
        self.assertEqual(ctx_bad_env.exception.code, 2)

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

        healthy_pool = uag.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 48.0, 38.0)
        closed_master = uag.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.6, None)

        def fake_lv_info(_vg: str, lv: str):
            return healthy_pool if lv == "thinpool_game" else closed_master

        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(uag, "get_lv_info", side_effect=fake_lv_info),
            patch.object(uag, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "is_mountpoint", return_value=False),
            patch.object(uag, "find_mounted_children", return_value=[]),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(uag, "build_user_command", side_effect=lambda cmd, run_as_user, extra_env=None: (cmd, {})),
            patch.object(uag, "run_streaming", side_effect=fake_stream),
            patch.object(uag, "refresh_all_clones") as mock_refresh,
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
        self.assertTrue(
            any("Skipping LVM thin-clone refresh (disabled by config/CLI)" in line for line in self.logger.lines)
        )

        # When all phases are disabled, MasterIscsiQuiesce should be skipped entirely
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
            patch.object(uag, "get_lv_info", return_value=healthy_pool),
            patch.object(uag, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "MasterIscsiQuiesce") as mock_quiesce,
        ):
            rc_off = uag.orchestrate(all_off_cfg, logger_off)
        self.assertEqual(rc_off, 0)
        mock_quiesce.assert_not_called()
        self.assertTrue(
            any("All phases are disabled; skipping master quiesce and update work." in line for line in logger_off.lines)
        )

    def test_install_schedule_clone_refresh_flags_help_and_config_only(self) -> None:
        installer = Path(__file__).resolve().parent / "install_schedule.sh"
        base_env = {k: v for k, v in os.environ.items() if k not in {"AUTO_REFRESH_CLONES", "CONFIG_PATH"}}

        # --help exits 0 and documents the new switches
        res_help = subprocess.run(
            ["bash", str(installer), "--help"],
            env=base_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("--disable-clone-refresh", res_help.stdout)
        self.assertIn("AUTO_REFRESH_CLONES", res_help.stdout)

        # Various flag/env permutations in --print mode
        for args, extra_env, expected in [
            (["--print", "--disable-clone-refresh"], {}, "AUTO_REFRESH_CLONES=false"),
            (["--print", "--auto-refresh-clones=false"], {}, "AUTO_REFRESH_CLONES=false"),
            (["--print", "--auto-refresh-clones", "true"], {}, "AUTO_REFRESH_CLONES=true"),
            (["--print"], {"AUTO_REFRESH_CLONES": "false"}, "AUTO_REFRESH_CLONES=false"),
            (["--cron", "--print", "--disable-clone-refresh"], {}, "AUTO_REFRESH_CLONES=false"),
        ]:
            res = subprocess.run(
                ["bash", str(installer), *args],
                env={**base_env, **extra_env},
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn(expected, res.stdout)

        # Invalid boolean is rejected
        res_bad = subprocess.run(
            ["bash", str(installer), "--print", "--auto-refresh-clones=invalid"],
            env=base_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(res_bad.returncode, 0)
        self.assertIn("Invalid boolean", res_bad.stderr)

        # --config-only lifecycle against temporary CONFIG_PATH
        cfg_path = self.tmp_path / "default" / "nas-game-updater"
        cfg_env = {**base_env, "CONFIG_PATH": str(cfg_path)}

        # 1) Create default config (AUTO_REFRESH_CLONES=true)
        res_create = subprocess.run(
            ["bash", str(installer), "--config-only"],
            env=cfg_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertTrue(cfg_path.is_file())
        self.assertIn("AUTO_REFRESH_CLONES=true", cfg_path.read_text(encoding="utf-8"))
        self.assertIn("Created", res_create.stdout)

        # 2) Add custom var and duplicate/disabled AUTO_REFRESH_CLONES, then re-run --config-only without explicit flag
        #    -> existing file must remain untouched!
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

        # 3) Explicit --disable-clone-refresh updates in-place, preserves STEAM_USER, deduplicates extra entries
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
        auto_lines = [line for line in updated_lines if "AUTO_REFRESH_CLONES=" in line]
        self.assertEqual(auto_lines, ["AUTO_REFRESH_CLONES=false"])

        # 4) Existing config lacking AUTO_REFRESH_CLONES gets it appended when explicit flag is passed
        cfg_path.write_text("STEAM_USER=bob\n", encoding="utf-8")
        subprocess.run(
            ["bash", str(installer), "--config-only", "--enable-clone-refresh"],
            env=cfg_env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(
            cfg_path.read_text(encoding="utf-8"),
            "STEAM_USER=bob\nAUTO_REFRESH_CLONES=true\n",
        )

    def test_lio_restore_prunes_auto_added_mapped_luns_and_normalizes_dm_path(self) -> None:
        cfg = uag.OrchestratorConfig(clones=("lv_game_pc1",))
        cfgfs = self.tmp_path / "configfs_multi_acl"

        storage_objects: list[_FakeBlockSO] = []
        targets: list[_FakeTarget] = []

        # Shared TPG hosting LUN 0 (pc1, initially recorded as /dev/dm-14) and LUN 1 (pc2)
        so1 = _FakeBlockSO(
            name="game_pc1",
            dev="/dev/dm-14",
            wwn="11111111-2222-3333-4444-555555555555",
            registry=storage_objects,
        )
        so2 = _FakeBlockSO(
            name="game_pc2",
            dev="/dev/vg_raid0/lv_game_pc2",
            wwn="22222222-3333-4444-5555-666666666666",
            registry=storage_objects,
        )
        shared_target = _FakeTarget("iqn.2026-01.lan.nas-host:shared-games")
        shared_tpg = _FakeTPG(shared_target, tag=1)
        lun0 = _FakeLUN(shared_tpg, so1, lun=0)
        lun1 = _FakeLUN(shared_tpg, so2, lun=1)

        acl_pc1 = _FakeNodeACL("iqn.1991-05.com.microsoft:pc1")
        acl_pc2 = _FakeNodeACL("iqn.1991-05.com.microsoft:pc2")
        _FakeMappedLUN(acl_pc1, mapped_lun=0, tpg_lun=lun0, write_protect=False)
        _FakeMappedLUN(acl_pc2, mapped_lun=0, tpg_lun=lun1, write_protect=False)
        shared_tpg.node_acls.extend([acl_pc1, acl_pc2])
        targets.append(shared_target)

        fake_rtslib = _make_fake_rtslib(storage_objects, targets)

        # Simulate LIO default auto_add_mapped_luns=1 when LUN(tpg, ...) is called
        class AutoMapLUN(_FakeLUN):
            def __init__(self, tpg, storage_object, lun: int) -> None:
                super().__init__(tpg, storage_object, lun)
                for acl in tpg.node_acls:
                    # LIO auto-maps new TPG LUN into every NodeACL if mapped_lun slot is free
                    used = {ml.mapped_lun for ml in acl.mapped_luns}
                    slot = lun if lun not in used else max(used, default=-1) + 1
                    _FakeMappedLUN(acl, mapped_lun=slot, tpg_lun=self, write_protect=False)

        orig_delete = lun0.delete

        def delete_lun_and_mapped() -> None:
            orig_delete()
            for acl in shared_tpg.node_acls:
                for ml in list(acl.mapped_luns):
                    if ml.tpg_lun is lun0:
                        ml.delete()

        lun0.delete = delete_lun_and_mapped  # type: ignore[method-assign]
        fake_rtslib.LUN = AutoMapLUN

        closed_clone = uag.LvInfo(
            "vg_raid0", "lv_game_pc1", "Vwi-a-tz--", "lv_game_master", "thinpool_game", 44.4, None
        )
        with (
            patch.object(
                uag,
                "clone_dev_identities",
                return_value={"/dev/vg_raid0/lv_game_pc1", "/dev/dm-14"},
            ),
            patch.object(uag, "run_capture", return_value=_cp(0)),
            patch.object(uag, "get_lv_info", return_value=closed_clone),
        ):
            res = uag._refresh_clone_via_lio(cfg, "lv_game_pc1", self.logger, fake_rtslib, cfgfs)

        assert res is not None
        self.assertEqual(res.status, "OK")

        # Ephemeral /dev/dm-14 must be normalized to stable /dev/vg_raid0/lv_game_pc1
        recreated_so1 = next(so for so in storage_objects if so.name == "game_pc1")
        self.assertEqual(recreated_so1.udev_path, "/dev/vg_raid0/lv_game_pc1")

        # PC1 keeps mapped_lun=0 -> tpg_lun=0, and PC2 must NOT receive an auto-mapped tpg_lun=0!
        self.assertEqual(
            [(ml.mapped_lun, uag._extract_mapped_tpg_lun_index(ml)) for ml in acl_pc1.mapped_luns],
            [(0, 0)],
        )
        self.assertEqual(
            [(ml.mapped_lun, uag._extract_mapped_tpg_lun_index(ml)) for ml in acl_pc2.mapped_luns],
            [(0, 1)],
        )

    def test_exclusive_lock_locks_readonly_existing_inode_without_splitting(self) -> None:
        ro_dir = self.tmp_path / "ro_lock_dir"
        ro_dir.mkdir()
        lock_file = ro_dir / "nas-game-updater.lock"
        lock_file.write_text("1234\n", encoding="utf-8")
        lock_file.chmod(0o444)
        ro_dir.chmod(0o555)

        lock1 = uag.ExclusiveLock(lock_file)
        lock2 = uag.ExclusiveLock(lock_file)
        try:
            self.assertTrue(lock1.acquire())
            self.assertEqual(lock1.active_path, lock_file)

            # Second contender must detect contention on the SAME lock_file rather than
            # falling back to /tmp/nas-game-updater.lock
            self.assertFalse(lock2.acquire())
            self.assertEqual(lock2.active_path, lock_file)
        finally:
            lock2.release()
            lock1.release()
            ro_dir.chmod(0o755)
            lock_file.chmod(0o644)

    def test_prepare_fco_status_file_sets_root_group_0640_and_replaces_stale(self) -> None:
        status_path = self.tmp_path / "fco_vm_status.log"
        status_path.write_text("stale content", encoding="utf-8")
        fchown_calls: list[tuple[int, int]] = []
        fchmod_calls: list[int] = []

        with (
            patch.object(uag.os, "geteuid", return_value=0),
            patch.object(uag, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
            patch.object(uag.os, "fchown", side_effect=lambda _fd, uid, gid: fchown_calls.append((uid, gid))),
            patch.object(uag.os, "fchmod", side_effect=lambda _fd, mode: fchmod_calls.append(mode)),
        ):
            uag._prepare_fco_status_file(status_path, "nasuser", self.logger)

        self.assertTrue(status_path.is_file())
        self.assertEqual(status_path.read_text(encoding="utf-8"), "")
        self.assertEqual(fchown_calls, [(0, 1000)])
        self.assertEqual(fchmod_calls, [0o640])

    def test_inspect_and_format_open_lv_holders(self) -> None:
        sys_block = self.tmp_path / "sys_block"
        cfgfs = self.tmp_path / "configfs"
        proc_root = self.tmp_path / "proc"

        # Fake sysfs DM holders (kpartx partition maps) on dm-5
        (sys_block / "dm-5" / "holders" / "dm-10").mkdir(parents=True)
        (sys_block / "dm-5" / "holders" / "dm-11").mkdir(parents=True)
        (sys_block / "dm-10" / "dm").mkdir(parents=True)
        (sys_block / "dm-11" / "dm").mkdir(parents=True)
        (sys_block / "dm-10" / "dm" / "name").write_text("vg_raid0-lv_game_masterp1\n", encoding="utf-8")
        (sys_block / "dm-11" / "dm" / "name").write_text("vg_raid0-lv_game_masterp2\n", encoding="utf-8")

        # Fake loop holder pointing to /dev/vg_raid0/lv_game_master
        (sys_block / "loop3" / "loop").mkdir(parents=True)
        (sys_block / "loop3" / "loop" / "backing_file").write_text(
            "/dev/vg_raid0/lv_game_master\n", encoding="utf-8"
        )

        # Fake LIO configfs backstore referencing /dev/vg_raid0/lv_game_master
        (cfgfs / "core" / "iblock_0" / "game_master").mkdir(parents=True)
        (cfgfs / "core" / "iblock_0" / "game_master" / "udev_path").write_text(
            "/dev/vg_raid0/lv_game_master\n", encoding="utf-8"
        )

        # Fake /proc/<pid>/fd symlink pointing to /dev/dm-5
        fd_dir = proc_root / "4321" / "fd"
        fd_dir.mkdir(parents=True)
        (proc_root / "4321" / "comm").write_text("qemu-system-x86\n", encoding="utf-8")
        (fd_dir / "7").symlink_to("/dev/dm-5")

        def fake_realpath(path: str) -> str:
            if path in ("/dev/vg_raid0/lv_game_master", "/dev/mapper/vg_raid0-lv_game_master"):
                return "/dev/dm-5"
            return path

        with (
            patch.object(uag.os.path, "realpath", side_effect=fake_realpath),
            patch.object(uag, "find_mounted_children", return_value=[]),
            patch.object(uag, "find_tgt_holders", return_value=[]),
        ):
            holders = uag.inspect_lv_holders(
                "vg_raid0",
                "lv_game_master",
                sys_block_root=sys_block,
                configfs_root=cfgfs,
                proc_root=proc_root,
            )

        self.assertEqual(
            holders.dm_holders,
            [("vg_raid0-lv_game_masterp1", "dm-10"), ("vg_raid0-lv_game_masterp2", "dm-11")],
        )
        self.assertEqual(holders.loop_devs, [("/dev/loop3", "/dev/vg_raid0/lv_game_master")])
        self.assertEqual(holders.lio_backstores, [("iblock_0/game_master", "/dev/vg_raid0/lv_game_master")])
        self.assertEqual(holders.processes, [(4321, "qemu-system-x86", "/dev/dm-5")])

        msg = uag.format_open_lv_error("vg_raid0", "lv_game_master", "Vwi-aotz--", holders=holders)
        self.assertIn("vg_raid0-lv_game_masterp1", msg)
        self.assertIn("sudo kpartx -dvs /dev/vg_raid0/lv_game_master", msg)
        self.assertIn("sudo losetup -d /dev/loop3", msg)
        self.assertIn("iblock_0/game_master", msg)
        self.assertIn("qemu-system-x86 (pid 4321)", msg)

        empty_msg = uag.format_open_lv_error(
            "vg_raid0", "lv_game_master", "Vwi-aotz--", holders=uag.OpenLvHolders()
        )
        self.assertIn("sudo dmsetup ls --tree", empty_msg)
        self.assertIn("sudo targetcli ls /backstores", empty_msg)

    def test_master_mount_retries_transient_kpartx_teardown_busy(self) -> None:
        cfg = uag.OrchestratorConfig(mount_dir=self.tmp_path / "game_master_retry")
        kpartx_del_attempts = {"n": 0}
        mounted_state = {"is_mounted": False}

        def fake_run_capture(cmd: list[str], env=None, timeout=None):
            if cmd[0] == "mountpoint":
                return _cp(0 if mounted_state["is_mounted"] else 1)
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

        master_info = uag.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.62, None)
        with (
            patch.object(uag, "run_capture", side_effect=fake_run_capture),
            patch.object(uag, "get_lv_info", return_value=master_info),
            patch.object(uag, "find_mounted_children", return_value=[]),
            patch.object(
                uag,
                "probe_blkid_type",
                side_effect=lambda d: "ntfs" if d.endswith("p1") else "",
            ),
            patch.object(uag, "get_blockdev_size", return_value=10**12),
            patch.object(uag, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
            patch.object(uag, "detect_ntfs_driver", return_value=("ntfs3", "iocharset=utf8")),
            patch.object(uag.shutil, "which", side_effect=lambda name: f"/sbin/{name}"),
            patch.object(uag.time, "sleep"),
        ):
            with uag.MasterVolumeMount(cfg, self.logger):
                self.assertTrue(mounted_state["is_mounted"])

        self.assertEqual(kpartx_del_attempts["n"], 2)

    def test_master_mount_reports_other_mountpoint_and_open_lv_holders(self) -> None:
        cfg = uag.OrchestratorConfig(mount_dir=self.tmp_path / "game_master_open")
        open_master = uag.LvInfo("vg_raid0", "lv_game_master", "Vwi-aotz--", "", "thinpool_game", 50.62, None)

        # Case 1: Partition mounted at a different mountpoint
        with (
            patch.object(uag, "is_mountpoint", return_value=False),
            patch.object(uag, "get_lv_info", return_value=open_master),
            patch.object(
                uag,
                "find_mounted_children",
                return_value=[("/dev/mapper/vg_raid0-lv_game_masterp2", "/mnt/manual_ntfs")],
            ),
        ):
            with self.assertRaises(uag.SafetyAbortError) as ctx:
                with uag.MasterVolumeMount(cfg, self.logger):
                    pass
        self.assertIn("/mnt/manual_ntfs", str(ctx.exception))

        # Case 2: Not mounted, held open by LIO backstore
        fake_holders = uag.OpenLvHolders(
            lio_backstores=[("iblock_0/game_master", "/dev/vg_raid0/lv_game_master")]
        )
        with (
            patch.object(uag, "is_mountpoint", return_value=False),
            patch.object(uag, "get_lv_info", return_value=open_master),
            patch.object(uag, "find_mounted_children", return_value=[]),
            patch.object(uag, "inspect_lv_holders", return_value=fake_holders),
        ):
            with self.assertRaises(uag.SafetyAbortError) as ctx2:
                with uag.MasterVolumeMount(cfg, self.logger):
                    pass
        self.assertIn("lio-backstore: iblock_0/game_master", str(ctx2.exception))
        self.assertIn("targetcli", str(ctx2.exception))

    def test_master_iscsi_quiesce_detaches_idle_and_restores_wwn_and_pc_admin_acl(self) -> None:
        cfg = uag.OrchestratorConfig(mount_dir=self.tmp_path / "mnt_master_iscsi")
        cfgfs = self.tmp_path / "configfs_master"

        storage_objects: list[_FakeBlockSO] = []
        targets: list[_FakeTarget] = []

        so_master = _FakeBlockSO(
            name="game-master",
            dev="/dev/vg_raid0/lv_game_master",
            wwn="99999999-aaaa-bbbb-cccc-dddddddddddd",
            attributes={"emulate_tpu": "1"},
            registry=storage_objects,
        )
        t_master = _FakeTarget("iqn.2026-01.lan.nas-host:game-master")
        tpg_master = _FakeTPG(t_master, tag=1)
        lun_master = _FakeLUN(tpg_master, so_master, lun=0)
        acl_admin = _FakeNodeACL("iqn.1991-05.com.microsoft:admin-pc")
        _FakeMappedLUN(acl_admin, mapped_lun=0, tpg_lun=lun_master, write_protect=False)
        tpg_master.node_acls.append(acl_admin)
        targets.append(t_master)

        # Simulate rtslib-fb LUN.delete() also deleting child MappedLUNs
        orig_del = lun_master.delete

        def del_lun_and_mapped() -> None:
            orig_del()
            for acl in tpg_master.node_acls:
                for ml in list(acl.mapped_luns):
                    if ml.tpg_lun is lun_master:
                        ml.delete()

        lun_master.delete = del_lun_and_mapped  # type: ignore[method-assign]

        acl_dir = cfgfs / "iscsi" / t_master.wwn / "tpgt_1" / "acls" / acl_admin.node_wwn
        acl_dir.mkdir(parents=True)
        (acl_dir / "info").write_text("No active iSCSI Session for Initiator Endpoint\n", encoding="utf-8")

        fake_rtslib = _make_fake_rtslib(storage_objects, targets)
        closed_master = uag.LvInfo(
            "vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.6, None
        )

        # 1) Normal detach -> work -> restore without clone refresh (no save_to_file rewrite needed)
        with (
            patch.object(uag, "get_lv_info", return_value=closed_master),
            patch.object(uag, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "is_mountpoint", return_value=False),
            patch.object(uag, "find_mounted_children", return_value=[]),
            patch.object(uag, "udev_settle"),
        ):
            with uag.MasterIscsiQuiesce(cfg, self.logger, rtslib_mod=fake_rtslib, configfs_root=cfgfs) as q:
                self.assertTrue(q.has_detached)
                self.assertEqual(storage_objects, [])
                self.assertEqual(tpg_master.luns, [])
                self.assertEqual(acl_admin.mapped_luns, [])
                self.assertEqual(fake_rtslib.saved_count, 0)

        self.assertEqual(len(storage_objects), 1)
        restored = storage_objects[0]
        self.assertEqual(restored.name, "game-master")
        self.assertEqual(restored.wwn, "99999999-aaaa-bbbb-cccc-dddddddddddd")
        self.assertEqual(restored.udev_path, "/dev/vg_raid0/lv_game_master")
        self.assertEqual(restored.attributes.get("emulate_tpu"), "1")
        self.assertEqual(len(tpg_master.luns), 1)
        self.assertEqual(len(acl_admin.mapped_luns), 1)
        self.assertEqual(acl_admin.mapped_luns[0].mapped_lun, 0)
        self.assertFalse(acl_admin.mapped_luns[0].write_protect)
        self.assertEqual(fake_rtslib.saved_count, 0)

        # 2) If mark_lio_save_needed() was set (clones refreshed), save_to_file runs AFTER game-master is back
        saved_so_names: list[list[str]] = []
        orig_save = fake_rtslib.RTSRoot.save_to_file

        def spy_save(self_root) -> None:
            saved_so_names.append([s.name for s in storage_objects])
            orig_save(self_root)

        fake_rtslib.RTSRoot.save_to_file = spy_save  # type: ignore[method-assign]
        with (
            patch.object(uag, "get_lv_info", return_value=closed_master),
            patch.object(uag, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "is_mountpoint", return_value=False),
            patch.object(uag, "find_mounted_children", return_value=[]),
            patch.object(uag, "udev_settle"),
        ):
            with uag.MasterIscsiQuiesce(cfg, self.logger, rtslib_mod=fake_rtslib, configfs_root=cfgfs) as q:
                q.mark_lio_save_needed()

        self.assertEqual(saved_so_names, [["game-master"]])

    def test_master_iscsi_quiesce_aborts_when_pc_admin_connected(self) -> None:
        cfg = uag.OrchestratorConfig()
        cfgfs = self.tmp_path / "configfs_busy_admin"
        storage_objects: list[_FakeBlockSO] = []
        targets: list[_FakeTarget] = []

        so_master = _FakeBlockSO(
            name="game-master",
            dev="/dev/vg_raid0/lv_game_master",
            wwn="99999999-aaaa-bbbb-cccc-dddddddddddd",
            registry=storage_objects,
        )
        t_master = _FakeTarget("iqn.2026-01.lan.nas-host:game-master")
        tpg_master = _FakeTPG(t_master, tag=1)
        _FakeLUN(tpg_master, so_master, lun=0)
        acl_admin = _FakeNodeACL("iqn.1991-05.com.microsoft:admin-pc")
        tpg_master.node_acls.append(acl_admin)
        targets.append(t_master)

        acl_dir = cfgfs / "iscsi" / t_master.wwn / "tpgt_1" / "acls" / acl_admin.node_wwn
        acl_dir.mkdir(parents=True)
        (acl_dir / "info").write_text(
            "InitiatorName: iqn.1991-05.com.microsoft:admin-pc\n"
            "Session State: TARG_SESS_STATE_LOGGED_IN\n",
            encoding="utf-8",
        )

        fake_rtslib = _make_fake_rtslib(storage_objects, targets)
        with self.assertRaises(uag.SafetyAbortError) as ctx:
            with uag.MasterIscsiQuiesce(cfg, self.logger, rtslib_mod=fake_rtslib, configfs_root=cfgfs):
                pass

        self.assertIn("admin-pc", str(ctx.exception))
        # Must NOT have detached the active backstore!
        self.assertEqual(len(storage_objects), 1)
        self.assertEqual(len(tpg_master.luns), 1)

    def test_master_iscsi_quiesce_skips_reattach_if_tiny10_still_running(self) -> None:
        cfg = uag.OrchestratorConfig()
        cfgfs = self.tmp_path / "configfs_vm_stuck"
        storage_objects: list[_FakeBlockSO] = []
        targets: list[_FakeTarget] = []

        so_master = _FakeBlockSO(
            name="game-master",
            dev="/dev/vg_raid0/lv_game_master",
            registry=storage_objects,
        )
        t_master = _FakeTarget("iqn.2026-01.lan.nas-host:game-master")
        tpg_master = _FakeTPG(t_master, tag=1)
        _FakeLUN(tpg_master, so_master, lun=0)
        targets.append(t_master)
        (cfgfs / "iscsi" / t_master.wwn / "tpgt_1").mkdir(parents=True)

        fake_rtslib = _make_fake_rtslib(storage_objects, targets)
        closed_master = uag.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game", 50.6, None)

        with (
            patch.object(uag, "get_lv_info", return_value=closed_master),
            patch.object(uag, "get_incus_vm_state", return_value="RUNNING"),
            patch.object(uag, "is_mountpoint", return_value=False),
            patch.object(uag, "find_mounted_children", return_value=[]),
            patch.object(uag, "udev_settle"),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                with uag.MasterIscsiQuiesce(cfg, self.logger, rtslib_mod=fake_rtslib, configfs_root=cfgfs):
                    pass

        self.assertIn("not quiescent", str(ctx.exception))
        self.assertEqual(storage_objects, [])
        self.assertEqual(fake_rtslib.saved_count, 0)

    def test_master_iscsi_quiesce_dry_run_and_verify_quiescent_allows_idle_lio(self) -> None:
        cfg = uag.OrchestratorConfig(dry_run=True)
        cfgfs = self.tmp_path / "configfs_dry"
        storage_objects: list[_FakeBlockSO] = []
        targets: list[_FakeTarget] = []

        so_master = _FakeBlockSO(
            name="game-master",
            dev="/dev/vg_raid0/lv_game_master",
            registry=storage_objects,
        )
        t_master = _FakeTarget("iqn.2026-01.lan.nas-host:game-master")
        tpg_master = _FakeTPG(t_master, tag=1)
        _FakeLUN(tpg_master, so_master, lun=0)
        targets.append(t_master)
        (cfgfs / "iscsi" / t_master.wwn / "tpgt_1").mkdir(parents=True)

        fake_rtslib = _make_fake_rtslib(storage_objects, targets)
        open_master = uag.LvInfo("vg_raid0", "lv_game_master", "Vwi-aotz--", "", "thinpool_game", 50.6, None)
        only_lio = uag.OpenLvHolders(
            lio_backstores=[("iblock_0/game-master", "/dev/vg_raid0/lv_game_master")]
        )

        with (
            patch.object(uag, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "is_mountpoint", return_value=False),
            patch.object(uag, "find_mounted_children", return_value=[]),
            patch.object(uag, "get_lv_info", return_value=open_master),
            patch.object(uag, "inspect_lv_holders", return_value=only_lio),
        ):
            with uag.MasterIscsiQuiesce(cfg, self.logger, rtslib_mod=fake_rtslib, configfs_root=cfgfs) as q:
                self.assertFalse(q.has_detached)
                self.assertTrue(q.dry_run_would_detach)
                self.assertEqual(len(storage_objects), 1)
                uag.verify_master_quiescent(cfg, allow_dry_run_lio_open=q.dry_run_would_detach)

    def test_clone_refresh_defers_lio_save_when_requested(self) -> None:
        cfg = uag.OrchestratorConfig(clones=("lv_game_pc1",))
        cfgfs = self.tmp_path / "configfs_defer"
        storage_objects: list[_FakeBlockSO] = []
        targets: list[_FakeTarget] = []

        so1 = _FakeBlockSO(
            name="game-pc1",
            dev="/dev/vg_raid0/lv_game_pc1",
            wwn="11111111-2222-3333-4444-555555555555",
            registry=storage_objects,
        )
        t1 = _FakeTarget("iqn.2026-11.lan.nas:game-pc1")
        tpg1 = _FakeTPG(t1, tag=1)
        _FakeLUN(tpg1, so1, lun=0)
        targets.append(t1)
        (cfgfs / "iscsi" / t1.wwn / "tpgt_1").mkdir(parents=True)

        fake_rtslib = _make_fake_rtslib(storage_objects, targets)
        closed_clone = uag.LvInfo(
            "vg_raid0", "lv_game_pc1", "Vwi-a-tz--", "lv_game_master", "thinpool_game", 44.4, None
        )
        with (
            patch.object(uag, "run_capture", return_value=_cp(0)),
            patch.object(uag, "get_lv_info", return_value=closed_clone),
        ):
            res = uag._refresh_clone_via_lio(
                cfg,
                "lv_game_pc1",
                self.logger,
                fake_rtslib,
                cfgfs,
                defer_lio_save=True,
            )

        assert res is not None
        self.assertEqual(res.status, "OK")
        self.assertEqual(fake_rtslib.saved_count, 0)


if __name__ == "__main__":
    unittest.main()
