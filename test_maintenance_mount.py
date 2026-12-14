#!/usr/bin/env python3
"""Unit tests for maintenance_mount.py."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clone_serving as cs
import maintenance_mount as mm
import nas_common as nc


class _Logger:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def log(self, message: str) -> None:
        self.lines.append(message)


def _lv_info(vg: str, lv: str, attr: str = "-wi-a-----") -> nc.LvInfo:
    return nc.LvInfo(vg=vg, lv=lv, attr=attr)


class MaintenanceMountTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.logger = _Logger()
        self.cfg = mm.MaintenanceConfig(
            vg="vg_raid0",
            master_lv="lv_game_master",
            clones=("lv_game_pc1", "lv_game_pc2"),
            master_mount_dir=self.base / "master",
            clone_mount_root=self.base / "clones",
            state_dir=self.base / "state",
            lock_file=self.base / "updater.lock",
        )

    def test_resolve_target_and_mount_dirs(self) -> None:
        self.assertEqual(
            mm.resolve_target("master", self.cfg), ("lv_game_master", "master")
        )
        self.assertEqual(
            mm.resolve_target("lv_game_master", self.cfg),
            ("lv_game_master", "master"),
        )
        self.assertEqual(
            mm.resolve_target("lv_game_pc1", self.cfg), ("lv_game_pc1", "clone")
        )
        self.assertEqual(
            mm.target_mount_dir("lv_game_pc1", self.cfg),
            self.base / "clones" / "game_pc1",
        )
        with self.assertRaises(mm.MaintenanceMountError):
            mm.resolve_target("lv_game_pc9", self.cfg)
        with self.assertRaises(mm.MaintenanceMountError):
            mm.resolve_target("../escape", self.cfg)

    def test_mount_master_writes_state_and_unmount_restores_exports(self) -> None:
        state = {
            "version": 1,
            "target": "master",
            "kind": "master",
            "vg": "vg_raid0",
            "lv": "lv_game_master",
            "mount_dir": str(self.base / "master"),
            "device": "/dev/mapper/vg_raid0-lv_game_master1",
            "mapper_mode": "kpartx",
            "loop_dev": None,
            "read_only": False,
            "phase": "mounted",
            "mounted_at": 123.0,
            "lio": [{"name": "master_so", "plugin": "block"}],
            "tgt": [],
        }

        with (
            mock.patch.object(
                mm.nc, "get_lv_info", return_value=_lv_info("vg_raid0", "lv_game_master")
            ),
            mock.patch.object(mm.nc, "get_incus_vm_state", return_value="STOPPED"),
            mock.patch.object(mm.nc, "find_mounted_children", return_value=[]),
            mock.patch.object(mm.nc, "is_mountpoint", side_effect=[False, True, True, False]),
            mock.patch.object(
                mm,
                "_detach_exports",
                return_value=([{"name": "master_so"}], []),
            ) as detach,
            mock.patch.object(
                mm,
                "_expose_ntfs_device",
                return_value=("/dev/mapper/vg_raid0-lv_game_master1", "kpartx", None),
            ),
            mock.patch.object(mm, "_prepare_mount_dir"),
            mock.patch.object(mm, "_mount_ntfs") as mount,
            mock.patch.object(
                mm, "_atomic_write_json", wraps=mm._atomic_write_json
            ) as write_json,
            mock.patch.object(mm, "_summary", return_value={"mounted": False}),
        ):
            result = mm.mount_target("master", self.cfg, self.logger)
        self.assertTrue(result["changed"])
        detach.assert_called_once()
        mount.assert_called_once()
        self.assertEqual(write_json.call_count, 3)
        state_path = self.cfg.state_dir / "master.json"
        self.assertTrue(state_path.is_file())
        stored = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(stored["phase"], "mounted")
        self.assertEqual(stored["mapper_mode"], "kpartx")

        with (
            mock.patch.object(
                mm.nc, "get_lv_info", return_value=_lv_info("vg_raid0", "lv_game_master")
            ),
            mock.patch.object(mm.nc, "is_mountpoint", side_effect=[True, True, False]),
            mock.patch.object(mm, "_umount") as umount,
            mock.patch.object(mm, "_detach_mapped_device") as detach_dev,
            mock.patch.object(mm, "_restore_exports") as restore,
            mock.patch.object(mm, "_summary", return_value={"mounted": False}),
        ):
            out = mm.unmount_target("master", self.cfg, self.logger)
        self.assertTrue(out["changed"])
        umount.assert_called_once()
        detach_dev.assert_called_once()
        restore.assert_called_once()
        self.assertFalse(state_path.exists())

    def test_export_restore_metadata_persisted_before_detach(self) -> None:
        state_path = self.cfg.state_dir / "master.json"
        observed: list[bool] = []

        def fake_detach(_cfg, _lv, _logger, on_before_mutation=None):
            if on_before_mutation is not None:
                on_before_mutation(
                    [{"name": "master_so", "plugin": "block"}],
                    [{"tid": 1, "lun": 0, "backing_store": "/dev/vg/lv"}],
                )
            # Simulate a crash immediately after persisting restore metadata.
            observed.append(state_path.is_file())
            raise RuntimeError("power loss")

        with (
            mock.patch.object(
                mm.nc, "get_lv_info", return_value=_lv_info("vg_raid0", "lv_game_master")
            ),
            mock.patch.object(mm.nc, "get_incus_vm_state", return_value="STOPPED"),
            mock.patch.object(mm.nc, "find_mounted_children", return_value=[]),
            mock.patch.object(mm.nc, "is_mountpoint", return_value=False),
            mock.patch.object(mm, "_detach_exports", side_effect=fake_detach),
            mock.patch.object(mm, "_restore_exports") as restore,
        ):
            with self.assertRaises(RuntimeError):
                mm.mount_target("master", self.cfg, self.logger)

        self.assertEqual(observed, [True])
        restore.assert_called_once()
        self.assertFalse(state_path.exists())

    def test_mount_clone_refuses_active_session(self) -> None:
        active = cs.CloneServingStatus(
            clone_lv="lv_game_pc1",
            vg="vg_raid0",
            state="ACTIVE",
            active_sessions=("iqn.1991-05.com.microsoft:pc1",),
            lv_exists=True,
        )
        with (
            mock.patch.object(
                mm.nc, "get_lv_info", return_value=_lv_info("vg_raid0", "lv_game_pc1")
            ),
            mock.patch.object(
                mm.cs, "get_clone_serving_statuses", return_value={"lv_game_pc1": active}
            ),
        ):
            with self.assertRaises(mm.MaintenanceMountError) as ctx:
                mm.mount_target("lv_game_pc1", self.cfg, self.logger)
        self.assertIn("active client session", str(ctx.exception))

    def test_mount_master_refuses_running_vm(self) -> None:
        with (
            mock.patch.object(
                mm.nc, "get_lv_info", return_value=_lv_info("vg_raid0", "lv_game_master")
            ),
            mock.patch.object(mm.nc, "get_incus_vm_state", return_value="RUNNING"),
        ):
            with self.assertRaises(mm.MaintenanceMountError) as ctx:
                mm.mount_target("master", self.cfg, self.logger)
        self.assertIn("stop it before mounting", str(ctx.exception))

    def test_unmount_without_state_is_noop(self) -> None:
        with mock.patch.object(mm.nc, "is_mountpoint", return_value=False):
            result = mm.unmount_target("master", self.cfg, self.logger)
        self.assertFalse(result["changed"])
        self.assertIn("not maintenance-mounted", result["message"])

    def test_unmount_refuses_unknown_external_mount(self) -> None:
        with mock.patch.object(mm.nc, "is_mountpoint", return_value=True):
            with self.assertRaises(mm.MaintenanceMountError):
                mm.unmount_target("master", self.cfg, self.logger)

    def test_state_helpers_and_status(self) -> None:
        state_dir = self.cfg.state_dir
        state_dir.mkdir(parents=True)
        (state_dir / "lv_game_pc1.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "target": "lv_game_pc1",
                    "kind": "clone",
                    "vg": "vg_raid0",
                    "lv": "lv_game_pc1",
                    "mount_dir": str(self.base / "clones" / "game_pc1"),
                    "phase": "mounted",
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(mm.nc, "is_mountpoint", return_value=True):
            status = mm.get_status("lv_game_pc1", self.cfg)
        self.assertTrue(status["managed"])
        self.assertTrue(status["mounted"])
        self.assertEqual(status["target"], "lv_game_pc1")
        self.assertTrue(mm.is_managed("lv_game_pc1", "vg_raid0", state_dir))
        self.assertFalse(mm.is_managed("lv_game_pc1", "other_vg", state_dir))
        self.assertEqual(
            mm.managed_targets("vg_raid0", self.cfg.clones, state_dir), ["lv_game_pc1"]
        )

    def test_busy_lock_raises(self) -> None:
        holder = nc.ExclusiveLock(self.cfg.lock_file)
        self.assertTrue(holder.acquire())
        try:
            with self.assertRaises(mm.MaintenanceMountBusy):
                mm.mount_target("master", self.cfg, self.logger)
        finally:
            holder.release()

    def test_cli_parses_target_and_rejects_bad_clone_list(self) -> None:
        parser = mm.build_arg_parser()
        args = parser.parse_args(
            [
                "--state-dir",
                "/tmp/x",
                "mount",
                "--target",
                "master",
            ]
        )
        cfg = mm._config_from_args(args)
        self.assertEqual(cfg.state_dir, Path("/tmp/x"))
        with self.assertRaises(mm.MaintenanceMountError):
            mm._config_from_args(
                parser.parse_args(
                    ["--clones", "../escape", "status"]
                )
            )

    def test_mount_ntfs_prealloc_and_custom_master_lv_is_managed(self) -> None:
        fake_uag = type(
            "FakeUag",
            (),
            {"detect_ntfs_driver": staticmethod(lambda: ("ntfs3", "iocharset=utf8,noatime"))},
        )()
        rw_cmds: list[list[str]] = []
        ro_cmds: list[list[str]] = []

        def record_mount(cmds_out: list[list[str]]):
            def _fn(cmd: list[str], env=None, timeout=None):
                cmds_out.append(list(cmd))
                return type("CP", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            return _fn

        rw_cfg = mm.MaintenanceConfig(
            vg="vg_raid0",
            master_lv="lv_game_master",
            clones=("lv_game_pc1",),
            master_mount_dir=self.base / "m_rw",
            clone_mount_root=self.base / "c_rw",
            state_dir=self.base / "s_rw",
            lock_file=self.base / "rw.lock",
            read_only=False,
        )
        with (
            mock.patch.object(mm, "_import_update_all_games", return_value=fake_uag),
            mock.patch.object(mm.nc, "lookup_user_info", return_value=(1000, 1000, "/home/u")),
            mock.patch.object(mm.nc, "run_capture", side_effect=record_mount(rw_cmds)),
        ):
            mm._mount_ntfs(rw_cfg, "/dev/loop0p1", self.base / "m_rw", self.logger)
        self.assertIn("prealloc", rw_cmds[0][rw_cmds[0].index("-o") + 1].split(","))

        ro_cfg = mm.MaintenanceConfig(
            vg="vg_raid0",
            master_lv="lv_game_master",
            clones=("lv_game_pc1",),
            master_mount_dir=self.base / "m_ro",
            clone_mount_root=self.base / "c_ro",
            state_dir=self.base / "s_ro",
            lock_file=self.base / "ro.lock",
            read_only=True,
        )
        with (
            mock.patch.object(mm, "_import_update_all_games", return_value=fake_uag),
            mock.patch.object(mm.nc, "lookup_user_info", return_value=(1000, 1000, "/home/u")),
            mock.patch.object(mm.nc, "run_capture", side_effect=record_mount(ro_cmds)),
        ):
            mm._mount_ntfs(ro_cfg, "/dev/loop0p1", self.base / "m_ro", self.logger)
        self.assertNotIn("prealloc", ro_cmds[0][ro_cmds[0].index("-o") + 1].split(","))

        custom_state = self.base / "custom_state"
        custom_state.mkdir(parents=True)
        (custom_state / "master.json").write_text(
            json.dumps({"version": 1, "target": "master", "vg": "vg_raid0", "lv": "lv_custom"}),
            encoding="utf-8",
        )
        self.assertTrue(
            mm.is_managed("lv_custom", "vg_raid0", custom_state, master_lv="lv_custom")
        )
        self.assertFalse(
            mm.is_managed("lv_custom", "vg_raid0", custom_state, master_lv="lv_other")
        )


if __name__ == "__main__":
    unittest.main()
