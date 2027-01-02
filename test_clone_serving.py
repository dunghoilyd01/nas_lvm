#!/usr/bin/env python3
"""Unit tests for clone_serving.py."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import types
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clone_serving as cs
import nas_common as nc


def _cp(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


class _SilentLogger(nc.RunLogger):
    def __init__(self, tmp_dir: Path) -> None:
        super().__init__(tmp_dir)
        self.lines: list[str] = []

    def log(self, message: str) -> None:
        self.lines.append(str(message))


class FakeMappedLUN:
    def __init__(self, node_acl, mapped_lun: int, tpg_lun, write_protect: bool = False) -> None:
        self.node_acl = node_acl
        self.mapped_lun = int(mapped_lun)
        self.tpg_lun = tpg_lun
        self.write_protect = bool(write_protect)
        node_acl.mapped_luns.append(self)

    def delete(self) -> None:
        if self in self.node_acl.mapped_luns:
            self.node_acl.mapped_luns.remove(self)


class FakeNodeACL:
    def __init__(self, node_wwn: str, session=None) -> None:
        self.node_wwn = node_wwn
        self.session = session
        self.mapped_luns: list[FakeMappedLUN] = []


class FakeLUN:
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


class FakeTPG:
    def __init__(self, target, tag: int = 1) -> None:
        self.parent_target = target
        self.tag = tag
        self.luns: list[FakeLUN] = []
        self.node_acls: list[FakeNodeACL] = []
        target.tpgs.append(self)


class FakeFabric:
    def __init__(self, name: str = "iscsi") -> None:
        self.name = name


class FakeTarget:
    def __init__(self, wwn: str, fabric: str = "iscsi") -> None:
        self.wwn = wwn
        self.fabric_module = FakeFabric(fabric)
        self.tpgs: list[FakeTPG] = []


class FakeBlockSO:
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


def make_fake_rtslib(storage_objects: list[FakeBlockSO], targets: list[FakeTarget]):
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
        return FakeBlockSO(
            name=name,
            dev=dev,
            wwn=wwn,
            readonly=readonly,
            registry=storage_objects,
        )

    mod.RTSRoot = FakeRTSRoot
    mod.BlockStorageObject = create_block_so
    mod.LUN = FakeLUN
    mod.MappedLUN = FakeMappedLUN
    return mod


class TestCloneServing(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.logger = _SilentLogger(self.tmp_path / "logs")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_restore_fileio_backstore_preserves_readonly(self) -> None:
        created: dict[str, object] = {}

        class FakeFileIO:
            def __init__(self, name: str, dev: str, wwn=None, write_back: bool = False) -> None:
                self.name = name
                self.udev_path = dev
                self.wwn = wwn
                self.write_back = write_back
                self.readonly = False
                self.attributes: dict[str, str] = {}
                created["so"] = self

            def set_attribute(self, key: str, value: str) -> None:
                self.attributes[key] = value

        class FakeRoot:
            targets: list[object] = []

        mod = types.SimpleNamespace(
            FileIOStorageObject=FakeFileIO,
            RTSRoot=lambda: FakeRoot(),
        )
        spec = cs.LioStorageBackup(
            plugin="fileio",
            name="game_ro",
            dev="/dev/disk/ro",
            wwn=None,
            readonly=True,
            write_back=False,
            luns=[],
        )
        cs.restore_lio_storage_object(mod, spec, self.logger)
        so = created["so"]
        self.assertTrue(getattr(so, "readonly", False))

    def test_lio_session_detection_all_mechanisms(self) -> None:
        cfgfs = self.tmp_path / "configfs"
        iqn = "iqn.2026-01.lan.nas-host:game-pc1"
        tpg = cfgfs / "iscsi" / iqn / "tpgt_1"
        tpg.mkdir(parents=True)

        self.assertEqual(cs.check_lio_tpg_active_sessions(iqn, 1, configfs_root=cfgfs), [])

        # Dynamic (demo-mode) session active
        (tpg / "dynamic_sessions").write_text("iqn.1991-05.com.microsoft:gaming-pc1\n", encoding="utf-8")
        dyn = cs.check_lio_tpg_active_sessions(iqn, 1, configfs_root=cfgfs)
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
        acl_sess = cs.check_lio_tpg_active_sessions(iqn, 1, configfs_root=cfgfs)
        self.assertTrue(any(s.startswith("acl:") for s in acl_sess))

        # Static ACL idle
        (acl_dir / "info").write_text("No active iSCSI Session for Initiator Endpoint\n", encoding="utf-8")
        self.assertEqual(cs.check_lio_tpg_active_sessions(iqn, 1, configfs_root=cfgfs), [])

        # Fabric statistics fallback
        stats_dir = cfgfs / "iscsi" / iqn / "fabric_statistics" / "iscsi_instance"
        stats_dir.mkdir(parents=True)
        (stats_dir / "sessions").write_text("1\n", encoding="utf-8")
        self.assertEqual(
            cs.check_lio_tpg_active_sessions(iqn, 1, configfs_root=cfgfs),
            ["fabric_sessions:1"],
        )

        # rtslib NodeACL.session fallback
        (stats_dir / "sessions").write_text("0\n", encoding="utf-8")
        acl_obj = FakeNodeACL("iqn.pc1", session=object())
        self.assertEqual(
            cs.check_lio_tpg_active_sessions(iqn, 1, configfs_root=cfgfs, node_acls=[acl_obj]),
            ["rtslib:iqn.pc1"],
        )

    def test_get_clone_serving_statuses_defaults_idle_and_detects_active(self) -> None:
        cfgfs = self.tmp_path / "cfgfs_status"
        storage_objects: list[FakeBlockSO] = []
        targets: list[FakeTarget] = []

        so1 = FakeBlockSO("game_pc1", "/dev/vg_raid0/lv_game_pc1", registry=storage_objects)
        so2 = FakeBlockSO("game_pc2", "/dev/vg_raid0/lv_game_pc2", registry=storage_objects)
        t1 = FakeTarget("iqn.2026-01.lan.nas-host:game-pc1")
        t2 = FakeTarget("iqn.2026-01.lan.nas-host:game-pc2")
        tpg1 = FakeTPG(t1, tag=1)
        tpg2 = FakeTPG(t2, tag=1)
        FakeLUN(tpg1, so1, lun=0)
        FakeLUN(tpg2, so2, lun=0)
        targets.extend([t1, t2])

        (cfgfs / "iscsi" / t1.wwn / "tpgt_1").mkdir(parents=True)
        (cfgfs / "iscsi" / t2.wwn / "tpgt_1").mkdir(parents=True)
        (cfgfs / "iscsi" / t2.wwn / "tpgt_1" / "dynamic_sessions").write_text(
            "iqn.1991-05.com.microsoft:pc2\n", encoding="utf-8"
        )

        fake_rtslib = make_fake_rtslib(storage_objects, targets)
        idle_lv = nc.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-a-tz--", "lv_game_master", "thinpool_game")

        with (
            patch.object(nc, "get_lv_info", return_value=idle_lv),
            patch.object(cs.shutil, "which", return_value=None),
        ):
            statuses = cs.get_clone_serving_statuses(
                "vg_raid0",
                ("lv_game_pc1", "lv_game_pc2", "lv_game_pc3"),
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
            )

        self.assertEqual(statuses["lv_game_pc1"].state, cs.CLONE_STATE_IDLE)
        self.assertTrue(statuses["lv_game_pc1"].is_idle)
        self.assertEqual(statuses["lv_game_pc1"].backend, "lio")
        self.assertEqual(statuses["lv_game_pc2"].state, cs.CLONE_STATE_ACTIVE)
        self.assertTrue(statuses["lv_game_pc2"].is_connected)
        self.assertEqual(statuses["lv_game_pc3"].state, cs.CLONE_STATE_IDLE)
        self.assertEqual(statuses["lv_game_pc3"].backend, "standalone")

        # query_all_clone_sessions helper matches LIO primary
        sessions = cs.query_all_clone_sessions(
            "vg_raid0",
            ("lv_game_pc1", "lv_game_pc2"),
            rtslib_mod=fake_rtslib,
            configfs_root=cfgfs,
        )
        self.assertEqual(sessions["lv_game_pc1"], [])
        self.assertEqual(len(sessions["lv_game_pc2"]), 1)

    def test_clone_serving_quiesce_lio_prunes_mapped_luns_and_normalizes_dm(self) -> None:
        cfgfs = self.tmp_path / "configfs_multi_acl"
        storage_objects: list[FakeBlockSO] = []
        targets: list[FakeTarget] = []

        so1 = FakeBlockSO(
            name="game_pc1",
            dev="/dev/dm-14",
            wwn="11111111-2222-3333-4444-555555555555",
            attributes={"emulate_tpu": "1"},
            registry=storage_objects,
        )
        so2 = FakeBlockSO(
            name="game_pc2",
            dev="/dev/vg_raid0/lv_game_pc2",
            wwn="22222222-3333-4444-5555-666666666666",
            registry=storage_objects,
        )
        shared_target = FakeTarget("iqn.2026-01.lan.nas-host:shared-games")
        shared_tpg = FakeTPG(shared_target, tag=1)
        lun0 = FakeLUN(shared_tpg, so1, lun=0)
        lun1 = FakeLUN(shared_tpg, so2, lun=1)

        acl_pc1 = FakeNodeACL("iqn.1991-05.com.microsoft:pc1")
        acl_pc2 = FakeNodeACL("iqn.1991-05.com.microsoft:pc2")
        FakeMappedLUN(acl_pc1, mapped_lun=0, tpg_lun=lun0, write_protect=False)
        FakeMappedLUN(acl_pc2, mapped_lun=0, tpg_lun=lun1, write_protect=False)
        shared_tpg.node_acls.extend([acl_pc1, acl_pc2])
        targets.append(shared_target)
        (cfgfs / "iscsi" / shared_target.wwn / "tpgt_1").mkdir(parents=True)

        fake_rtslib = make_fake_rtslib(storage_objects, targets)

        class AutoMapLUN(FakeLUN):
            def __init__(self, tpg, storage_object, lun: int) -> None:
                super().__init__(tpg, storage_object, lun)
                for acl in tpg.node_acls:
                    used = {ml.mapped_lun for ml in acl.mapped_luns}
                    slot = lun if lun not in used else max(used, default=-1) + 1
                    FakeMappedLUN(acl, mapped_lun=slot, tpg_lun=self, write_protect=False)

        orig_delete = lun0.delete

        def delete_lun_and_mapped() -> None:
            orig_delete()
            for acl in shared_tpg.node_acls:
                for ml in list(acl.mapped_luns):
                    if ml.tpg_lun is lun0:
                        ml.delete()

        lun0.delete = delete_lun_and_mapped  # type: ignore[method-assign]
        fake_rtslib.LUN = AutoMapLUN

        closed_clone = nc.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-a-tz--", "lv_game_master", "thinpool_game")
        with (
            patch.object(
                nc,
                "clone_dev_identities",
                return_value={"/dev/vg_raid0/lv_game_pc1", "/dev/dm-14"},
            ),
            patch.object(nc, "get_lv_info", return_value=closed_clone),
            patch.object(nc, "udev_settle"),
        ):
            with cs.CloneServingQuiesce(
                "vg_raid0",
                "lv_game_pc1",
                self.logger,
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
                defer_lio_save=True,
            ) as lease:
                self.assertTrue(lease.can_proceed)
                self.assertEqual(lease.backend, "lio")
                self.assertEqual([so.name for so in storage_objects], ["game_pc2"])

        recreated_so1 = next(so for so in storage_objects if so.name == "game_pc1")
        self.assertEqual(recreated_so1.udev_path, "/dev/vg_raid0/lv_game_pc1")
        self.assertEqual(recreated_so1.wwn, "11111111-2222-3333-4444-555555555555")
        self.assertEqual(recreated_so1.attributes.get("emulate_tpu"), "1")
        self.assertEqual(fake_rtslib.saved_count, 0)
        self.assertEqual(
            [(ml.mapped_lun, cs._extract_mapped_tpg_lun_index(ml)) for ml in acl_pc1.mapped_luns],
            [(0, 0)],
        )
        self.assertEqual(
            [(ml.mapped_lun, cs._extract_mapped_tpg_lun_index(ml)) for ml in acl_pc2.mapped_luns],
            [(0, 1)],
        )

    def test_clone_client_disconnect_disables_and_reenables_lio_tpg(self) -> None:
        cfgfs = self.tmp_path / "configfs_disconnect"
        storage_objects: list[FakeBlockSO] = []
        targets: list[FakeTarget] = []

        so = FakeBlockSO(
            name="game_pc1",
            dev="/dev/vg_raid0/lv_game_pc1",
            registry=storage_objects,
        )
        target = FakeTarget("iqn.2026-01.lan.nas-host:game-pc1")
        FakeLUN(FakeTPG(target, tag=1), so, lun=0)
        targets.append(target)

        tpg_dir = cfgfs / "iscsi" / target.wwn / "tpgt_1"
        tpg_dir.mkdir(parents=True)
        enable = tpg_dir / "enable"
        enable.write_text("1\n", encoding="ascii")
        (tpg_dir / "dynamic_sessions").write_text(
            "iqn.1991-05.com.microsoft:pc1\n", encoding="ascii"
        )
        fake_rtslib = make_fake_rtslib(storage_objects, targets)

        with (
            patch.object(cs.shutil, "which", return_value=None),
            patch.object(nc, "udev_settle"),
            patch.object(cs.time, "sleep"),
        ):
            with cs.CloneClientDisconnect(
                "vg_raid0",
                "lv_game_pc1",
                self.logger,
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
            ) as disconnect:
                self.assertEqual(len(disconnect._lio_enable_paths), 1)
                self.assertEqual(enable.read_text(encoding="ascii").strip(), "0")

        self.assertEqual(enable.read_text(encoding="ascii").strip(), "1")

    def test_clone_serving_quiesce_tgt_detach_restore_and_skip_active(self) -> None:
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
        cmds: list[list[str]] = []

        def fake_run_capture(cmd: list[str], env=None, timeout=None):
            cmds.append(list(cmd))
            if cmd[0] == "tgtadm" and "show" in cmd:
                return _cp(0, tgt_output)
            return _cp(0)

        idle_lv = nc.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-a-tz--", "lv_game_master", "thinpool_game")
        with (
            patch.object(cs.shutil, "which", return_value="/usr/sbin/tgtadm"),
            patch.object(nc, "run_capture", side_effect=fake_run_capture),
            patch.object(nc, "get_lv_info", return_value=idle_lv),
            patch.object(nc, "udev_settle"),
        ):
            with cs.CloneServingQuiesce(
                "vg_raid0", "lv_game_pc1", self.logger, rtslib_mod=None
            ) as l1:
                self.assertTrue(l1.can_proceed)
                self.assertEqual(l1.backend, "tgt")

            with cs.CloneServingQuiesce(
                "vg_raid0", "lv_game_pc2", self.logger, rtslib_mod=None
            ) as l2:
                self.assertFalse(l2.can_proceed)
                self.assertIn("Active tgt session", l2.skipped_reason or "")

        self.assertTrue(any(c[0] == "tgtadm" and "delete" in c for c in cmds))
        self.assertTrue(any(c[0] == "tgtadm" and "new" in c for c in cmds))
        self.assertTrue(
            any(
                c[0] == "tgtadm"
                and "update" in c
                and "scsi_id=IET 00010001,scsi_sn=beaf11" in c
                for c in cmds
            )
        )

    def test_master_iscsi_quiesce_lifecycle_abort_and_dry_run(self) -> None:
        cfg = cs.ServingConfig(mount_dir=self.tmp_path / "mnt_master_iscsi")
        cfgfs = self.tmp_path / "configfs_master"
        storage_objects: list[FakeBlockSO] = []
        targets: list[FakeTarget] = []

        so_master = FakeBlockSO(
            name="game-master",
            dev="/dev/vg_raid0/lv_game_master",
            wwn="99999999-aaaa-bbbb-cccc-dddddddddddd",
            attributes={"emulate_tpu": "1"},
            registry=storage_objects,
        )
        t_master = FakeTarget("iqn.2026-01.lan.nas-host:game-master")
        tpg_master = FakeTPG(t_master, tag=1)
        lun_master = FakeLUN(tpg_master, so_master, lun=0)
        acl_admin = FakeNodeACL("iqn.1991-05.com.microsoft:admin-pc")
        FakeMappedLUN(acl_admin, mapped_lun=0, tpg_lun=lun_master, write_protect=False)
        tpg_master.node_acls.append(acl_admin)
        targets.append(t_master)

        acl_dir = cfgfs / "iscsi" / t_master.wwn / "tpgt_1" / "acls" / acl_admin.node_wwn
        acl_dir.mkdir(parents=True)
        (acl_dir / "info").write_text("No active iSCSI Session for Initiator Endpoint\n", encoding="utf-8")

        fake_rtslib = make_fake_rtslib(storage_objects, targets)
        closed_master = nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game")

        with (
            patch.object(nc, "get_lv_info", return_value=closed_master),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(nc, "udev_settle"),
        ):
            with cs.MasterIscsiQuiesce(cfg, self.logger, rtslib_mod=fake_rtslib, configfs_root=cfgfs) as q:
                self.assertTrue(q.has_detached)
                q.mark_lio_save_needed()

        self.assertEqual(fake_rtslib.saved_count, 1)
        self.assertEqual(storage_objects[0].wwn, "99999999-aaaa-bbbb-cccc-dddddddddddd")

        # Active admin-pc aborts cleanly
        (acl_dir / "info").write_text(
            "InitiatorName: iqn.1991-05.com.microsoft:admin-pc\n"
            "Session State: TARG_SESS_STATE_LOGGED_IN\n",
            encoding="utf-8",
        )
        with self.assertRaises(nc.SafetyAbortError):
            with cs.MasterIscsiQuiesce(cfg, self.logger, rtslib_mod=fake_rtslib, configfs_root=cfgfs):
                pass

        # Dry-run + verify_master_quiescent allow_dry_run_lio_open
        (acl_dir / "info").write_text("No active iSCSI Session for Initiator Endpoint\n", encoding="utf-8")
        dry_cfg = cs.ServingConfig(mount_dir=self.tmp_path / "mnt_dry", dry_run=True)
        open_master = nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-aotz--", "", "thinpool_game")
        only_lio = nc.OpenLvHolders(
            lio_backstores=[("iblock_0/game-master", "/dev/vg_raid0/lv_game_master")]
        )
        with (
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(nc, "get_lv_info", return_value=open_master),
            patch.object(cs, "inspect_lv_holders", return_value=only_lio),
        ):
            with cs.MasterIscsiQuiesce(dry_cfg, self.logger, rtslib_mod=fake_rtslib, configfs_root=cfgfs) as q:
                self.assertTrue(q.dry_run_would_detach)
                cs.verify_master_quiescent(dry_cfg, allow_dry_run_lio_open=True)

    def test_inspect_and_format_open_lv_holders(self) -> None:
        sys_block = self.tmp_path / "sys_block"
        cfgfs = self.tmp_path / "configfs"
        proc_root = self.tmp_path / "proc"

        (sys_block / "dm-5" / "holders" / "dm-10").mkdir(parents=True)
        (sys_block / "dm-10" / "dm").mkdir(parents=True)
        (sys_block / "dm-10" / "dm" / "name").write_text("vg_raid0-lv_game_masterp1\n", encoding="utf-8")
        (sys_block / "loop3" / "loop").mkdir(parents=True)
        (sys_block / "loop3" / "loop" / "backing_file").write_text(
            "/dev/vg_raid0/lv_game_master\n", encoding="utf-8"
        )
        (cfgfs / "core" / "iblock_0" / "game_master").mkdir(parents=True)
        (cfgfs / "core" / "iblock_0" / "game_master" / "udev_path").write_text(
            "/dev/vg_raid0/lv_game_master\n", encoding="utf-8"
        )
        fd_dir = proc_root / "4321" / "fd"
        fd_dir.mkdir(parents=True)
        (proc_root / "4321" / "comm").write_text("qemu-system-x86\n", encoding="utf-8")
        (fd_dir / "7").symlink_to("/dev/dm-5")

        def fake_realpath(path: str) -> str:
            if path in ("/dev/vg_raid0/lv_game_master", "/dev/mapper/vg_raid0-lv_game_master"):
                return "/dev/dm-5"
            return path

        with (
            patch.object(nc.os.path, "realpath", side_effect=fake_realpath),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(cs, "find_tgt_holders", return_value=[]),
        ):
            holders = cs.inspect_lv_holders(
                "vg_raid0",
                "lv_game_master",
                sys_block_root=sys_block,
                configfs_root=cfgfs,
                proc_root=proc_root,
            )

        msg = cs.format_open_lv_error("vg_raid0", "lv_game_master", "Vwi-aotz--", holders=holders)
        self.assertIn("vg_raid0-lv_game_masterp1", msg)
        self.assertIn("sudo kpartx -dvs /dev/vg_raid0/lv_game_master", msg)
        self.assertIn("sudo losetup -d /dev/loop3", msg)
        self.assertIn("iblock_0/game_master", msg)
        self.assertIn("qemu-system-x86 (pid 4321)", msg)

    def test_cli_status_json_check_clone_and_check_master(self) -> None:
        statuses = {
            "lv_game_pc1": cs.CloneServingStatus(
                clone_lv="lv_game_pc1",
                backend="lio",
                state=cs.CLONE_STATE_IDLE,
                targets=("iqn.pc1/tpg1",),
                lv_exists=True,
                lv_active=True,
                lv_attr="Vwi-a-tz--",
            ),
            "lv_game_pc2": cs.CloneServingStatus(
                clone_lv="lv_game_pc2",
                backend="lio",
                state=cs.CLONE_STATE_ACTIVE,
                active_sessions=("iqn.pc2/tpg1 (dynamic:win2)",),
                targets=("iqn.pc2/tpg1",),
                lv_exists=True,
                lv_active=True,
                lv_open=True,
                lv_attr="Vwi-aotz--",
            ),
        }

        with patch.object(cs, "get_clone_serving_statuses", return_value=statuses):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cs.main(["--clones", "lv_game_pc1,lv_game_pc2", "status", "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(out.getvalue())
            self.assertEqual(payload["clones"][0]["state"], "IDLE")
            self.assertEqual(payload["clones"][1]["state"], "ACTIVE")

            out_text = io.StringIO()
            with redirect_stdout(out_text):
                rc_text = cs.main(["--clones", "lv_game_pc1,lv_game_pc2"])
            self.assertEqual(rc_text, 0)
            self.assertIn("IDLE", out_text.getvalue())
            self.assertIn("ACTIVE", out_text.getvalue())

        with patch.object(
            cs,
            "get_clone_serving_statuses",
            return_value={"lv_game_pc1": statuses["lv_game_pc1"]},
        ):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cs.main(["check-clone", "lv_game_pc1"]), 0)

        with patch.object(
            cs,
            "get_clone_serving_statuses",
            return_value={"lv_game_pc2": statuses["lv_game_pc2"]},
        ):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cs.main(["check-clone", "lv_game_pc2"]), 1)

        with patch.object(cs, "verify_master_quiescent"):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cs.main(["check-master"]), 0)

        with patch.object(
            cs,
            "verify_master_quiescent",
            side_effect=nc.SafetyAbortError("VM 'tiny10' is in state 'RUNNING'"),
        ):
            with redirect_stderr(io.StringIO()):
                self.assertEqual(cs.main(["check-master"]), 1)

    def test_master_lio_backup_roundtrip_and_unexpose_expose_lifecycle(self) -> None:
        cfgfs = self.tmp_path / "cfgfs_master"
        backup_file = self.tmp_path / "state" / "master_lio_backup.json"
        storage_objects: list[FakeBlockSO] = []
        targets: list[FakeTarget] = []

        so = FakeBlockSO(
            name="game-master",
            dev="/dev/dm-12",
            wwn="aaaa1111-2222-3333-4444-555566667777",
            readonly=False,
            attributes={"emulate_tpu": "1"},
            registry=storage_objects,
        )
        tgt = FakeTarget("iqn.2026-11.lan.nas:game-master")
        tpg = FakeTPG(tgt, tag=1)
        lun = FakeLUN(tpg, so, lun=0)
        acl = FakeNodeACL("iqn.1991-05.com.microsoft:admin-pc")
        FakeMappedLUN(acl, mapped_lun=0, tpg_lun=lun, write_protect=False)
        tpg.node_acls.append(acl)
        targets.append(tgt)
        (cfgfs / "iscsi" / tgt.wwn / "tpgt_1").mkdir(parents=True)

        fake_rtslib = make_fake_rtslib(storage_objects, targets)
        cfg = cs.ServingConfig(vg="vg_raid0", master_lv="lv_game_master", vm_name="tiny10")
        closed_lv = nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game")

        # 1. Inspect exposed idle state
        with patch.object(
            nc,
            "clone_dev_identities",
            return_value={"/dev/vg_raid0/lv_game_master", "/dev/dm-12"},
        ):
            st_exposed = cs.get_master_iscsi_status(
                "vg_raid0",
                "lv_game_master",
                backup_file=backup_file,
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
            )
            self.assertTrue(st_exposed["exposed"])
            self.assertEqual(st_exposed["state"], "EXPOSED")
            self.assertEqual(st_exposed["backstores"], ["block/game-master"])
            self.assertEqual(st_exposed["targets"], ["iqn.2026-11.lan.nas:game-master/tpg1"])
            self.assertTrue(st_exposed["can_unexpose"])
            self.assertFalse(st_exposed["can_expose"])

            # 2. Active session prevents unexpose without touching backup or LIO
            (cfgfs / "iscsi" / tgt.wwn / "tpgt_1" / "dynamic_sessions").write_text(
                "iqn.1991-05.com.microsoft:admin-pc\n", encoding="utf-8"
            )
            st_active = cs.get_master_iscsi_status(
                "vg_raid0",
                "lv_game_master",
                backup_file=backup_file,
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
            )
            self.assertEqual(st_active["state"], "ACTIVE")
            self.assertFalse(st_active["can_unexpose"])
            with self.assertRaises(nc.SafetyAbortError):
                cs.unexpose_master_lio(
                    cfg,
                    self.logger,
                    backup_file=backup_file,
                    rtslib_mod=fake_rtslib,
                    configfs_root=cfgfs,
                )
            self.assertEqual(len(storage_objects), 1)
            (cfgfs / "iscsi" / tgt.wwn / "tpgt_1" / "dynamic_sessions").write_text("", encoding="utf-8")

            # 3. Idle unexpose saves backup metadata, detaches LUN+SO, and calls saveconfig
            with (
                patch.object(nc, "udev_settle"),
                patch.object(nc, "get_lv_info", return_value=closed_lv),
            ):
                res_unexp = cs.unexpose_master_lio(
                    cfg,
                    self.logger,
                    backup_file=backup_file,
                    rtslib_mod=fake_rtslib,
                    configfs_root=cfgfs,
                )
            self.assertTrue(res_unexp["changed"])
            self.assertFalse(res_unexp["exposed"])
            self.assertTrue(backup_file.is_file())
            self.assertEqual(len(storage_objects), 0)
            self.assertEqual(len(tpg.luns), 0)
            self.assertEqual(fake_rtslib.saved_count, 1)

            loaded_specs = cs.load_lio_backup_file(backup_file, "vg_raid0", "lv_game_master")
            self.assertEqual(len(loaded_specs), 1)
            self.assertEqual(loaded_specs[0].wwn, "aaaa1111-2222-3333-4444-555566667777")
            self.assertEqual(loaded_specs[0].attributes, {"emulate_tpu": "1"})
            self.assertEqual(
                loaded_specs[0].luns[0].mapped_luns[0].initiator_wwn,
                "iqn.1991-05.com.microsoft:admin-pc",
            )

            # Already unexposed is a clean no-op
            res_noop = cs.unexpose_master_lio(
                cfg,
                self.logger,
                backup_file=backup_file,
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
            )
            self.assertFalse(res_noop["changed"])

            st_unexp = cs.get_master_iscsi_status(
                "vg_raid0",
                "lv_game_master",
                backup_file=backup_file,
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
            )
            self.assertFalse(st_unexp["exposed"])
            self.assertEqual(st_unexp["state"], "UNEXPOSED")
            self.assertTrue(st_unexp["can_expose"])
            self.assertEqual(st_unexp["saved_targets"], ["iqn.2026-11.lan.nas:game-master/tpg1"])

            # 4. Refuse expose if tiny10 is RUNNING or backup is missing
            with patch.object(
                cs,
                "verify_master_quiescent",
                side_effect=nc.SafetyAbortError("VM 'tiny10' is RUNNING"),
            ):
                with self.assertRaises(nc.SafetyAbortError):
                    cs.expose_master_lio(
                        cfg,
                        self.logger,
                        backup_file=backup_file,
                        rtslib_mod=fake_rtslib,
                        configfs_root=cfgfs,
                    )
            with self.assertRaises(nc.SafetyAbortError):
                cs.expose_master_lio(
                    cfg,
                    self.logger,
                    backup_file=self.tmp_path / "missing_backup.json",
                    rtslib_mod=fake_rtslib,
                    configfs_root=cfgfs,
                )

            # 5. Quiescent expose restores normalized /dev/vg_raid0/lv_game_master, WWN, attrs, LUN & ACLs
            with patch.object(cs, "verify_master_quiescent"):
                res_exp = cs.expose_master_lio(
                    cfg,
                    self.logger,
                    backup_file=backup_file,
                    rtslib_mod=fake_rtslib,
                    configfs_root=cfgfs,
                )
            self.assertTrue(res_exp["changed"])
            self.assertTrue(res_exp["exposed"])
            self.assertEqual(len(storage_objects), 1)
            restored_so = storage_objects[0]
            self.assertEqual(restored_so.udev_path, "/dev/vg_raid0/lv_game_master")
            self.assertEqual(restored_so.wwn, "aaaa1111-2222-3333-4444-555566667777")
            self.assertEqual(restored_so.attributes, {"emulate_tpu": "1"})
            self.assertEqual(len(tpg.luns), 1)
            self.assertEqual(len(acl.mapped_luns), 1)
            self.assertEqual(fake_rtslib.saved_count, 2)

    def test_configfs_fast_path_clones_master_and_permission_fail_safe(self) -> None:
        cfgfs = self.tmp_path / "configfs"
        fake_dev = self.tmp_path / "dev_links"
        fake_dev.mkdir()
        pc1_dev = fake_dev / "lv_game_pc1"
        master_dev = fake_dev / "lv_game_master"
        pc1_dev.write_text("", encoding="utf-8")
        master_dev.write_text("", encoding="utf-8")

        # Create iblock core storage objects + iSCSI TPG LUN symlinks + sessions
        so_pc1 = cfgfs / "core" / "iblock_0" / "game_pc1"
        so_pc1.mkdir(parents=True)
        (so_pc1 / "udev_path").write_text(str(pc1_dev) + "\n", encoding="utf-8")

        so_master = cfgfs / "core" / "iblock_0" / "game_master"
        so_master.mkdir(parents=True)
        (so_master / "udev_path").write_text(str(master_dev) + "\n", encoding="utf-8")

        lun_pc1 = cfgfs / "iscsi" / "iqn.2026-01.lan.nas:game-pc1" / "tpgt_1" / "lun" / "lun_0"
        lun_pc1.mkdir(parents=True)
        (lun_pc1 / "bs_pc1").symlink_to(so_pc1)
        acl_pc1 = cfgfs / "iscsi" / "iqn.2026-01.lan.nas:game-pc1" / "tpgt_1" / "acls" / "iqn.1991-05.com.microsoft:pc1"
        acl_pc1.mkdir(parents=True)
        (acl_pc1 / "info").write_text("Session State: TARG_SESS_STATE_LOGGED_IN\n", encoding="utf-8")

        lun_master = cfgfs / "iscsi" / "iqn.2026-01.lan.nas:game-master" / "tpgt_1" / "lun" / "lun_0"
        lun_master.mkdir(parents=True)
        (lun_master / "bs_master").symlink_to(so_master)

        def fake_ids(path_or_vg: str, lv_name: str | None = None):
            if lv_name is not None:
                path_str = str(fake_dev / lv_name)
            else:
                path_str = path_or_vg
            return {f"id:{Path(path_str).name}"}

        lv_map = {
            "lv_game_pc1": nc.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-aotz--", "lv_game_master", "thinpool_game"),
            "lv_game_pc2": nc.LvInfo("vg_raid0", "lv_game_pc2", "Vwi-a-tz--", "lv_game_master", "thinpool_game"),
        }

        with (
            patch.object(cs.nc, "clone_dev_identities", side_effect=lambda vg, c: fake_ids(vg, c)),
            patch.object(cs.nc, "canonical_dev_identities", side_effect=fake_ids),
            patch.object(cs, "_inspect_lio_clones", side_effect=AssertionError("rtslib path should not run")),
            patch.object(cs, "collect_lio_backups_for_lv", side_effect=AssertionError("rtslib path should not run")),
        ):
            detailed = cs._inspect_lio_clones_configfs_detailed(
                "vg_raid0", ("lv_game_pc1", "lv_game_pc2"), configfs_root=cfgfs
            )
            self.assertIsNotNone(detailed)
            assert detailed is not None
            sessions, targets, backstores = detailed
            self.assertEqual(targets["lv_game_pc1"], ["iqn.2026-01.lan.nas:game-pc1/tpg1"])
            self.assertEqual(backstores["lv_game_pc1"], ["block/game_pc1"])
            self.assertEqual(len(sessions["lv_game_pc1"]), 1)
            self.assertEqual(targets["lv_game_pc2"], [])

            q_sessions = cs.query_clone_sessions_lio(
                "vg_raid0", ("lv_game_pc1", "lv_game_pc2"), configfs_root=cfgfs
            )
            self.assertEqual(q_sessions, sessions)

            statuses = cs.get_clone_serving_statuses(
                "vg_raid0",
                ("lv_game_pc1", "lv_game_pc2"),
                configfs_root=cfgfs,
                lv_infos=lv_map,
            )
            self.assertEqual(statuses["lv_game_pc1"].backend, "lio")
            self.assertEqual(statuses["lv_game_pc1"].state, cs.CLONE_STATE_ACTIVE)
            self.assertEqual(statuses["lv_game_pc2"].backend, "standalone")
            self.assertEqual(statuses["lv_game_pc2"].state, cs.CLONE_STATE_IDLE)

            master_status = cs.get_master_iscsi_status(
                "vg_raid0",
                "lv_game_master",
                backup_file=self.tmp_path / "none.json",
                configfs_root=cfgfs,
            )
            self.assertTrue(master_status["exposed"])
            self.assertEqual(master_status["state"], "EXPOSED")
            self.assertEqual(master_status["backstores"], ["block/game_master"])
            self.assertEqual(master_status["targets"], ["iqn.2026-01.lan.nas:game-master/tpg1"])

        # PermissionError inside configfs must fail safe (return None instead of empty sessions)
        orig_scandir = cs.os.scandir

        def perm_on_iscsi(path):
            if str(path) == str(cfgfs / "iscsi"):
                raise PermissionError("EACCES")
            return orig_scandir(path)

        with (
            patch.object(cs.nc, "clone_dev_identities", side_effect=lambda vg, c: fake_ids(vg, c)),
            patch.object(cs.nc, "canonical_dev_identities", side_effect=fake_ids),
            patch.object(cs.os, "scandir", side_effect=perm_on_iscsi),
        ):
            self.assertIsNone(
                cs._inspect_lio_clones_configfs_detailed("vg_raid0", ("lv_game_pc1",), configfs_root=cfgfs)
            )

    def test_provision_deprovision_and_change_target_iqn(self) -> None:
        cfgfs = self.tmp_path / "cfgfs_prov"
        cfgfs.mkdir(parents=True)
        storage_objects: list[FakeBlockSO] = []
        targets: list[FakeTarget] = []
        fake_rtslib = make_fake_rtslib(storage_objects, targets)

        class FakePortal:
            def __init__(self, tpg, ip_address: str, port: int = 3260) -> None:
                self.ip_address = ip_address
                self.port = int(port)
                if not hasattr(tpg, "network_portals"):
                    tpg.network_portals = []
                tpg.network_portals.append(self)

        def create_target(fabric, wwn: str):
            t = FakeTarget(wwn, getattr(fabric, "name", "iscsi"))
            t.delete = lambda: targets.remove(t) if t in targets else None
            targets.append(t)
            return t

        def create_tpg(target, tag: int = 1):
            tpg = FakeTPG(target, tag=tag)
            tpg.attributes = {}
            tpg.parameters = {}
            tpg.network_portals = []
            tpg.enable = True
            tpg.set_attribute = lambda k, v: tpg.attributes.__setitem__(k, v)
            tpg.set_parameter = lambda k, v: tpg.parameters.__setitem__(k, v)
            tpg.dump = lambda: {
                "tag": tpg.tag,
                "enable": tpg.enable,
                "attributes": dict(tpg.attributes),
                "parameters": dict(tpg.parameters),
                "portals": [
                    {"ip_address": p.ip_address, "port": p.port}
                    for p in tpg.network_portals
                ],
            }
            return tpg

        def create_node_acl(tpg, node_wwn: str):
            acl = FakeNodeACL(node_wwn)
            tpg.node_acls.append(acl)
            return acl

        fake_rtslib.FabricModule = FakeFabric
        fake_rtslib.Target = create_target
        fake_rtslib.TPG = create_tpg
        fake_rtslib.NetworkPortal = FakePortal
        fake_rtslib.NodeACL = create_node_acl

        # 1. IQN validation and auto-suggestion
        self.assertEqual(
            cs.validate_iscsi_iqn("IQN.2026-01.LAN.NAS-HOST:Game-PC4"),
            "iqn.2026-01.lan.nas-host:game-pc4",
        )
        with self.assertRaises(ValueError):
            cs.validate_iscsi_iqn("not-an-iqn")
        self.assertEqual(
            cs.suggest_clone_iqn(
                "lv_game_pc4",
                ["iqn.2026-01.lan.my-nas:game-pc1/tpg1"],
            ),
            "iqn.2026-01.lan.my-nas:game-pc4",
        )

        # 2. Provision static-ACL clone target
        prov = cs.provision_lio_clone_target(
            "vg_raid0",
            "lv_game_pc4",
            "iqn.2026-01.lan.my-nas:game-pc4",
            self.logger,
            acl_mode="static",
            initiator_iqns=["iqn.1991-05.com.microsoft:client-pc4"],
            rtslib_mod=fake_rtslib,
            configfs_root=cfgfs,
        )
        self.assertEqual(prov["target_iqn"], "iqn.2026-01.lan.my-nas:game-pc4")
        self.assertEqual(prov["backstore"], "block/game_pc4")
        self.assertEqual(len(storage_objects), 1)
        orig_wwn = storage_objects[0].wwn
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0].tpgs[0].attributes["generate_node_acls"], "0")
        self.assertEqual(len(targets[0].tpgs[0].node_acls), 1)
        self.assertEqual(len(targets[0].tpgs[0].node_acls[0].mapped_luns), 1)

        # 3. Change IQN preserves exact backstore WWN, portals, attributes, and NodeACL MappedLUNs
        renamed = cs.change_lv_target_iqn(
            "vg_raid0",
            "lv_game_pc4",
            "iqn.2026-01.lan.my-nas:station-04",
            self.logger,
            rtslib_mod=fake_rtslib,
            configfs_root=cfgfs,
        )
        self.assertTrue(renamed["changed"])
        self.assertEqual(renamed["old_iqn"], "iqn.2026-01.lan.my-nas:game-pc4")
        self.assertEqual(renamed["new_iqn"], "iqn.2026-01.lan.my-nas:station-04")
        self.assertEqual([t.wwn for t in targets], ["iqn.2026-01.lan.my-nas:station-04"])
        self.assertEqual(storage_objects[0].wwn, orig_wwn)
        new_tpg = targets[0].tpgs[0]
        self.assertEqual(new_tpg.attributes["generate_node_acls"], "0")
        self.assertEqual(new_tpg.node_acls[0].node_wwn, "iqn.1991-05.com.microsoft:client-pc4")
        self.assertEqual(len(new_tpg.node_acls[0].mapped_luns), 1)

        # 3b. Migration preserves original TPG enable state even if old TPG was disabled
        old_t = create_target(fake_rtslib.FabricModule("iscsi"), "iqn.2026-01.lan.my-nas:old-disabled")
        old_tpg = create_tpg(old_t, tag=1)
        old_tpg.enable = False
        old_tpg.set_attribute = lambda k, v: old_tpg.attributes.__setitem__(k, v)
        cs._migrate_single_lio_target_iqn(
            fake_rtslib,
            old_t,
            "iqn.2026-01.lan.my-nas:new-enabled",
            tpg_enable_override={1: True},
        )
        migrated = next(t for t in targets if t.wwn == "iqn.2026-01.lan.my-nas:new-enabled")
        self.assertTrue(migrated.tpgs[0].enable)
        targets.remove(migrated)

        # 4. Change IQN on unexposed master updates both shell target and master_lio_backup.json
        backup_file = self.tmp_path / "master_lio_backup.json"
        shell_tgt = create_target(FakeFabric("iscsi"), "iqn.2026-01.lan.my-nas:game-master")
        create_tpg(shell_tgt, tag=1)
        cs.save_lio_backup_file(
            backup_file,
            "vg_raid0",
            "lv_game_master",
            [
                cs.LioStorageBackup(
                    plugin="block",
                    name="game_master",
                    dev="/dev/vg_raid0/lv_game_master",
                    wwn="master-wwn-1",
                    luns=[
                        cs.LioLunSpec(
                            target_wwn="iqn.2026-01.lan.my-nas:game-master",
                            fabric="iscsi",
                            tpg_tag=1,
                            lun_index=0,
                        )
                    ],
                )
            ],
        )
        m_res = cs.change_lv_target_iqn(
            "vg_raid0",
            "lv_game_master",
            "iqn.2026-01.lan.my-nas:admin-master",
            self.logger,
            backup_file=backup_file,
            rtslib_mod=fake_rtslib,
            configfs_root=cfgfs,
        )
        self.assertTrue(m_res["changed"])
        reloaded = cs.load_lio_backup_file(backup_file, "vg_raid0", "lv_game_master")
        self.assertEqual(reloaded[0].luns[0].target_wwn, "iqn.2026-01.lan.my-nas:admin-master")
        self.assertIn("iqn.2026-01.lan.my-nas:admin-master", [t.wwn for t in targets])

        # 5. Deprovision clone target cleans LUN, backstore, and empty target
        with patch.object(cs.shutil, "which", return_value=None):
            dep = cs.deprovision_clone_target(
                "vg_raid0",
                "lv_game_pc4",
                self.logger,
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
            )
        self.assertEqual(dep["removed_backstores"], ["block/game_pc4"])
        self.assertEqual(dep["removed_targets"], ["iqn.2026-01.lan.my-nas:station-04"])
        self.assertEqual(storage_objects, [])

    def test_provision_master_lio_target_backup_and_unexpose(self) -> None:
        cfgfs = self.tmp_path / "cfgfs_master_prov"
        cfgfs.mkdir(parents=True)
        storage_objects: list[FakeBlockSO] = []
        targets: list[FakeTarget] = []
        fake_rtslib = make_fake_rtslib(storage_objects, targets)

        class FakePortal:
            def __init__(self, tpg, ip_address: str, port: int = 3260) -> None:
                self.ip_address = ip_address
                self.port = int(port)
                tpg.network_portals.append(self)

        def create_target(fabric, wwn: str):
            t = FakeTarget(wwn, getattr(fabric, "name", "iscsi"))
            t.delete = lambda: targets.remove(t) if t in targets else None
            targets.append(t)
            return t

        def create_tpg(target, tag: int = 1):
            tpg = FakeTPG(target, tag=tag)
            tpg.attributes = {}
            tpg.parameters = {}
            tpg.network_portals = []
            tpg.enable = True
            tpg.set_attribute = lambda k, v: tpg.attributes.__setitem__(k, v)
            tpg.set_parameter = lambda k, v: tpg.parameters.__setitem__(k, v)
            tpg.dump = lambda: {
                "tag": tpg.tag,
                "enable": tpg.enable,
                "attributes": dict(tpg.attributes),
                "parameters": dict(tpg.parameters),
                "portals": [
                    {"ip_address": p.ip_address, "port": p.port}
                    for p in tpg.network_portals
                ],
            }
            return tpg

        def create_node_acl(tpg, node_wwn: str):
            acl = FakeNodeACL(node_wwn)
            tpg.node_acls.append(acl)
            return acl

        fake_rtslib.FabricModule = FakeFabric
        fake_rtslib.Target = create_target
        fake_rtslib.TPG = create_tpg
        fake_rtslib.NetworkPortal = FakePortal
        fake_rtslib.NodeACL = create_node_acl

        backup_file = self.tmp_path / "master_lio_backup.json"
        with (
            patch.object(cs.nc, "get_lv_info", return_value=None),
            patch.object(cs.nc, "udev_settle"),
        ):
            res_unexp = cs.provision_master_lio_target(
                "vg_raid0",
                "lv_game_master",
                "iqn.2026-01.lan.nas:game-master",
                backup_file,
                self.logger,
                expose_now=False,
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
            )
        self.assertFalse(res_unexp["exposed"])
        self.assertTrue(backup_file.is_file())
        self.assertEqual(res_unexp["target_iqn"], "iqn.2026-01.lan.nas:game-master")
        self.assertEqual(storage_objects, [])
        loaded = cs.load_lio_backup_file(backup_file, "vg_raid0", "lv_game_master")
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].luns[0].target_wwn, "iqn.2026-01.lan.nas:game-master")

        # Re-provisioning when backup already exists raises ValueError
        with self.assertRaises(ValueError):
            cs.provision_master_lio_target(
                "vg_raid0",
                "lv_game_master",
                "iqn.2026-01.lan.nas:game-master-2",
                backup_file,
                self.logger,
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
            )

        # Provisioning fresh backup with expose_now=True leaves master exposed
        backup_exp = self.tmp_path / "master_lio_exposed.json"
        storage_objects.clear()
        targets.clear()
        res_exp = cs.provision_master_lio_target(
            "vg_raid0",
            "lv_game_master",
            "iqn.2026-01.lan.nas:game-master-exp",
            backup_exp,
            self.logger,
            expose_now=True,
            rtslib_mod=fake_rtslib,
            configfs_root=cfgfs,
        )
        self.assertTrue(res_exp["exposed"])
        self.assertTrue(backup_exp.is_file())
        self.assertEqual(len(storage_objects), 1)
        self.assertEqual([t.wwn for t in targets], ["iqn.2026-01.lan.nas:game-master-exp"])

    def test_set_master_initiator_acls_exposed_and_unexposed(self) -> None:
        """Update master initiator ACLs (static <-> demo) both when exposed and unexposed."""
        from types import SimpleNamespace

        cfgfs = self.tmp_path / "configfs"
        cfgfs.mkdir()
        storage_objects: list[Any] = []
        targets: list[Any] = []

        class FakeSO:
            def __init__(self, name: str, dev: str, readonly: bool = False):
                self.plugin = "block"
                self.name = name
                self.udev_path = dev
                self.wwn = "11111111-2222-3333-4444-555555555555"
                self.readonly = readonly

            def dump(self) -> dict[str, Any]:
                return {
                    "plugin": self.plugin,
                    "name": self.name,
                    "dev": self.udev_path,
                    "wwn": self.wwn,
                    "readonly": self.readonly,
                    "attributes": {},
                }

            def delete(self) -> None:
                if self in storage_objects:
                    storage_objects.remove(self)

        class FakeMappedLun:
            def __init__(self, acl: Any, mapped_lun: int, tpg_lun: int, write_protect: bool = False):
                self.acl = acl
                self.mapped_lun = mapped_lun
                self.tpg_lun = SimpleNamespace(lun=tpg_lun)
                self.write_protect = write_protect
                acl.mapped_luns.append(self)

            def delete(self) -> None:
                if self in self.acl.mapped_luns:
                    self.acl.mapped_luns.remove(self)

        class FakeACL:
            def __init__(self, tpg: Any, node_wwn: str):
                self.tpg = tpg
                self.node_wwn = node_wwn
                self.mapped_luns: list[Any] = []
                tpg.node_acls.append(self)

            def delete(self) -> None:
                if self in self.tpg.node_acls:
                    self.tpg.node_acls.remove(self)

        class FakeTPG:
            def __init__(self, target: Any, tag: int = 1):
                self.parent_target = target
                self.tag = tag
                self.luns: list[Any] = []
                self.node_acls: list[Any] = []
                self.attributes: dict[str, str] = {
                    "generate_node_acls": "1",
                    "demo_mode_write_protect": "0",
                }
                target.tpgs.append(self)

            def set_attribute(self, k: str, v: str) -> None:
                self.attributes[k] = str(v)

            def get_attribute(self, k: str) -> str:
                return self.attributes[k]

        class FakeLun:
            def __init__(self, tpg: Any, storage_object: Any, lun: int = 0):
                self.tpg = tpg
                self.storage_object = storage_object
                self.lun = lun
                tpg.luns.append(self)

            def delete(self) -> None:
                if self in self.tpg.luns:
                    self.tpg.luns.remove(self)

        class FakeTarget:
            def __init__(self, wwn: str):
                self.fabric_module = SimpleNamespace(name="iscsi")
                self.wwn = wwn
                self.tpgs: list[Any] = []
                targets.append(self)

        class FakeRoot:
            def __init__(self) -> None:
                self.storage_objects = storage_objects
                self.targets = targets

            def save_to_file(self) -> None:
                pass

        fake_rtslib = SimpleNamespace(
            RTSRoot=FakeRoot,
            NodeACL=FakeACL,
            MappedLUN=FakeMappedLun,
        )

        so = FakeSO("game_master", "/dev/vg_raid0/lv_game_master")
        storage_objects.append(so)
        tgt = FakeTarget("iqn.2026-01.lan.nas:game-master")
        tpg = FakeTPG(tgt, tag=1)
        FakeLun(tpg, so, lun=0)
        backup_file = self.tmp_path / "master_lio_backup.json"

        # 1. Exposed: switch from demo -> static with new initiator
        res1 = cs.set_master_initiator_acls(
            "vg_raid0",
            "lv_game_master",
            "static",
            self.logger,
            initiator_iqns=["iqn.1991-05.com.microsoft:admin-pc1"],
            backup_file=backup_file,
            rtslib_mod=fake_rtslib,
            configfs_root=cfgfs,
        )
        self.assertTrue(res1["exposed"])
        self.assertEqual(res1["acl_mode"], "static")
        self.assertEqual(res1["initiator_iqns"], ["iqn.1991-05.com.microsoft:admin-pc1"])
        self.assertEqual(tpg.attributes["generate_node_acls"], "0")
        self.assertEqual([a.node_wwn for a in tpg.node_acls], ["iqn.1991-05.com.microsoft:admin-pc1"])
        self.assertEqual(len(tpg.node_acls[0].mapped_luns), 1)

        st1 = cs.get_master_iscsi_status(
            "vg_raid0",
            "lv_game_master",
            backup_file=backup_file,
            rtslib_mod=fake_rtslib,
            configfs_root=cfgfs,
        )
        self.assertEqual(st1["acl_mode"], "static")
        self.assertEqual(st1["initiator_iqns"], ["iqn.1991-05.com.microsoft:admin-pc1"])

        # 2. Unexpose, then change initiator while unexposed (updates shell TPG + backup)
        with (
            patch.object(cs.nc, "get_lv_info", return_value=None),
            patch.object(cs.nc, "udev_settle"),
        ):
            cs.unexpose_master_lio(
                SimpleNamespace(vg="vg_raid0", master_lv="lv_game_master"),
                self.logger,
                backup_file=backup_file,
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
            )
        self.assertEqual(storage_objects, [])

        res2 = cs.set_master_initiator_acls(
            "vg_raid0",
            "lv_game_master",
            "static",
            self.logger,
            initiator_iqns=["iqn.1991-05.com.microsoft:admin-pc2"],
            backup_file=backup_file,
            rtslib_mod=fake_rtslib,
            configfs_root=cfgfs,
        )
        self.assertFalse(res2["exposed"])
        self.assertEqual(res2["backend"], "lio-backup")
        self.assertEqual([a.node_wwn for a in tpg.node_acls], ["iqn.1991-05.com.microsoft:admin-pc2"])
        saved_specs = cs.load_lio_backup_file(backup_file, "vg_raid0", "lv_game_master")
        self.assertEqual(
            [ml.initiator_wwn for ml in saved_specs[0].luns[0].mapped_luns],
            ["iqn.1991-05.com.microsoft:admin-pc2"],
        )

        # 3. Switch unexposed master back to demo mode
        res3 = cs.set_master_initiator_acls(
            "vg_raid0",
            "lv_game_master",
            "demo",
            self.logger,
            backup_file=backup_file,
            rtslib_mod=fake_rtslib,
            configfs_root=cfgfs,
        )
        self.assertEqual(res3["acl_mode"], "demo")
        self.assertEqual(res3["initiator_iqns"], [])
        self.assertEqual(tpg.attributes["generate_node_acls"], "1")
        self.assertEqual(tpg.node_acls, [])

    def test_clone_initiator_acl_inspection_and_unserved_guard(self) -> None:
        """Clone ACL inspection reads configfs, and editing refuses unserved clones."""
        from types import SimpleNamespace

        cfgfs = self.tmp_path / "configfs"
        tpg_dir = cfgfs / "iscsi" / "iqn.2026-01.lan.nas:game-pc1" / "tpgt_1"
        (tpg_dir / "attrib").mkdir(parents=True)
        (tpg_dir / "acls" / "iqn.1991-05.com.microsoft:pc1").mkdir(parents=True)
        (tpg_dir / "attrib" / "generate_node_acls").write_text("0", encoding="utf-8")

        mode, inits = cs._inspect_lio_tpg_acl_config(
            ["iqn.2026-01.lan.nas:game-pc1/tpg1"], configfs_root=cfgfs
        )
        self.assertEqual(mode, "static")
        self.assertEqual(inits, ["iqn.1991-05.com.microsoft:pc1"])

        with patch.object(cs, "collect_lio_backups_for_lv", return_value=([], [])):
            with self.assertRaisesRegex(ValueError, "not served"):
                cs.set_clone_initiator_acls(
                    "vg_raid0",
                    "lv_game_pc1",
                    "static",
                    self.logger,
                    initiator_iqns=["iqn.1991-05.com.microsoft:pc1"],
                    rtslib_mod=SimpleNamespace(),
                    configfs_root=cfgfs,
                )

    def test_set_clone_initiator_acls_static_and_demo(self) -> None:
        """Apply static and demo initiator ACLs to a served clone's iSCSI target."""
        from types import SimpleNamespace

        cfgfs = self.tmp_path / "configfs"
        cfgfs.mkdir()
        storage_objects: list[Any] = []
        targets: list[Any] = []

        class FakeSO:
            def __init__(self, name: str, dev: str):
                self.plugin = "block"
                self.name = name
                self.udev_path = dev
                self.wwn = "11111111-2222-3333-4444-555555555555"

            def dump(self) -> dict[str, Any]:
                return {
                    "plugin": self.plugin,
                    "name": self.name,
                    "dev": self.udev_path,
                    "wwn": self.wwn,
                    "readonly": False,
                    "attributes": {},
                }

        class FakeMappedLun:
            def __init__(self, acl: Any, mapped_lun: int, tpg_lun: Any, write_protect: bool = False):
                self.acl = acl
                self.mapped_lun = mapped_lun
                self.tpg_lun = SimpleNamespace(lun=tpg_lun)
                self.write_protect = write_protect
                acl.mapped_luns.append(self)

        class FakeACL:
            def __init__(self, tpg: Any, node_wwn: str):
                self.tpg = tpg
                self.node_wwn = node_wwn
                self.mapped_luns: list[Any] = []
                tpg.node_acls.append(self)

            def delete(self) -> None:
                if self in self.tpg.node_acls:
                    self.tpg.node_acls.remove(self)

        class FakeTPG:
            def __init__(self, target: Any, tag: int = 1):
                self.parent_target = target
                self.tag = tag
                self.luns: list[Any] = []
                self.node_acls: list[Any] = []
                self.attributes: dict[str, str] = {
                    "generate_node_acls": "1",
                    "demo_mode_write_protect": "0",
                }
                target.tpgs.append(self)

            def set_attribute(self, k: str, v: str) -> None:
                self.attributes[k] = str(v)

            def get_attribute(self, k: str) -> str:
                return self.attributes[k]

        class FakeLun:
            def __init__(self, tpg: Any, storage_object: Any, lun: int = 0):
                self.tpg = tpg
                self.storage_object = storage_object
                self.lun = lun
                tpg.luns.append(self)

            def delete(self) -> None:
                if self in self.tpg.luns:
                    self.tpg.luns.remove(self)

        class FakeTarget:
            def __init__(self, wwn: str):
                self.fabric_module = SimpleNamespace(name="iscsi")
                self.wwn = wwn
                self.tpgs: list[Any] = []
                targets.append(self)

        class FakeRoot:
            def __init__(self) -> None:
                self.storage_objects = storage_objects
                self.targets = targets

            def save_to_file(self) -> None:
                pass

        fake_rtslib = SimpleNamespace(
            RTSRoot=FakeRoot,
            NodeACL=FakeACL,
            MappedLUN=FakeMappedLun,
        )

        so = FakeSO("game_pc1", "/dev/vg_raid0/lv_game_pc1")
        storage_objects.append(so)
        tgt = FakeTarget("iqn.2026-01.lan.nas:game-pc1")
        tpg = FakeTPG(tgt, tag=1)
        FakeLun(tpg, so, lun=0)

        res1 = cs.set_clone_initiator_acls(
            "vg_raid0",
            "lv_game_pc1",
            "static",
            self.logger,
            initiator_iqns=["iqn.1991-05.com.microsoft:pc1"],
            rtslib_mod=fake_rtslib,
            configfs_root=cfgfs,
        )
        self.assertEqual(res1["target_iqn"], "iqn.2026-01.lan.nas:game-pc1")
        self.assertEqual(res1["acl_mode"], "static")
        self.assertEqual(res1["initiator_iqns"], ["iqn.1991-05.com.microsoft:pc1"])
        self.assertEqual(tpg.attributes["generate_node_acls"], "0")
        self.assertEqual([a.node_wwn for a in tpg.node_acls], ["iqn.1991-05.com.microsoft:pc1"])
        self.assertEqual(len(tpg.node_acls[0].mapped_luns), 1)

        res2 = cs.set_clone_initiator_acls(
            "vg_raid0",
            "lv_game_pc1",
            "demo",
            self.logger,
            rtslib_mod=fake_rtslib,
            configfs_root=cfgfs,
        )
        self.assertEqual(res2["acl_mode"], "demo")
        self.assertEqual(res2["initiator_iqns"], [])
        self.assertEqual(tpg.attributes["generate_node_acls"], "1")
        self.assertEqual(tpg.node_acls, [])

        # Static without explicit initiators defaults to the target IQN's PC number.
        res3 = cs.set_clone_initiator_acls(
            "vg_raid0",
            "lv_game_pc1",
            "static",
            self.logger,
            rtslib_mod=fake_rtslib,
            configfs_root=cfgfs,
        )
        self.assertEqual(res3["initiator_iqns"], ["iqn.1991-05.com.microsoft:pc1"])
        self.assertEqual([a.node_wwn for a in tpg.node_acls], ["iqn.1991-05.com.microsoft:pc1"])

    def test_suggest_clone_initiator_iqn_prefers_target_number(self) -> None:
        """Default initiator follows the target IQN number, then the clone LV number."""
        self.assertEqual(
            cs.suggest_clone_initiator_iqn(
                "lv_game_pc9", target_iqn="iqn.2026-01.lan.nas:game-pc3"
            ),
            "iqn.1991-05.com.microsoft:pc3",
        )
        self.assertEqual(
            cs.suggest_clone_initiator_iqn(
                "lv_game_pc2", target_iqn="iqn.2026-01.lan.nas:game-pc2/tpg1"
            ),
            "iqn.1991-05.com.microsoft:pc2",
        )
        self.assertEqual(
            cs.suggest_clone_initiator_iqn("lv_game_pc2"),
            "iqn.1991-05.com.microsoft:pc2",
        )
        self.assertEqual(
            cs.suggest_clone_initiator_iqn(
                "custom_clone", ("lv_game_pc1", "lv_game_pc3")
            ),
            "iqn.1991-05.com.microsoft:pc4",
        )
        self.assertEqual(
            cs.suggest_clone_initiator_iqn("custom_clone"),
            "iqn.1991-05.com.microsoft:pc1",
        )

    def test_set_clone_initiator_acls_requires_target_when_ambiguous(self) -> None:
        """Multiple attached iSCSI targets require an explicit --target-iqn."""
        from types import SimpleNamespace

        cfgfs = self.tmp_path / "configfs"
        cfgfs.mkdir()

        def _spec(target_wwn: str) -> Any:
            return SimpleNamespace(
                luns=[
                    SimpleNamespace(
                        fabric="iscsi",
                        target_wwn=target_wwn,
                        tpg_tag=1,
                        lun_index=0,
                    )
                ]
            )

        backups = [(SimpleNamespace(), [], _spec("iqn.2026-01.lan.nas:game-pc1")),
                   (SimpleNamespace(), [], _spec("iqn.2026-01.lan.nas:game-pc1-alt"))]
        with patch.object(cs, "collect_lio_backups_for_lv", return_value=(backups, [])):
            with self.assertRaisesRegex(ValueError, "multiple targets"):
                cs.set_clone_initiator_acls(
                    "vg_raid0",
                    "lv_game_pc1",
                    "static",
                    self.logger,
                    initiator_iqns=["iqn.1991-05.com.microsoft:pc1"],
                    rtslib_mod=SimpleNamespace(RTSRoot=lambda: None),
                    configfs_root=cfgfs,
                )

    def test_expose_master_lio_aborts_when_win_link_recovery_fails(self) -> None:
        cfgfs = self.tmp_path / "cfgfs_h2"
        cfgfs.mkdir(parents=True)
        backup_file = self.tmp_path / "master_lio_backup.json"
        storage_objects: list[FakeBlockSO] = []
        targets: list[FakeTarget] = []
        tgt = FakeTarget("iqn.2026-11.lan.nas:game-master")
        FakeTPG(tgt, tag=1)
        targets.append(tgt)
        fake_rtslib = make_fake_rtslib(storage_objects, targets)

        cs.save_lio_backup_file(
            backup_file,
            "vg_raid0",
            "lv_game_master",
            [
                cs.LioStorageBackup(
                    plugin="block",
                    name="game-master",
                    dev="/dev/vg_raid0/lv_game_master",
                    wwn="11111111-2222-3333-4444-555566667777",
                    luns=[
                        cs.LioLunSpec(
                            target_wwn="iqn.2026-11.lan.nas:game-master",
                            fabric="iscsi",
                            tpg_tag=1,
                            lun_index=0,
                        )
                    ],
                )
            ],
        )
        cfg = cs.ServingConfig(vg="vg_raid0", master_lv="lv_game_master")

        import win_redirects as wr

        with (
            patch.object(
                wr,
                "recover_swapped_links_if_needed",
                side_effect=wr.WinRedirectError("master mount crashed"),
            ),
            patch.object(cs, "verify_master_quiescent") as mock_verify,
        ):
            with self.assertRaisesRegex(nc.SafetyAbortError, "Windows link recovery failed"):
                cs.expose_master_lio(
                    cfg,
                    self.logger,
                    backup_file=backup_file,
                    rtslib_mod=fake_rtslib,
                    configfs_root=cfgfs,
                )
            mock_verify.assert_not_called()
        self.assertEqual(storage_objects, [])
        self.assertEqual(fake_rtslib.saved_count, 0)

    def test_zfs_backend_overrides_lvm_default_across_clone_serving(self) -> None:
        import os

        cfgfs = self.tmp_path / "cfgfs_zfs"
        pool = "zpool_games/nas"
        pc1_zvol = f"/dev/zvol/{pool}/lv_game_pc1"
        master_zvol = f"/dev/zvol/{pool}/lv_game_master"

        # Configfs setup using ZFS /dev/zvol/<pool>/<vol> backstore paths
        so_pc1_dir = cfgfs / "core" / "iblock_0" / "game_pc1"
        so_pc1_dir.mkdir(parents=True)
        (so_pc1_dir / "udev_path").write_text(pc1_zvol + "\n", encoding="utf-8")
        lun_pc1_dir = cfgfs / "iscsi" / "iqn.2026-01.lan.nas:game-pc1" / "tpgt_1" / "lun" / "lun_0"
        lun_pc1_dir.mkdir(parents=True)
        (lun_pc1_dir / "bs_pc1").symlink_to(so_pc1_dir)
        (cfgfs / "iscsi" / "iqn.2026-01.lan.nas:game-pc1" / "tpgt_1" / "dynamic_sessions").write_text(
            "iqn.1991-05.com.microsoft:pc1\n", encoding="utf-8"
        )

        so_master_dir = cfgfs / "core" / "iblock_0" / "game_master"
        so_master_dir.mkdir(parents=True)
        (so_master_dir / "udev_path").write_text(master_zvol + "\n", encoding="utf-8")
        lun_master_dir = cfgfs / "iscsi" / "iqn.2026-01.lan.nas:game-master" / "tpgt_1" / "lun" / "lun_0"
        lun_master_dir.mkdir(parents=True)
        (lun_master_dir / "bs_master").symlink_to(so_master_dir)

        storage_objects: list[FakeBlockSO] = []
        targets: list[FakeTarget] = []
        so_pc1 = FakeBlockSO("game_pc1", pc1_zvol, registry=storage_objects)
        so_master = FakeBlockSO("game_master", master_zvol, registry=storage_objects)
        t_pc1 = FakeTarget("iqn.2026-01.lan.nas:game-pc1")
        t_master = FakeTarget("iqn.2026-01.lan.nas:game-master")
        FakeLUN(FakeTPG(t_pc1, tag=1), so_pc1, lun=0)
        FakeLUN(FakeTPG(t_master, tag=1), so_master, lun=0)
        targets.extend([t_pc1, t_master])
        fake_rtslib = make_fake_rtslib(storage_objects, targets)

        lv_map = {
            "lv_game_pc1": nc.LvInfo(pool, "lv_game_pc1", "Vwi-a-tz--", "lv_game_master", ""),
            "lv_game_master": nc.LvInfo(pool, "lv_game_master", "Vwi-a-tz--", "", ""),
        }

        with patch.dict(os.environ, {"NAS_STORAGE_BACKEND": "lvm"}, clear=False):
            # Confirm default env is LVM so matching /dev/zvol/* MUST use the explicit backend="zfs".
            self.assertFalse(nc.is_zfs_backend())

            # 1. Configfs fast path & query_all_clone_sessions
            statuses_cf = cs.get_clone_serving_statuses(
                pool,
                ("lv_game_pc1",),
                configfs_root=cfgfs,
                lv_infos=lv_map,
                backend="zfs",
            )
            self.assertEqual(statuses_cf["lv_game_pc1"].backend, "lio")
            self.assertEqual(statuses_cf["lv_game_pc1"].state, cs.CLONE_STATE_ACTIVE)
            sessions = cs.query_all_clone_sessions(
                pool, ("lv_game_pc1",), configfs_root=cfgfs, backend="zfs"
            )
            self.assertEqual(len(sessions["lv_game_pc1"]), 1)

            # 2. rtslib path + collect_lio_backups_for_lv
            statuses_rts = cs.get_clone_serving_statuses(
                pool,
                ("lv_game_pc1",),
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
                lv_infos=lv_map,
                backend="zfs",
            )
            self.assertEqual(statuses_rts["lv_game_pc1"].backend, "lio")
            backups, active = cs.collect_lio_backups_for_lv(
                pool, "lv_game_pc1", fake_rtslib, configfs_root=cfgfs, backend="zfs"
            )
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0][2].dev, pc1_zvol)
            self.assertEqual(len(active), 1)

            # 3. Master status, unexpose_master_lio, and CloneServingQuiesce with storage_backend="zfs"
            master_st = cs.get_master_iscsi_status(
                pool,
                "lv_game_master",
                backup_file=self.tmp_path / "missing.json",
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
                backend="zfs",
            )
            self.assertTrue(master_st["exposed"])

            backup_file = self.tmp_path / "zfs_master_backup.json"
            zfs_cfg = cs.ServingConfig(
                vg=pool,
                master_lv="lv_game_master",
                clones=("lv_game_pc1",),
                storage_backend="zfs",
            )
            with (
                patch.object(nc, "udev_settle"),
                patch.object(nc, "get_lv_info", return_value=lv_map["lv_game_master"]),
            ):
                unexp = cs.unexpose_master_lio(
                    zfs_cfg,
                    self.logger,
                    backup_file=backup_file,
                    rtslib_mod=fake_rtslib,
                    configfs_root=cfgfs,
                )
            self.assertTrue(unexp["changed"])
            self.assertFalse(unexp["exposed"])

            # 4. CloneServingQuiesce detaches/restores idle ZVOL in LIO
            (cfgfs / "iscsi" / t_pc1.wwn / "tpgt_1" / "dynamic_sessions").write_text(
                "", encoding="utf-8"
            )
            with (
                patch.object(nc, "udev_settle"),
                patch.object(nc, "get_lv_info", return_value=lv_map["lv_game_pc1"]),
            ):
                with cs.CloneServingQuiesce(
                    pool,
                    "lv_game_pc1",
                    self.logger,
                    rtslib_mod=fake_rtslib,
                    configfs_root=cfgfs,
                    storage_backend="zfs",
                ) as lease:
                    self.assertTrue(lease.can_proceed)
                    self.assertEqual(lease.backend, "lio")
                    self.assertEqual(storage_objects, [])
            self.assertEqual(len(storage_objects), 1)
            self.assertEqual(storage_objects[0].udev_path, pc1_zvol)

            # 5. inspect_lv_holders & format_open_lv_error with backend="zfs"
            sys_block = self.tmp_path / "sys_block_zfs"
            proc_root = self.tmp_path / "proc_zfs"
            sys_block.mkdir()
            proc_root.mkdir()
            with (
                patch.object(nc, "find_mounted_children", return_value=[]),
                patch.object(cs, "find_tgt_holders", return_value=[]),
            ):
                holders = cs.inspect_lv_holders(
                    pool,
                    "lv_game_master",
                    sys_block_root=sys_block,
                    configfs_root=cfgfs,
                    proc_root=proc_root,
                    backend="zfs",
                )
            self.assertEqual(
                holders.lio_backstores, [("iblock_0/game_master", master_zvol)]
            )
            err_msg = cs.format_open_lv_error(
                pool, "lv_game_master", "Vwi-aotz--", holders=holders, backend="zfs"
            )
            self.assertIn("iblock_0/game_master", err_msg)

            # 6. provision_lio_clone_target & change_lv_target_iqn with backend="zfs"
            class FakeFabricWithTarget(FakeFabric):
                pass

            def create_target(fabric, wwn: str):
                t = FakeTarget(wwn, getattr(fabric, "name", "iscsi"))
                t.delete = lambda: targets.remove(t) if t in targets else None
                targets.append(t)
                return t

            def create_tpg(target, tag: int = 1):
                tpg = FakeTPG(target, tag=tag)
                tpg.attributes = {}
                tpg.parameters = {}
                tpg.network_portals = []
                tpg.enable = True
                tpg.set_attribute = lambda k, v: tpg.attributes.__setitem__(k, v)
                tpg.set_parameter = lambda k, v: tpg.parameters.__setitem__(k, v)
                tpg.dump = lambda: {
                    "tag": tpg.tag,
                    "enable": tpg.enable,
                    "attributes": dict(tpg.attributes),
                    "parameters": dict(tpg.parameters),
                    "portals": [],
                }
                return tpg

            fake_rtslib.FabricModule = FakeFabricWithTarget
            fake_rtslib.Target = create_target
            fake_rtslib.TPG = create_tpg
            fake_rtslib.NetworkPortal = lambda tpg, ip, port: None

            prov = cs.provision_lio_clone_target(
                pool,
                "lv_game_pc4",
                "iqn.2026-01.lan.nas:game-pc4",
                self.logger,
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
                backend="zfs",
            )
            self.assertEqual(prov["backstore"], "block/game_pc4")
            created_pc4 = next(so for so in storage_objects if so.name == "game_pc4")
            self.assertEqual(created_pc4.udev_path, f"/dev/zvol/{pool}/lv_game_pc4")

            renamed = cs.change_lv_target_iqn(
                pool,
                "lv_game_pc4",
                "iqn.2026-01.lan.nas:station-04",
                self.logger,
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
                backend="zfs",
            )
            self.assertTrue(renamed["changed"])
            self.assertEqual(renamed["new_iqn"], "iqn.2026-01.lan.nas:station-04")

    def test_restore_lio_storage_object_cleans_up_on_tpg_failure(self) -> None:
        deleted_items: list[str] = []

        class FakeSO:
            def __init__(self, **kwargs):
                self.wwn = kwargs.get("wwn")

            def set_attribute(self, _k, _v):
                pass

            def delete(self):
                deleted_items.append("so")

        class FakeLUN:
            def __init__(self, _tpg, storage_object=None, lun=0):
                self.lun = lun

            def delete(self):
                deleted_items.append(f"lun:{self.lun}")

        fake_tpg = type("TPG", (), {"tag": 1, "node_acls": []})()
        fake_target = type(
            "Target",
            (),
            {
                "fabric_module": type("FM", (), {"name": "iscsi"})(),
                "wwn": "iqn.2026-01.lan.nas:pc1",
                "tpgs": [fake_tpg],
            },
        )()
        fake_rtslib = type(
            "RTSLib",
            (),
            {
                "BlockStorageObject": FakeSO,
                "LUN": FakeLUN,
                "RTSRoot": staticmethod(lambda: type("Root", (), {"targets": [fake_target]})()),
            },
        )()
        spec = cs.LioStorageBackup(
            plugin="block",
            name="game_pc1",
            dev="/dev/vg_raid0/lv_game_pc1",
            wwn=None,
            readonly=False,
            write_back=False,
            attributes={},
            luns=[
                cs.LioLunSpec(
                    target_wwn="iqn.2026-01.lan.nas:pc1",
                    fabric="iscsi",
                    tpg_tag=1,
                    lun_index=0,
                    mapped_luns=[],
                ),
                cs.LioLunSpec(
                    target_wwn="iqn.2026-01.lan.nas:missing",
                    fabric="iscsi",
                    tpg_tag=1,
                    lun_index=1,
                    mapped_luns=[],
                ),
            ],
        )
        with self.assertRaisesRegex(RuntimeError, "not found"):
            cs.restore_lio_storage_object(fake_rtslib, spec, self.logger)
        self.assertEqual(deleted_items, ["lun:0", "so"])

    def test_change_lv_target_iqn_tgt_rolls_back_on_bind_failure(self) -> None:
        tgt_show_out = (
            "Target 2: iqn.2026-01.lan.nas:old\n"
            "    System information:\n"
            "        Driver: iscsi\n"
            "    LUN information:\n"
            "        LUN: 1\n"
            "            Backing store path: /dev/vg_raid0/lv_game_pc1\n"
        )
        cmds: list[list[str]] = []

        def fake_run(cmd, env=None, timeout=None):
            cmds.append(list(cmd))
            if cmd[:6] == ["tgtadm", "--lld", "iscsi", "--op", "show", "--mode"]:
                return _cp(0, tgt_show_out)
            if "--op" in cmd and cmd[cmd.index("--op") + 1] == "bind" and "iqn.2026-01.lan.nas:new" not in " ".join(cmds[-2]):
                # Fail first bind (during migration), succeed on rollback bind
                if sum(1 for c in cmds if "--op" in c and c[c.index("--op") + 1] == "bind") == 1:
                    return _cp(1, "", "bind failed")
            return _cp(0, "")

        with (
            patch.object(cs, "_import_rtslib", return_value=None),
            patch.object(cs.shutil, "which", side_effect=lambda name: "/usr/sbin/tgtadm" if name == "tgtadm" else None),
            patch.object(cs, "_clone_dev_identities", return_value={"/dev/vg_raid0/lv_game_pc1"}),
            patch.object(cs.nc, "canonical_dev_identities", side_effect=lambda p: {p}),
            patch.object(cs.nc, "run_capture", side_effect=fake_run),
        ):
            with self.assertRaisesRegex(RuntimeError, "bind target tid=2 failed"):
                cs.change_lv_target_iqn(
                    "vg_raid0",
                    "lv_game_pc1",
                    "iqn.2026-01.lan.nas:new",
                    self.logger,
                )
        # Verify rollback recreated the original target IQN and re-bound ALL
        self.assertTrue(
            any("-T" in c and "iqn.2026-01.lan.nas:old" in c for c in cmds),
            f"Expected rollback to recreate old IQN in {cmds}",
        )
        self.assertEqual(
            sum(1 for c in cmds if "--op" in c and c[c.index("--op") + 1] == "bind"),
            2,
        )

    def test_iscsi_boot_persistence_lvm_enable_disable_and_cli(self) -> None:
        sd = self.tmp_path / "systemd_lvm"
        sd.mkdir()
        (sd / "rtslib-fb-targetctl.service").write_text("[Unit]\n[Service]\n[Install]\n", encoding="utf-8")
        (sd / "lvm2-monitor.service").write_text("[Unit]\n", encoding="utf-8")
        state_dir = self.tmp_path / "state_lvm"
        savecfg = self.tmp_path / "saveconfig.json"
        cfgfs = self.tmp_path / "configfs_lvm"
        (cfgfs / "iscsi" / "iqn.2026-01.lan.nas:game-pc1" / "tpgt_1").mkdir(parents=True)

        lvs_before = {
            "lv_game_pc1": nc.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-a-tz-k", "lv_game_master", "thinpool_game"),
        }
        lvs_after = {
            "lv_game_pc1": nc.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-a-tz--", "lv_game_master", "thinpool_game"),
        }
        statuses = {
            "lv_game_pc1": cs.CloneServingStatus(
                clone_lv="lv_game_pc1",
                vg="vg_raid0",
                backend="lio",
                state="IDLE",
                targets=("iqn.2026-01.lan.nas:game-pc1/tpg1",),
                served=True,
                lv_exists=True,
                lv_active=True,
                serving_known=True,
            ),
        }

        class FakeRoot:
            def save_to_file(self) -> None:
                savecfg.write_text(
                    json.dumps(
                        {
                            "storage_objects": [{"name": "game_pc1", "plugin": "block"}],
                            "targets": [{"fabric": "iscsi", "wwn": "iqn.2026-01.lan.nas:game-pc1"}],
                        }
                    ),
                    encoding="utf-8",
                )

        fake_rtslib = SimpleNamespace(
            root=SimpleNamespace(default_save_file=str(savecfg)),
            RTSRoot=FakeRoot,
        )

        # Before enable: missing unit enablement, drop-in, activation-skip 'k', and saveconfig.json
        st_before = cs.get_iscsi_boot_persistence_status(
            "vg_raid0",
            ("lv_game_pc1",),
            backend="lvm",
            lv_infos=lvs_before,
            clone_statuses=statuses,
            systemd_dir=sd,
            state_dir=state_dir,
            saveconfig_path=savecfg,
            configfs_root=cfgfs,
            rtslib_mod=fake_rtslib,
            use_systemctl=False,
        )
        self.assertTrue(st_before["supported"])
        self.assertFalse(st_before["ready"])
        self.assertEqual(st_before["service_unit"], "rtslib-fb-targetctl.service")
        self.assertEqual(st_before["lvm_activation_skip_clones"], ["lv_game_pc1"])
        self.assertFalse(st_before["saveconfig_exists"])

        lv_calls: list[list[str]] = []
        active_lv_map = lvs_before

        def fake_run(cmd, env=None, timeout=None):
            nonlocal active_lv_map
            lv_calls.append(list(cmd))
            if cmd[:3] == ["lvchange", "-kn", "-ay"]:
                active_lv_map = lvs_after
            return _cp(0, "")

        with (
            patch.object(cs.nc, "get_lvs_info", side_effect=lambda vg, c, backend=None: active_lv_map),
            patch.object(cs.nc, "run_capture", side_effect=fake_run),
            patch.object(cs.nc, "udev_settle"),
            patch.object(cs, "get_clone_serving_statuses", return_value=statuses),
        ):
            enabled_res = cs.ensure_iscsi_boot_persistence(
                "vg_raid0",
                ("lv_game_pc1",),
                backend="lvm",
                systemd_dir=sd,
                state_dir=state_dir,
                saveconfig_path=savecfg,
                configfs_root=cfgfs,
                rtslib_mod=fake_rtslib,
                use_systemctl=False,
                logger=self.logger,
            )

        self.assertTrue(enabled_res["ok"])
        self.assertTrue(enabled_res["ready"])
        self.assertTrue((sd / "rtslib-fb-targetctl.service.d" / cs.LIO_BOOT_DROPIN_FILENAME).is_file())
        self.assertTrue((sd / "multi-user.target.wants" / "rtslib-fb-targetctl.service").exists())
        self.assertTrue(savecfg.is_file())
        self.assertIn(["lvchange", "-kn", "-ay", "vg_raid0/lv_game_pc1"], lv_calls)
        self.assertFalse(cs.is_boot_autostart_user_disabled(state_dir))

        # Disable without stopping live targets
        with (
            patch.object(cs.nc, "get_lvs_info", return_value=lvs_after),
            patch.object(cs, "get_clone_serving_statuses", return_value=statuses),
        ):
            disabled_res = cs.disable_iscsi_boot_persistence(
                "vg_raid0",
                ("lv_game_pc1",),
                backend="lvm",
                systemd_dir=sd,
                state_dir=state_dir,
                saveconfig_path=savecfg,
                configfs_root=cfgfs,
                rtslib_mod=fake_rtslib,
                use_systemctl=False,
                logger=self.logger,
            )
        self.assertTrue(disabled_res["ok"])
        self.assertFalse(disabled_res["ready"])
        self.assertTrue(disabled_res["user_disabled"])
        self.assertTrue(cs.is_boot_autostart_user_disabled(state_dir))
        self.assertFalse((sd / "multi-user.target.wants" / "rtslib-fb-targetctl.service").exists())

        # CLI boot-status --json & --clones none dry-run
        with (
            patch.object(cs, "get_iscsi_boot_persistence_status", return_value=enabled_res),
            redirect_stdout(io.StringIO()) as buf,
        ):
            rc = cs.main(["--clones", "none", "boot-status", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["ready"])

        with (
            patch.object(cs, "ensure_iscsi_boot_persistence", return_value={**enabled_res, "dry_run": True}) as mock_ens,
            redirect_stdout(io.StringIO()) as buf2,
        ):
            rc2 = cs.main(["--storage-backend", "zfs", "--clones", "none", "ensure-boot-persistence", "--dry-run", "--json"])
        self.assertEqual(rc2, 0)
        self.assertTrue(json.loads(buf2.getvalue())["dry_run"])
        self.assertEqual(mock_ens.call_args.kwargs["backend"], "zfs")

    def test_iscsi_boot_persistence_zfs_with_mdadm(self) -> None:
        sd = self.tmp_path / "systemd_zfs"
        sd.mkdir()
        (sd / "target.service").write_text("[Unit]\n", encoding="utf-8")
        for u in ("zfs-import-cache.service", "zfs-import-scan.service", "zfs-volumes.target", "zfs.target"):
            (sd / u).write_text("[Unit]\n", encoding="utf-8")
        # Enable zfs-volumes.target & zfs.target as static/enabled, leave import services disabled initially
        (sd / "zfs.target.wants").mkdir()
        (sd / "zfs.target.wants" / "zfs-volumes.target").symlink_to(sd / "zfs-volumes.target")
        zcache = self.tmp_path / "zpool.cache"
        zcache.write_text("cache", encoding="utf-8")
        mdstat = self.tmp_path / "mdstat"
        mdstat.write_text("Personalities : [raid0]\nmd0 : active raid0 sdb[0] sdc[1]\n", encoding="utf-8")
        savecfg = self.tmp_path / "zfs_saveconfig.json"
        cfgfs = self.tmp_path / "configfs_zfs"
        (cfgfs / "iscsi" / "iqn.2026-01.lan.nas:pc1" / "tpgt_1").mkdir(parents=True)
        state_dir = self.tmp_path / "state_zfs"

        class FakeRoot:
            def save_to_file(self) -> None:
                savecfg.write_text(
                    json.dumps(
                        {
                            "storage_objects": [{"name": "pc1", "plugin": "block"}],
                            "targets": [{"fabric": "iscsi", "wwn": "iqn.2026-01.lan.nas:pc1"}],
                        }
                    ),
                    encoding="utf-8",
                )

        fake_rtslib = SimpleNamespace(
            root=SimpleNamespace(default_save_file=str(savecfg)),
            RTSRoot=FakeRoot,
        )
        zfs_lvs = {
            "pc1": nc.LvInfo("zpool_games", "pc1", "Vwi-a-z---", "zpool_games/lv_game_master@gen_0", backend="zfs", volmode="dev"),
        }
        statuses = {
            "pc1": cs.CloneServingStatus(
                clone_lv="pc1",
                vg="zpool_games",
                backend="lio",
                state="IDLE",
                targets=("iqn.2026-01.lan.nas:pc1/tpg1",),
                served=True,
                lv_exists=True,
                lv_active=True,
                serving_known=True,
            ),
        }

        with (
            patch.object(cs.nc, "get_lvs_info", return_value=zfs_lvs),
            patch.object(cs, "get_clone_serving_statuses", return_value=statuses),
        ):
            st_before = cs.get_iscsi_boot_persistence_status(
                "zpool_games",
                ("pc1",),
                backend="zfs",
                systemd_dir=sd,
                state_dir=state_dir,
                saveconfig_path=savecfg,
                configfs_root=cfgfs,
                rtslib_mod=fake_rtslib,
                zpool_cache_path=zcache,
                mdstat_path=mdstat,
                use_systemctl=False,
            )
            self.assertFalse(st_before["ready"])
            self.assertFalse(st_before["zfs_import_enabled"])
            self.assertFalse(st_before["zfs_mdadm_order_ready"])

            res = cs.ensure_iscsi_boot_persistence(
                "zpool_games",
                ("pc1",),
                backend="zfs",
                systemd_dir=sd,
                state_dir=state_dir,
                saveconfig_path=savecfg,
                configfs_root=cfgfs,
                rtslib_mod=fake_rtslib,
                zpool_cache_path=zcache,
                mdstat_path=mdstat,
                use_systemctl=False,
                logger=self.logger,
            )

        self.assertTrue(res["ok"])
        self.assertTrue(res["ready"])
        self.assertEqual(res["service_unit"], "target.service")
        self.assertTrue(res["zfs_import_enabled"])
        self.assertTrue(res["zfs_mdadm_order_ready"])
        self.assertTrue((sd / "target.service.d" / cs.LIO_BOOT_DROPIN_FILENAME).is_file())
        self.assertTrue((sd / "zfs-import-cache.service.d" / "10-nas-after-mdadm.conf").is_file())
        self.assertTrue((sd / "multi-user.target.wants" / "zfs-import-cache.service").exists())


if __name__ == "__main__":
    unittest.main()
