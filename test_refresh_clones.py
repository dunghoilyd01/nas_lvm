#!/usr/bin/env python3
"""Unit tests for refresh_clones.py."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clone_serving as cs
import merge_clone_changes as mcc
import nas_common as nc
import refresh_clones as rc_mod
import test_clone_serving as tcs


def _cp(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


class _SilentLogger(nc.RunLogger):
    def __init__(self, tmp_dir: Path) -> None:
        super().__init__(tmp_dir, file_prefix="refresh")
        self.lines: list[str] = []

    def log(self, message: str) -> None:
        self.lines.append(str(message))


class TestRefreshClones(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.logger = _SilentLogger(self.tmp_path / "logs")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_recreate_thin_snapshot_normal_dry_run_and_open_abort(self) -> None:
        closed_clone = nc.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-a-tz--", "lv_game_master", "thinpool_game")
        cmds: list[list[str]] = []

        def fake_run(cmd: list[str], env=None, timeout=None):
            cmds.append(list(cmd))
            return _cp(0)

        with (
            patch.object(nc, "get_lv_info", return_value=closed_clone),
            patch.object(nc, "run_capture", side_effect=fake_run),
            patch.object(nc, "udev_settle"),
        ):
            rc_mod.recreate_thin_snapshot("vg_raid0", "lv_game_master", "lv_game_pc1", self.logger)

        self.assertIn(["lvremove", "-y", "vg_raid0/lv_game_pc1"], cmds)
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
            cmds,
        )

        # Dry-run logs commands without calling lvremove/lvcreate
        with (
            patch.object(nc, "get_lv_info", return_value=closed_clone),
            patch.object(nc, "run_capture") as mock_run,
        ):
            rc_mod.recreate_thin_snapshot(
                "vg_raid0", "lv_game_master", "lv_game_pc1", self.logger, dry_run=True
            )
        mock_run.assert_not_called()

        # Open clone aborts safely
        open_clone = nc.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-aotz--", "lv_game_master", "thinpool_game")
        with patch.object(nc, "get_lv_info", return_value=open_clone):
            with self.assertRaises(nc.SafetyAbortError):
                rc_mod.recreate_thin_snapshot("vg_raid0", "lv_game_master", "lv_game_pc1", self.logger)

    def test_refresh_all_clones_refreshes_idle_and_skips_connected(self) -> None:
        cfg = rc_mod.RefreshConfig(clones=("lv_game_pc1", "lv_game_pc2"), log_dir=self.tmp_path / "logs")
        cfgfs = self.tmp_path / "configfs"
        storage_objects: list[tcs.FakeBlockSO] = []
        targets: list[tcs.FakeTarget] = []

        so1 = tcs.FakeBlockSO("game_pc1", "/dev/vg_raid0/lv_game_pc1", wwn="wwn-1", registry=storage_objects)
        so2 = tcs.FakeBlockSO("game_pc2", "/dev/vg_raid0/lv_game_pc2", wwn="wwn-2", registry=storage_objects)
        t1 = tcs.FakeTarget("iqn.2026-01.lan.nas-host:game-pc1")
        t2 = tcs.FakeTarget("iqn.2026-01.lan.nas-host:game-pc2")
        tcs.FakeLUN(tcs.FakeTPG(t1, tag=1), so1, lun=0)
        tcs.FakeLUN(tcs.FakeTPG(t2, tag=1), so2, lun=0)
        targets.extend([t1, t2])

        (cfgfs / "iscsi" / t1.wwn / "tpgt_1").mkdir(parents=True)
        (cfgfs / "iscsi" / t2.wwn / "tpgt_1").mkdir(parents=True)
        (cfgfs / "iscsi" / t2.wwn / "tpgt_1" / "dynamic_sessions").write_text(
            "iqn.1991-05.com.microsoft:pc2\n", encoding="utf-8"
        )

        fake_rtslib = tcs.make_fake_rtslib(storage_objects, targets)
        closed_lv = nc.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-a-tz--", "lv_game_master", "thinpool_game")
        cmds: list[list[str]] = []

        def fake_run(cmd: list[str], env=None, timeout=None):
            cmds.append(list(cmd))
            return _cp(0)

        with (
            patch.object(cs, "verify_master_quiescent"),
            patch.object(cs, "_import_rtslib", return_value=fake_rtslib),
            patch.object(nc, "get_lv_info", return_value=closed_lv),
            patch.object(nc, "run_capture", side_effect=fake_run),
            patch.object(nc, "udev_settle"),
        ):
            results = rc_mod.refresh_all_clones(cfg, self.logger, configfs_root=cfgfs)

        self.assertEqual([r.status for r in results], ["OK", "SKIPPED"])
        self.assertIn(["lvremove", "-y", "vg_raid0/lv_game_pc1"], cmds)
        self.assertFalse(any("lv_game_pc2" in " ".join(c) for c in cmds))
        self.assertEqual(fake_rtslib.saved_count, 1)

    def test_refresh_single_clone_reports_restore_error(self) -> None:
        cfg = rc_mod.RefreshConfig(clones=("lv_game_pc1",))
        cfgfs = self.tmp_path / "configfs_err"
        storage_objects: list[tcs.FakeBlockSO] = []
        targets: list[tcs.FakeTarget] = []

        so1 = tcs.FakeBlockSO("game_pc1", "/dev/vg_raid0/lv_game_pc1", registry=storage_objects)
        t1 = tcs.FakeTarget("iqn.2026-01.lan.nas-host:game-pc1")
        tcs.FakeLUN(tcs.FakeTPG(t1, tag=1), so1, lun=0)
        targets.append(t1)
        (cfgfs / "iscsi" / t1.wwn / "tpgt_1").mkdir(parents=True)

        fake_rtslib = tcs.make_fake_rtslib(storage_objects, targets)
        closed_lv = nc.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-a-tz--", "lv_game_master", "thinpool_game")

        with (
            patch.object(nc, "get_lv_info", return_value=closed_lv),
            patch.object(nc, "run_capture", return_value=_cp(0)),
            patch.object(nc, "udev_settle"),
            patch.object(cs, "restore_lio_storage_object", side_effect=RuntimeError("boom")),
        ):
            res = rc_mod.refresh_single_clone(
                cfg,
                "lv_game_pc1",
                self.logger,
                rtslib_mod=fake_rtslib,
                configfs_root=cfgfs,
            )

        self.assertEqual(res.status, "FAILED")
        self.assertIn("LIO restore failed", res.detail)

    def test_run_refresh_aborts_when_tiny10_running_and_defers_master_lio_save(self) -> None:
        cfg = rc_mod.RefreshConfig(clones=("lv_game_pc1",), log_dir=self.tmp_path / "logs")
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 45.0, 20.0)

        with (
            patch.object(rc_mod.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="RUNNING"),
        ):
            rc = rc_mod.run_refresh(cfg, self.logger)
        self.assertEqual(rc, 1)
        self.assertTrue(any("RUNNING" in line for line in self.logger.lines))

        events: list[str] = []

        class FakeMasterIscsi:
            def __init__(self, _cfg, _logger) -> None:
                self.has_detached = True
                self.dry_run_would_detach = False

            def __enter__(self):
                events.append("master_detach")
                return self

            def mark_lio_save_needed(self) -> None:
                events.append("mark_lio_save_needed")

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                events.append("master_restore")

        def fake_refresh_all(_cfg, _logger, defer_lio_save=False, allow_dry_run_lio_open=False):
            events.append(f"refresh_all:defer={defer_lio_save}")
            return [nc.StepResult("lv_game_pc1", "OK", "ok")]

        with (
            patch.object(rc_mod.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(cs, "MasterIscsiQuiesce", FakeMasterIscsi),
            patch.object(rc_mod, "refresh_all_clones", side_effect=fake_refresh_all),
        ):
            rc_ok = rc_mod.run_refresh(cfg, self.logger)

        self.assertEqual(rc_ok, 0)
        self.assertEqual(
            events,
            [
                "master_detach",
                "refresh_all:defer=True",
                "mark_lio_save_needed",
                "master_restore",
            ],
        )

    def test_main_single_clone_and_lock_contention(self) -> None:
        lock_path = self.tmp_path / "updater.lock"
        log_dir = self.tmp_path / "logs"

        seen_cfgs: list[rc_mod.RefreshConfig] = []

        def fake_run(cfg: rc_mod.RefreshConfig, _logger: nc.RunLogger) -> int:
            seen_cfgs.append(cfg)
            return 0

        with patch.object(rc_mod, "run_refresh", side_effect=fake_run):
            rc = rc_mod.main(
                [
                    "--clones",
                    "lv_game_pc1",
                    "--lock-file",
                    str(lock_path),
                    "--log-dir",
                    str(log_dir),
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(seen_cfgs[0].clones, ("lv_game_pc1",))

        with patch.object(rc_mod, "run_refresh", side_effect=fake_run):
            rc_discard = rc_mod.main(
                [
                    "--clones",
                    "lv_game_pc1",
                    "--discard",
                    "--lock-file",
                    str(lock_path),
                    "--log-dir",
                    str(log_dir),
                ]
            )
        self.assertEqual(rc_discard, 0)
        self.assertTrue(seen_cfgs[1].discard)
        self.assertTrue(seen_cfgs[1].disconnect_clients)

        holder = nc.ExclusiveLock(lock_path)
        self.assertTrue(holder.acquire())
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_busy = rc_mod.main(
                    [
                        "--clones",
                        "lv_game_pc1",
                        "--lock-file",
                        str(lock_path),
                        "--log-dir",
                        str(log_dir),
                    ]
                )
            self.assertEqual(rc_busy, 0)
            self.assertIn("Skipping overlapping run", buf.getvalue())
        finally:
            holder.release()


    def test_refresh_all_clones_skips_active_hold_then_force_and_discard(self) -> None:
        state_dir = self.tmp_path / "clone-state"
        cfg = rc_mod.RefreshConfig(
            clones=("lv_game_pc1",),
            log_dir=self.tmp_path / "logs",
            clone_state_dir=state_dir,
        )
        mcc.set_hold("lv_game_pc1", 1800.0, base=state_dir)

        with (
            patch.object(cs, "verify_master_quiescent"),
            patch.object(cs, "_import_rtslib", return_value=object()),
        ):
            results = rc_mod.refresh_all_clones(cfg, self.logger)
        self.assertEqual([r.status for r in results], ["SKIPPED"])
        self.assertIn("Review hold active", results[0].detail)
        self.assertTrue(mcc.get_hold("lv_game_pc1", state_dir)["active"])

        # Explicit force refresh bypasses the hold and clears both the hold and
        # the now-obsolete change report afterwards.
        cfg.force = True
        mcc.save_report(
            "lv_game_pc1",
            {"scanned_at": 1.0, "files": [{"path": "Data/a.pak", "status": "eligible"}]},
            state_dir,
        )
        with (
            patch.object(cs, "verify_master_quiescent"),
            patch.object(cs, "_import_rtslib", return_value=object()),
            patch.object(
                rc_mod,
                "refresh_single_clone",
                return_value=nc.StepResult("lv_game_pc1", "OK", "refreshed"),
            ) as mock_refresh,
        ):
            results = rc_mod.refresh_all_clones(cfg, self.logger)
        self.assertEqual([r.status for r in results], ["OK"])
        mock_refresh.assert_called_once()
        self.assertFalse(mcc.get_hold("lv_game_pc1", state_dir)["exists"])
        self.assertIsNone(mcc.load_report("lv_game_pc1", state_dir))

        # --discard clears a hold even without --force.
        mcc.set_hold("lv_game_pc1", 1800.0, base=state_dir)
        cfg.force = False
        cfg.discard = True
        with (
            patch.object(cs, "verify_master_quiescent"),
            patch.object(cs, "_import_rtslib", return_value=object()),
            patch.object(
                rc_mod,
                "refresh_single_clone",
                return_value=nc.StepResult("lv_game_pc1", "OK", "refreshed"),
            ) as mock_discard_refresh,
        ):
            results = rc_mod.refresh_all_clones(cfg, self.logger)
        self.assertEqual([r.status for r in results], ["OK"])
        mock_discard_refresh.assert_called_once()
        self.assertFalse(mcc.get_hold("lv_game_pc1", state_dir)["exists"])

    def test_refresh_single_clone_disconnects_clients_then_reserves(self) -> None:
        cfg = rc_mod.RefreshConfig(
            clones=("lv_game_pc1",),
            log_dir=self.tmp_path / "logs",
            disconnect_clients=True,
            storage_backend="zfs",
        )
        events: list[str] = []
        disconnect_kwargs: list[dict] = []

        class FakeDisconnect:
            def __init__(self, *args, **kwargs) -> None:
                disconnect_kwargs.append(kwargs)

            def __enter__(self):
                events.append("disconnect-enter")
                return self

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                events.append("disconnect-exit")

        class FakeLease:
            skipped_reason = None
            backend = "lio"
            detail_label = "fake"
            restore_errors: list[str] = []

            def __init__(self, *args, **kwargs) -> None:
                pass

            def __enter__(self):
                events.append("lease-enter")
                return self

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                events.append("lease-exit")

        with (
            patch.object(cs, "CloneClientDisconnect", FakeDisconnect),
            patch.object(cs, "CloneServingQuiesce", FakeLease),
            patch.object(rc_mod, "recreate_thin_snapshot") as mock_snapshot,
        ):
            result = rc_mod.refresh_single_clone(
                cfg, "lv_game_pc1", self.logger, rtslib_mod=object()
            )

        self.assertEqual(result.status, "OK")
        mock_snapshot.assert_called_once()
        self.assertEqual(disconnect_kwargs[0].get("storage_backend"), "zfs")
        self.assertEqual(
            events,
            ["disconnect-enter", "lease-enter", "lease-exit", "disconnect-exit"],
        )

    def test_refresh_all_clones_skips_master_and_clone_maintenance_mounts(self) -> None:
        maintenance_dir = self.tmp_path / "maintenance"
        maintenance_dir.mkdir()
        cfg = rc_mod.RefreshConfig(
            clones=("lv_game_pc1", "lv_game_pc2"),
            log_dir=self.tmp_path / "logs",
            maintenance_state_dir=maintenance_dir,
        )

        # Master maintenance mount blocks the whole refresh without touching exports.
        (maintenance_dir / "master.json").write_text(
            json.dumps({"version": 1, "vg": "vg_raid0", "lv": "lv_game_master"}),
            encoding="utf-8",
        )
        with (
            patch.object(cs, "verify_master_quiescent") as verify_master,
            patch.object(rc_mod, "refresh_single_clone") as refresh_one,
        ):
            results = rc_mod.refresh_all_clones(cfg, self.logger)
        self.assertEqual([r.status for r in results], ["SKIPPED", "SKIPPED"])
        self.assertIn("Master maintenance mount active", results[0].detail)
        verify_master.assert_not_called()
        refresh_one.assert_not_called()

        # Only the mounted clone is skipped; other clones still refresh.
        (maintenance_dir / "master.json").unlink()
        (maintenance_dir / "lv_game_pc1.json").write_text(
            json.dumps({"version": 1, "vg": "vg_raid0", "lv": "lv_game_pc1"}),
            encoding="utf-8",
        )
        seen: list[str] = []

        def fake_refresh(_cfg, clone_lv, _logger, **_kwargs):
            seen.append(clone_lv)
            return nc.StepResult(clone_lv, "OK", "")

        with (
            patch.object(cs, "verify_master_quiescent"),
            patch.object(rc_mod, "refresh_single_clone", side_effect=fake_refresh),
        ):
            results = rc_mod.refresh_all_clones(cfg, self.logger)
        self.assertEqual([r.status for r in results], ["SKIPPED", "OK"])
        self.assertIn("Clone maintenance mount active", results[0].detail)
        self.assertEqual(seen, ["lv_game_pc2"])

    def test_refresh_all_clones_handles_none_maintenance_state_dir(self) -> None:
        from types import SimpleNamespace

        cfg = SimpleNamespace(
            vg="vg_raid0",
            master_lv="lv_game_master",
            clones=("lv_game_pc1",),
            clone_state_dir=self.tmp_path / "state",
            maintenance_state_dir=None,
        )
        with (
            patch.object(rc_mod.mm, "default_state_dir", return_value=self.tmp_path / "maint"),
            patch.object(rc_mod.mm, "is_managed", return_value=False),
            patch.object(cs, "verify_master_quiescent"),
            patch.object(rc_mod, "refresh_single_clone", return_value=nc.StepResult("lv_game_pc1", "OK", "")),
        ):
            results = rc_mod.refresh_all_clones(cfg, self.logger)
        self.assertEqual([r.status for r in results], ["OK"])

    def test_cli_parses_force_discard_and_disconnect_flags(self) -> None:
        parser = rc_mod.build_arg_parser()
        args = parser.parse_args(
            ["--force", "--discard", "--disconnect-clients", "--state-dir", "/tmp/x"]
        )
        self.assertTrue(args.force)
        self.assertTrue(args.discard)
        self.assertTrue(args.disconnect_clients)

        with patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            rc_mod.main(["--clones", "../escape"])

    def test_cli_allows_empty_clone_list(self) -> None:
        seen: list[rc_mod.RefreshConfig] = []

        def fake_run(cfg: rc_mod.RefreshConfig, _logger: nc.RunLogger) -> int:
            seen.append(cfg)
            return 0

        with patch.object(rc_mod, "run_refresh", side_effect=fake_run):
            rc = rc_mod.main(
                [
                    "--clones",
                    "",
                    "--lock-file",
                    str(self.tmp_path / "empty.lock"),
                    "--log-dir",
                    str(self.tmp_path / "logs"),
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(seen[0].clones, ())


if __name__ == "__main__":
    unittest.main()
