#!/usr/bin/env python3
"""Unit tests for watch_clones.py and install_watcher.sh."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import update_all_games as uag
import watch_clones as wc


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class WatcherStateMachineTests(unittest.TestCase):
    def _make_cfg(self, clones=("lv_game_pc1", "lv_game_pc2"), debounce=5.0, retry=15.0):
        return wc.WatcherConfig(
            clones=clones,
            poll_interval=2.0,
            debounce_sec=debounce,
            lock_retry_sec=retry,
        )

    def test_idle_at_startup_does_not_refresh(self):
        clock = FakeClock()
        cfg = self._make_cfg()
        refreshes: list[str] = []

        watcher = wc.CloneDisconnectWatcher(
            cfg,
            query_fn=lambda _c: {"lv_game_pc1": [], "lv_game_pc2": []},
            refresh_fn=lambda _c, lv: (refreshes.append(lv) or "OK"),
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )

        watcher.step()
        clock.advance(60.0)
        watcher.step()
        self.assertEqual(refreshes, [])

    def test_disconnect_triggers_refresh_after_debounce_for_that_clone_only(self):
        clock = FakeClock()
        cfg = self._make_cfg(debounce=5.0)
        current = {
            "lv_game_pc1": ["iqn.2026-01.lan.nas-host:game-pc1/tpg1 (dynamic:iqn.win1)"],
            "lv_game_pc2": ["iqn.2026-01.lan.nas-host:game-pc2/tpg1 (dynamic:iqn.win2)"],
        }
        refreshes: list[str] = []

        watcher = wc.CloneDisconnectWatcher(
            cfg,
            query_fn=lambda _c: dict(current),
            refresh_fn=lambda _c, lv: (refreshes.append(lv) or "OK"),
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )

        # Startup: both ACTIVE
        watcher.step()
        self.assertEqual(watcher.states["lv_game_pc1"].state, "ACTIVE")
        self.assertEqual(watcher.states["lv_game_pc2"].state, "ACTIVE")

        # pc1 disconnects (Windows restart)
        current["lv_game_pc1"] = []
        clock.advance(2.0)
        self.assertEqual(watcher.step(), [])
        self.assertEqual(watcher.states["lv_game_pc1"].state, "DISCONNECTING")
        self.assertEqual(refreshes, [])

        # Still inside debounce (3s elapsed < 5s)
        clock.advance(3.0)
        self.assertEqual(watcher.step(), [])
        self.assertEqual(refreshes, [])

        # Debounce reached (5s elapsed) -> refreshes pc1 only, pc2 stays ACTIVE
        clock.advance(2.0)
        outcomes = watcher.step()
        self.assertEqual(outcomes, [("lv_game_pc1", "OK")])
        self.assertEqual(refreshes, ["lv_game_pc1"])
        self.assertEqual(watcher.states["lv_game_pc1"].state, "IDLE")
        self.assertEqual(watcher.states["lv_game_pc2"].state, "ACTIVE")

        # Subsequent idle polls do not re-trigger
        clock.advance(30.0)
        self.assertEqual(watcher.step(), [])
        self.assertEqual(refreshes, ["lv_game_pc1"])

    def test_brief_reconnect_within_debounce_cancels_refresh(self):
        clock = FakeClock()
        cfg = self._make_cfg(clones=("lv_game_pc1",), debounce=5.0)
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        refreshes: list[str] = []

        watcher = wc.CloneDisconnectWatcher(
            cfg,
            query_fn=lambda _c: dict(current),
            refresh_fn=lambda _c, lv: (refreshes.append(lv) or "OK"),
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )

        watcher.step()
        current["lv_game_pc1"] = []
        clock.advance(2.0)
        watcher.step()
        self.assertEqual(watcher.states["lv_game_pc1"].state, "DISCONNECTING")

        # Reconnects after 2s (< 5s debounce)
        current["lv_game_pc1"] = ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]
        clock.advance(2.0)
        watcher.step()
        self.assertEqual(watcher.states["lv_game_pc1"].state, "ACTIVE")

        clock.advance(10.0)
        watcher.step()
        self.assertEqual(refreshes, [])

    def test_lock_busy_retries_until_free_or_cancelled_on_reconnect(self):
        clock = FakeClock()
        cfg = self._make_cfg(clones=("lv_game_pc1",), debounce=5.0, retry=15.0)
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        responses = iter(["LOCK_BUSY", "OK"])
        attempts: list[str] = []

        def fake_refresh(_c, lv):
            attempts.append(lv)
            return next(responses)

        watcher = wc.CloneDisconnectWatcher(
            cfg,
            query_fn=lambda _c: dict(current),
            refresh_fn=fake_refresh,
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )

        watcher.step()
        current["lv_game_pc1"] = []
        clock.advance(2.0)
        watcher.step()

        # Debounce expires -> first attempt gets LOCK_BUSY
        clock.advance(5.0)
        self.assertEqual(watcher.step(), [("lv_game_pc1", "LOCK_BUSY")])
        self.assertEqual(watcher.states["lv_game_pc1"].state, "RETRY_WAIT")

        # Before retry interval (10s < 15s) -> no retry yet
        clock.advance(10.0)
        self.assertEqual(watcher.step(), [])
        self.assertEqual(len(attempts), 1)

        # At 15s -> retry succeeds
        clock.advance(5.0)
        self.assertEqual(watcher.step(), [("lv_game_pc1", "OK")])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(watcher.states["lv_game_pc1"].state, "IDLE")

    def test_reconnect_during_retry_wait_cancels_retry(self):
        clock = FakeClock()
        cfg = self._make_cfg(clones=("lv_game_pc1",), debounce=5.0, retry=15.0)
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        attempts: list[str] = []

        watcher = wc.CloneDisconnectWatcher(
            cfg,
            query_fn=lambda _c: dict(current),
            refresh_fn=lambda _c, lv: (attempts.append(lv) or "LOCK_BUSY"),
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )

        watcher.step()
        current["lv_game_pc1"] = []
        clock.advance(2.0)
        watcher.step()
        clock.advance(5.0)
        watcher.step()
        self.assertEqual(watcher.states["lv_game_pc1"].state, "RETRY_WAIT")

        # Client reconnects before retry fires
        current["lv_game_pc1"] = ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]
        clock.advance(5.0)
        watcher.step()
        self.assertEqual(watcher.states["lv_game_pc1"].state, "ACTIVE")

        clock.advance(30.0)
        watcher.step()
        self.assertEqual(len(attempts), 1)


class SessionQueryAndLockTests(unittest.TestCase):
    def test_query_clone_sessions_lio_detects_active_tpg(self):
        with tempfile.TemporaryDirectory() as tmp:
            configfs = Path(tmp)
            tpg_dir = configfs / "iscsi" / "iqn.2026-01.lan.nas-host:game-pc1" / "tpgt_1"
            tpg_dir.mkdir(parents=True)
            (tpg_dir / "dynamic_sessions").write_text("iqn.1991-05.com.microsoft:pc1\n", encoding="utf-8")

            so1 = SimpleNamespace(plugin="block", name="game_pc1", udev_path="/dev/vg_raid0/lv_game_pc1")
            so2 = SimpleNamespace(plugin="block", name="game_pc2", udev_path="/dev/vg_raid0/lv_game_pc2")
            lun1 = SimpleNamespace(storage_object=so1)
            lun2 = SimpleNamespace(storage_object=so2)
            tpg1 = SimpleNamespace(tag=1, luns=[lun1], node_acls=[])
            tpg2 = SimpleNamespace(tag=1, luns=[lun2], node_acls=[])
            t1 = SimpleNamespace(wwn="iqn.2026-01.lan.nas-host:game-pc1", tpgs=[tpg1])
            t2 = SimpleNamespace(wwn="iqn.2026-01.lan.nas-host:game-pc2", tpgs=[tpg2])

            fake_rtslib = SimpleNamespace(
                RTSRoot=lambda: SimpleNamespace(storage_objects=[so1, so2], targets=[t1, t2])
            )

            sessions = wc.query_clone_sessions_lio(
                vg="vg_raid0",
                clones=("lv_game_pc1", "lv_game_pc2"),
                rtslib_mod=fake_rtslib,
                configfs_root=configfs,
            )
            self.assertIsNotNone(sessions)
            self.assertEqual(len(sessions["lv_game_pc1"]), 1)
            self.assertIn("dynamic:iqn.1991-05.com.microsoft:pc1", sessions["lv_game_pc1"][0])
            self.assertEqual(sessions["lv_game_pc2"], [])

    def test_trigger_clone_refresh_respects_busy_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "updater.lock"
            holder = uag.ExclusiveLock(lock_path)
            self.assertTrue(holder.acquire())
            try:
                cfg = wc.WatcherConfig(lock_file=lock_path, clones=("lv_game_pc1",))
                with mock.patch.object(wc.subprocess, "run") as mock_run:
                    outcome = wc.trigger_clone_refresh(cfg, "lv_game_pc1")
                self.assertEqual(outcome, "LOCK_BUSY")
                mock_run.assert_not_called()
            finally:
                holder.release()

    def test_trigger_clone_refresh_invokes_orchestrator_with_single_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "updater.lock"
            cfg = wc.WatcherConfig(
                lock_file=lock_path,
                clones=("lv_game_pc1", "lv_game_pc2"),
                dry_run=True,
            )
            fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout="OK", stderr="")
            with mock.patch.object(wc.subprocess, "run", return_value=fake_proc) as mock_run:
                outcome = wc.trigger_clone_refresh(cfg, "lv_game_pc1")
            self.assertEqual(outcome, "OK")
            called_cmd = mock_run.call_args.args[0]
            self.assertIn("--refresh-only", called_cmd)
            self.assertIn("--clones", called_cmd)
            clones_idx = called_cmd.index("--clones")
            self.assertEqual(called_cmd[clones_idx + 1], "lv_game_pc1")
            self.assertIn("--dry-run", called_cmd)

    def test_install_watcher_print_mode(self):
        script = Path(__file__).resolve().parent / "install_watcher.sh"
        res = subprocess.run(
            [str(script), "--print"],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("[Unit]", res.stdout)
        self.assertIn("watch_clones.py", res.stdout)
        self.assertIn("WantedBy=multi-user.target", res.stdout)


if __name__ == "__main__":
    unittest.main()
