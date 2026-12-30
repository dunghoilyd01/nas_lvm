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

    def test_find_mount_busy_processes_uses_fuser_ismountpoint_and_filters_protected(self) -> None:
        my_pid = mm.os.getpid()
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], timeout=None):
            calls.append(list(cmd))
            if cmd[0] == "fuser":
                return type("CP", (), {"returncode": 0, "stdout": f" 1 {my_pid} 4242 5353 \n", "stderr": ""})()
            if cmd[0] == "lsof":
                return type("CP", (), {"returncode": 0, "stdout": "5353\n6464\n", "stderr": ""})()
            return type("CP", (), {"returncode": 1, "stdout": "", "stderr": ""})()

        def fake_describe(pid: int):
            return {"pid": pid, "comm": f"proc{pid}", "cmdline": f"/usr/bin/proc{pid}", "user": "huynguyen"}

        with (
            mock.patch.object(mm.nc, "is_mountpoint", return_value=True),
            mock.patch.object(mm.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}" if name in ("fuser", "lsof") else None),
            mock.patch.object(mm.nc, "run_capture", side_effect=fake_run),
            mock.patch.object(mm, "_is_kernel_thread", return_value=False),
            mock.patch.object(mm, "_describe_pid", side_effect=fake_describe),
        ):
            procs = mm._find_mount_busy_processes(Path("/mnt/game_master"))

        self.assertEqual([p["pid"] for p in procs], [4242, 5353, 6464])
        self.assertIn(["fuser", "-M", "-m", "/mnt/game_master"], calls)
        self.assertIn(["lsof", "-n", "-P", "-t", "+f", "--", "/mnt/game_master"], calls)

        # Safety: never run fuser -m or lsof +f on an unmounted path!
        calls.clear()
        with (
            mock.patch.object(mm.nc, "is_mountpoint", return_value=False),
            mock.patch.object(mm.shutil, "which", return_value="/usr/bin/fuser"),
            mock.patch.object(mm.nc, "run_capture", side_effect=fake_run),
        ):
            procs_unmounted = mm._find_mount_busy_processes(Path("/mnt/game_master"))
        self.assertEqual(procs_unmounted, [])
        self.assertEqual(calls, [])

    def test_kill_mount_busy_processes_escalates_sigterm_to_sigkill(self) -> None:
        signals_sent: list[tuple[int, int]] = []
        alive_pids = {4242, 5353}

        def fake_kill(pid: int, sig: int) -> None:
            signals_sent.append((pid, sig))
            # PID 4242 exits cleanly on SIGTERM; PID 5353 ignores SIGTERM (like interactive bash) and dies on SIGKILL
            if pid == 4242 and sig == mm.signal.SIGTERM:
                alive_pids.discard(4242)
            elif pid == 5353 and sig == mm.signal.SIGKILL:
                alive_pids.discard(5353)

        def fake_find(_mount_dir: Path, *, device=None):
            result = []
            if 4242 in alive_pids:
                result.append({"pid": 4242, "comm": "rsync", "cmdline": "rsync -a", "user": "root"})
            if 5353 in alive_pids:
                result.append({"pid": 5353, "comm": "bash", "cmdline": "-bash", "user": "huynguyen"})
            return result

        with (
            mock.patch.object(mm, "_find_mount_busy_processes", side_effect=fake_find),
            mock.patch.object(mm.os, "kill", side_effect=fake_kill),
            mock.patch.object(mm, "_pid_is_alive", side_effect=lambda pid: pid in alive_pids),
            mock.patch.object(mm.time, "sleep"),
        ):
            killed = mm._kill_mount_busy_processes(
                Path("/mnt/game_master"),
                self.logger,
                sigterm_wait=0.05,
                sigkill_wait=0.05,
            )

        self.assertEqual([p["pid"] for p in killed], [4242, 5353])
        self.assertIn((4242, mm.signal.SIGTERM), signals_sent)
        self.assertIn((5353, mm.signal.SIGTERM), signals_sent)
        self.assertNotIn((4242, mm.signal.SIGKILL), signals_sent)
        self.assertIn((5353, mm.signal.SIGKILL), signals_sent)

    def test_umount_busy_raises_and_force_unmount_kills_and_succeeds(self) -> None:
        state_dir = self.cfg.state_dir
        state_dir.mkdir(parents=True)
        mount_dir = self.base / "clones" / "game_pc1"
        state_path = state_dir / "lv_game_pc1.json"
        state_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "target": "lv_game_pc1",
                    "kind": "clone",
                    "vg": "vg_raid0",
                    "lv": "lv_game_pc1",
                    "mount_dir": str(mount_dir),
                    "device": "/dev/mapper/vg_raid0-lv_game_pc1p1",
                    "mapper_mode": "kpartx",
                    "loop_dev": None,
                    "read_only": False,
                    "phase": "mounted",
                    "lio": [{"name": "pc1_so"}],
                    "tgt": [],
                }
            ),
            encoding="utf-8",
        )

        busy_proc = {"pid": 7777, "comm": "bash", "cmdline": "-bash", "user": "huynguyen"}
        fake_uag = type(
            "FakeUag",
            (),
            {
                "block_device_supports_discard": staticmethod(lambda _dev: False),
                "sync_filesystem_cmd": staticmethod(lambda _dir: None),
            },
        )()

        # 1) Normal unmount fails with MaintenanceUnmountBusy carrying busy_processes
        with (
            mock.patch.object(mm, "_import_update_all_games", return_value=fake_uag),
            mock.patch.object(mm.nc, "is_mountpoint", return_value=True),
            mock.patch.object(
                mm.nc,
                "run_capture",
                return_value=type("CP", (), {"returncode": 32, "stdout": "", "stderr": "umount: target is busy."})(),
            ),
            mock.patch.object(mm, "_find_mount_busy_processes", return_value=[busy_proc]),
            mock.patch.object(mm.time, "sleep"),
        ):
            with self.assertRaises(mm.MaintenanceUnmountBusy) as ctx:
                mm.unmount_target("lv_game_pc1", self.cfg, self.logger)
        self.assertIn("target is busy", str(ctx.exception))
        self.assertEqual(ctx.exception.mount_dir, str(mount_dir))
        self.assertEqual(ctx.exception.busy_processes, [busy_proc])
        self.assertTrue(state_path.is_file())

        # 2) Force unmount kills the busy process, unmounts cleanly, detaches, and restores exports
        killed_state = {"killed": False}

        def fake_kill_busy(_mnt, _logger, *, device=None):
            if not killed_state["killed"]:
                killed_state["killed"] = True
                return [busy_proc]
            return []

        def fake_umount_run(cmd: list[str], timeout=None):
            if cmd[0] == "umount" and killed_state["killed"]:
                return type("CP", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            return type("CP", (), {"returncode": 32, "stdout": "", "stderr": "umount: target is busy."})()

        with (
            mock.patch.object(mm, "_import_update_all_games", return_value=fake_uag),
            mock.patch.object(mm.nc, "is_mountpoint", side_effect=[True, True, False]),
            mock.patch.object(mm, "_kill_mount_busy_processes", side_effect=fake_kill_busy),
            mock.patch.object(mm.nc, "run_capture", side_effect=fake_umount_run),
            mock.patch.object(mm, "_detach_mapped_device") as detach_dev,
            mock.patch.object(mm.nc, "get_lv_info", return_value=_lv_info("vg_raid0", "lv_game_pc1")),
            mock.patch.object(mm, "_restore_exports") as restore,
            mock.patch.object(mm, "_summary", return_value={"mounted": False}),
        ):
            out = mm.unmount_target("lv_game_pc1", self.cfg, self.logger, force=True)

        self.assertTrue(out["changed"])
        self.assertTrue(out["forced"])
        self.assertEqual(out["killed_processes"], [busy_proc])
        self.assertIn("Force-unmounted", out["message"])
        self.assertIn("terminated 1 busy process(es)", out["message"])
        detach_dev.assert_called_once()
        restore.assert_called_once()
        self.assertFalse(state_path.exists())

    def test_cli_unmount_force_flag_and_busy_json_output(self) -> None:
        parser = mm.build_arg_parser()
        args = parser.parse_args(["unmount", "--target", "master", "--force"])
        self.assertTrue(args.force)

        busy_err = mm.MaintenanceUnmountBusy(
            "umount /mnt/game_master failed: target is busy",
            mount_dir="/mnt/game_master",
            busy_processes=[{"pid": 8888, "comm": "bash", "cmdline": "-bash", "user": "root"}],
        )
        import io
        buf = io.StringIO()
        with (
            mock.patch.object(mm, "unmount_target", side_effect=busy_err),
            mock.patch("sys.stdout", buf),
        ):
            rc = mm.main(["unmount", "--target", "master"])
        self.assertEqual(rc, 1)
        payload = json.loads(buf.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "MAINTENANCE_UNMOUNT_FAILED")
        self.assertTrue(payload["can_force_unmount"])
        self.assertEqual(payload["mount_dir"], "/mnt/game_master")
        self.assertEqual(len(payload["busy_processes"]), 1)

    def test_cli_storage_backend_flag_wired_to_config_and_get_lv_info(self) -> None:
        parser = mm.build_arg_parser()
        args = parser.parse_args(["--storage-backend", "zfs", "status"])
        cfg = mm._config_from_args(args)
        self.assertEqual(cfg.storage_backend, "zfs")

        with (
            mock.patch.object(mm.nc, "get_lv_info", return_value=_lv_info("zpool_games", "lv_game_pc1")) as get_info,
        ):
            mm._require_lv(cfg, "lv_game_pc1", "clone")
            mm._wait_for_lv_closed(cfg, "lv_game_pc1", self.logger, attempts=1)
        self.assertTrue(all(call.kwargs.get("backend") == "zfs" for call in get_info.call_args_list))

    def test_mount_target_rw_master_rolls_back_when_win_redirects_fails(self) -> None:
        cfg = self.cfg
        fake_wr = type("WR", (), {"swap_in_mounted": staticmethod(mock.MagicMock(side_effect=RuntimeError("junction failed")))})()
        with (
            mock.patch.object(mm, "_require_lv", return_value=_lv_info("vg_raid0", "lv_game_master")),
            mock.patch.object(mm, "_detach_exports", return_value=([], [])),
            mock.patch.object(mm, "_wait_for_lv_closed"),
            mock.patch.object(mm, "_expose_ntfs_device", return_value=("/dev/mapper/vg_raid0-lv_game_masterp1", "kpartx", None)),
            mock.patch.object(mm, "_prepare_mount_dir"),
            mock.patch.object(mm, "_mount_ntfs"),
            mock.patch.dict("sys.modules", {"win_redirects": fake_wr}),
            mock.patch.object(mm, "_umount") as umount_mock,
            mock.patch.object(mm, "_detach_mapped_device") as detach_mock,
            mock.patch.object(mm, "_restore_exports") as restore_mock,
        ):
            with self.assertRaisesRegex(RuntimeError, "junction failed"):
                mm.mount_target("master", cfg, self.logger)
        umount_mock.assert_called_once()
        detach_mock.assert_called_once()
        restore_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
