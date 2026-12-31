#!/usr/bin/env python3
"""Unit tests for watch_clones.py and install_watcher.sh."""

from __future__ import annotations

import os
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import merge_clone_changes as mcc
import nas_common as nc
import watch_clones as wc


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class WatcherStateMachineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "clone-state"
        self.maintenance_state_dir = Path(self.tmp.name) / "maintenance-state"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_cfg(self, clones=("lv_game_pc1", "lv_game_pc2"), debounce=5.0, retry=15.0):
        return wc.WatcherConfig(
            clones=clones,
            poll_interval=2.0,
            debounce_sec=debounce,
            lock_retry_sec=retry,
            clone_state_dir=self.state_dir,
            maintenance_state_dir=self.maintenance_state_dir,
            hold_seconds=1800.0,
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
        self.assertEqual(watcher.states["lv_game_pc1"].state, "IDLE")
        self.assertEqual(watcher.states["lv_game_pc2"].state, "IDLE")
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

    def test_fifteen_minute_disconnect_delay_and_duration_formatting(self):
        self.assertEqual(wc.format_duration_sec(5.0), "5.0s")
        self.assertEqual(wc.format_duration_sec(90.0), "90.0s (1m 30s)")
        self.assertEqual(wc.format_duration_sec(900.0), "900.0s (15m)")

        clock = FakeClock()
        cfg = self._make_cfg(clones=("lv_game_pc1",), debounce=900.0)
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        refreshes: list[str] = []
        logs: list[str] = []

        watcher = wc.CloneDisconnectWatcher(
            cfg,
            query_fn=lambda _c: dict(current),
            refresh_fn=lambda _c, lv: (refreshes.append(lv) or "OK"),
            clock_fn=clock,
            logger_fn=logs.append,
        )

        watcher.step()
        current["lv_game_pc1"] = []
        clock.advance(2.0)
        watcher.step()
        self.assertTrue(any("900.0s (15m)" in msg for msg in logs))

        # Still waiting at 14m 59s (899s elapsed)
        clock.advance(899.0)
        self.assertEqual(watcher.step(), [])
        self.assertEqual(refreshes, [])

        # Refresh fires once 15m (900s) has elapsed
        clock.advance(1.0)
        self.assertEqual(watcher.step(), [("lv_game_pc1", "OK")])
        self.assertEqual(refreshes, ["lv_game_pc1"])


    def test_protection_holds_clone_for_full_review_window(self) -> None:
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

        with mock.patch.object(mcc, "_now", clock):
            mcc.set_protection("lv_game_pc1", True, self.state_dir)
            watcher.step()
            self.assertEqual(watcher.states["lv_game_pc1"].state, "ACTIVE")

            current["lv_game_pc1"] = []
            clock.advance(2.0)
            self.assertEqual(watcher.step(), [])
            self.assertEqual(watcher.states["lv_game_pc1"].state, "HOLD_WAIT")
            self.assertEqual(refreshes, [])
            hold = mcc.get_hold("lv_game_pc1", self.state_dir)
            self.assertTrue(hold["active"])

            # The old 5s debounce must not refresh while the hold is active.
            clock.advance(cfg.debounce_sec + 60.0)
            self.assertEqual(watcher.step(), [])
            self.assertEqual(watcher.states["lv_game_pc1"].state, "HOLD_WAIT")
            self.assertEqual(refreshes, [])

            # 28 minutes after disconnect: still held.
            clock.advance(28 * 60.0)
            self.assertEqual(watcher.step(), [])
            self.assertEqual(refreshes, [])

            # Hold expires -> refresh exactly once.
            clock.advance(3 * 60.0)
            self.assertEqual(watcher.step(), [("lv_game_pc1", "OK")])
            self.assertEqual(refreshes, ["lv_game_pc1"])
            self.assertEqual(watcher.states["lv_game_pc1"].state, "IDLE")
            self.assertFalse(mcc.get_hold("lv_game_pc1", self.state_dir)["exists"])

    def test_scan_extension_restarts_review_window(self) -> None:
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

        with mock.patch.object(mcc, "_now", clock):
            mcc.set_protection("lv_game_pc1", True, self.state_dir)
            watcher.step()
            current["lv_game_pc1"] = []
            clock.advance(2.0)
            watcher.step()
            self.assertEqual(watcher.states["lv_game_pc1"].state, "HOLD_WAIT")

            # Simulate a scan 20 minutes in; it re-arms a full 30 minutes.
            clock.advance(20 * 60.0)
            mcc.extend_hold("lv_game_pc1", cfg.hold_seconds, base=self.state_dir)

            clock.advance(11 * 60.0)
            self.assertEqual(watcher.step(), [])
            self.assertEqual(refreshes, [])

            clock.advance(20 * 60.0)
            self.assertEqual(watcher.step(), [("lv_game_pc1", "OK")])
            self.assertEqual(refreshes, ["lv_game_pc1"])

    def test_lock_busy_retry_respects_hold_renewed_by_scan(self) -> None:
        clock = FakeClock()
        cfg = self._make_cfg(clones=("lv_game_pc1",), debounce=5.0, retry=15.0)
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        refreshes: list[str] = []
        busy_once = {"value": True}

        def refresh(_cfg, lv):
            refreshes.append(lv)
            if busy_once["value"]:
                busy_once["value"] = False
                return "LOCK_BUSY"
            return "OK"

        watcher = wc.CloneDisconnectWatcher(
            cfg,
            query_fn=lambda _c: dict(current),
            refresh_fn=refresh,
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )

        with mock.patch.object(mcc, "_now", clock):
            mcc.set_protection("lv_game_pc1", True, self.state_dir)
            watcher.step()
            current["lv_game_pc1"] = []
            clock.advance(2.0)
            watcher.step()
            self.assertEqual(watcher.states["lv_game_pc1"].state, "HOLD_WAIT")

            # Hold expires while a scan holds the shared lock.
            clock.advance(1800.0)
            self.assertEqual(watcher.step(), [("lv_game_pc1", "LOCK_BUSY")])
            self.assertEqual(watcher.states["lv_game_pc1"].state, "RETRY_WAIT")
            self.assertEqual(refreshes, ["lv_game_pc1"])

            # The scan completes and re-arms a full review window.
            mcc.extend_hold("lv_game_pc1", cfg.hold_seconds, base=self.state_dir)

            clock.advance(20.0)
            self.assertEqual(watcher.step(), [])
            self.assertEqual(watcher.states["lv_game_pc1"].state, "HOLD_WAIT")
            self.assertEqual(refreshes, ["lv_game_pc1"])

            # New hold expires -> refresh once.
            clock.advance(1800.0)
            self.assertEqual(watcher.step(), [("lv_game_pc1", "OK")])
            self.assertEqual(refreshes, ["lv_game_pc1", "lv_game_pc1"])

    def test_maintenance_mount_defers_refresh_without_clearing_hold(self) -> None:
        clock = FakeClock()
        cfg = self._make_cfg(clones=("lv_game_pc1",), debounce=5.0, retry=15.0)
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        refreshes: list[str] = []

        self.maintenance_state_dir.mkdir(parents=True)
        (self.maintenance_state_dir / "lv_game_pc1.json").write_text(
            json.dumps({"version": 1, "vg": "vg_raid0", "lv": "lv_game_pc1"}),
            encoding="utf-8",
        )

        watcher = wc.CloneDisconnectWatcher(
            cfg,
            query_fn=lambda _c: dict(current),
            refresh_fn=lambda _c, lv: (refreshes.append(lv) or "OK"),
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )

        with mock.patch.object(mcc, "_now", clock):
            watcher.step()
            current["lv_game_pc1"] = []
            mcc.ensure_hold("lv_game_pc1", 1800.0, base=self.state_dir)
            clock.advance(2.0)
            watcher.step()
            clock.advance(5.0)
            watcher.step()
        self.assertEqual(watcher.states["lv_game_pc1"].state, "RETRY_WAIT")
        self.assertEqual(refreshes, [])
        self.assertTrue(
            mcc.get_hold("lv_game_pc1", self.state_dir, now=clock.now)["active"]
        )

        # Unmounting clears the deferral; the next retry refreshes normally.
        (self.maintenance_state_dir / "lv_game_pc1.json").unlink()
        clock.advance(40.0)
        self.assertEqual(watcher.step(), [("lv_game_pc1", "OK")])
        self.assertEqual(refreshes, ["lv_game_pc1"])

    def test_master_maintenance_mount_defers_all_clone_refreshes(self) -> None:
        clock = FakeClock()
        cfg = self._make_cfg(clones=("lv_game_pc1",), debounce=5.0, retry=15.0)
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        refreshes: list[str] = []

        self.maintenance_state_dir.mkdir(parents=True)
        (self.maintenance_state_dir / "master.json").write_text(
            json.dumps({"version": 1, "vg": "vg_raid0", "lv": "lv_game_master"}),
            encoding="utf-8",
        )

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
        clock.advance(5.0)
        watcher.step()
        self.assertEqual(watcher.states["lv_game_pc1"].state, "RETRY_WAIT")
        self.assertEqual(refreshes, [])

    def test_disabling_protection_during_hold_refreshes_immediately(self) -> None:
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

        with mock.patch.object(mcc, "_now", clock):
            mcc.set_protection("lv_game_pc1", True, self.state_dir)
            watcher.step()
            current["lv_game_pc1"] = []
            clock.advance(2.0)
            watcher.step()
            self.assertEqual(watcher.states["lv_game_pc1"].state, "HOLD_WAIT")

            mcc.set_protection("lv_game_pc1", False, self.state_dir)
            clock.advance(2.0)
            self.assertEqual(watcher.step(), [("lv_game_pc1", "OK")])
            self.assertEqual(refreshes, ["lv_game_pc1"])

    def test_discard_clears_hold_so_watcher_refreshes(self) -> None:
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

        with mock.patch.object(mcc, "_now", clock):
            mcc.set_protection("lv_game_pc1", True, self.state_dir)
            watcher.step()
            current["lv_game_pc1"] = []
            clock.advance(2.0)
            watcher.step()
            self.assertEqual(watcher.states["lv_game_pc1"].state, "HOLD_WAIT")

            mcc.clear_hold("lv_game_pc1", self.state_dir)
            clock.advance(2.0)
            self.assertEqual(watcher.step(), [("lv_game_pc1", "OK")])
            self.assertEqual(refreshes, ["lv_game_pc1"])

    def test_reconnect_during_hold_cancels_hold_and_rearms_on_next_disconnect(self) -> None:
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

        with mock.patch.object(mcc, "_now", clock):
            mcc.set_protection("lv_game_pc1", True, self.state_dir)
            watcher.step()
            current["lv_game_pc1"] = []
            clock.advance(2.0)
            watcher.step()
            self.assertEqual(watcher.states["lv_game_pc1"].state, "HOLD_WAIT")

            current["lv_game_pc1"] = ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]
            clock.advance(5.0)
            watcher.step()
            self.assertEqual(watcher.states["lv_game_pc1"].state, "ACTIVE")
            self.assertFalse(mcc.get_hold("lv_game_pc1", self.state_dir)["exists"])

            current["lv_game_pc1"] = []
            clock.advance(2.0)
            watcher.step()
            self.assertEqual(watcher.states["lv_game_pc1"].state, "HOLD_WAIT")
            self.assertEqual(refreshes, [])

    def test_startup_with_persisted_hold_does_not_refresh_early(self) -> None:
        clock = FakeClock()
        cfg = self._make_cfg(clones=("lv_game_pc1",), debounce=5.0)
        refreshes: list[str] = []

        with mock.patch.object(mcc, "_now", clock):
            mcc.set_protection("lv_game_pc1", True, self.state_dir)
            mcc.ensure_hold("lv_game_pc1", cfg.hold_seconds, base=self.state_dir)

        watcher = wc.CloneDisconnectWatcher(
            cfg,
            query_fn=lambda _c: {"lv_game_pc1": []},
            refresh_fn=lambda _c, lv: (refreshes.append(lv) or "OK"),
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )

        with mock.patch.object(mcc, "_now", clock):
            watcher.step()
            self.assertEqual(watcher.states["lv_game_pc1"].state, "HOLD_WAIT")
            self.assertEqual(refreshes, [])

            clock.advance(29 * 60.0)
            watcher.step()
            self.assertEqual(refreshes, [])

            clock.advance(2 * 60.0)
            self.assertEqual(watcher.step(), [("lv_game_pc1", "OK")])
            self.assertEqual(refreshes, ["lv_game_pc1"])

    def test_protection_off_preserves_default_debounce_behavior(self) -> None:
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
        clock.advance(5.0)
        self.assertEqual(watcher.step(), [("lv_game_pc1", "OK")])
        self.assertEqual(refreshes, ["lv_game_pc1"])

    def test_default_monotonic_watcher_expires_wall_clock_hold(self) -> None:
        """
        Regression test: production CloneDisconnectWatcher uses default
        `clock_fn=time.monotonic` while `merge_clone_changes` stores Unix epoch
        `time.time()` timestamps. Ensure `HOLD_WAIT` actually expires on real
        wall-clock holds without patching `mcc._now`.
        """
        import time as _time

        cfg = wc.WatcherConfig(
            clones=("lv_game_pc1",),
            poll_interval=0.05,
            debounce_sec=0.01,
            lock_retry_sec=0.05,
            clone_state_dir=self.state_dir,
            maintenance_state_dir=self.maintenance_state_dir,
            hold_seconds=0.05,
        )
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        refreshes: list[str] = []
        mcc.set_protection("lv_game_pc1", True, self.state_dir)

        watcher = wc.CloneDisconnectWatcher(
            cfg,
            query_fn=lambda _c: dict(current),
            refresh_fn=lambda _c, lv: (refreshes.append(lv) or "OK"),
            logger_fn=lambda _m: None,
        )
        watcher.step()
        self.assertEqual(watcher.states["lv_game_pc1"].state, "ACTIVE")

        current["lv_game_pc1"] = []
        self.assertEqual(watcher.step(), [])
        self.assertEqual(watcher.states["lv_game_pc1"].state, "HOLD_WAIT")
        self.assertEqual(refreshes, [])

        _time.sleep(0.08)
        self.assertEqual(watcher.step(), [("lv_game_pc1", "OK")])
        self.assertEqual(refreshes, ["lv_game_pc1"])
        self.assertEqual(watcher.states["lv_game_pc1"].state, "IDLE")


class AutoMergeWatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "clone-state"
        self.maintenance_state_dir = Path(self.tmp.name) / "maintenance-state"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_cfg(self, debounce=5.0, retry=15.0):
        return wc.WatcherConfig(
            clones=("lv_game_pc1",),
            poll_interval=2.0,
            debounce_sec=debounce,
            lock_retry_sec=retry,
            clone_state_dir=self.state_dir,
            maintenance_state_dir=self.maintenance_state_dir,
            hold_seconds=1800.0,
        )

    def _disconnect(self, watcher, current, clock, *, protection=False, auto=True):
        with mock.patch.object(mcc, "_now", clock):
            mcc.set_protection("lv_game_pc1", protection, self.state_dir)
            mcc.set_auto_merge("lv_game_pc1", auto, self.state_dir)
            watcher.step()
            current["lv_game_pc1"] = []
            clock.advance(2.0)
            watcher.step()
            clock.advance(5.0)

    def test_auto_merge_runs_after_debounce_then_refreshes_when_review_off(self):
        clock = FakeClock()
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        merged: list[str] = []
        refreshes: list[str] = []
        watcher = wc.CloneDisconnectWatcher(
            self._make_cfg(),
            query_fn=lambda _c: dict(current),
            refresh_fn=lambda _c, lv: (refreshes.append(lv) or "OK"),
            auto_merge_fn=lambda _c, lv: (merged.append(lv) or "OK"),
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )
        self._disconnect(watcher, current, clock)
        self.assertEqual(
            watcher.step(),
            [("lv_game_pc1", "AUTO_MERGE_OK"), ("lv_game_pc1", "OK")],
        )
        self.assertEqual(merged, ["lv_game_pc1"])
        self.assertEqual(refreshes, ["lv_game_pc1"])
        self.assertEqual(watcher.states["lv_game_pc1"].state, "IDLE")

    def test_auto_merge_with_review_on_holds_instead_of_refreshing(self):
        clock = FakeClock()
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        merged: list[str] = []
        refreshes: list[str] = []
        watcher = wc.CloneDisconnectWatcher(
            self._make_cfg(),
            query_fn=lambda _c: dict(current),
            refresh_fn=lambda _c, lv: (refreshes.append(lv) or "OK"),
            auto_merge_fn=lambda _c, lv: (merged.append(lv) or "OK"),
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )
        self._disconnect(watcher, current, clock, protection=True)
        with mock.patch.object(mcc, "_now", clock):
            outcomes = watcher.step()
            self.assertEqual(outcomes, [("lv_game_pc1", "AUTO_MERGE_OK")])
            self.assertEqual(merged, ["lv_game_pc1"])
            self.assertEqual(refreshes, [])
            self.assertEqual(watcher.states["lv_game_pc1"].state, "HOLD_WAIT")
            self.assertTrue(mcc.get_hold("lv_game_pc1", self.state_dir)["active"])

            clock.advance(1801.0)
            self.assertEqual(watcher.step(), [("lv_game_pc1", "OK")])
            self.assertEqual(refreshes, ["lv_game_pc1"])

    def test_auto_merge_failure_is_retried_before_any_refresh(self):
        clock = FakeClock()
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        responses = iter(["FAILED", "OK"])
        merged: list[str] = []
        refreshes: list[str] = []
        watcher = wc.CloneDisconnectWatcher(
            self._make_cfg(),
            query_fn=lambda _c: dict(current),
            refresh_fn=lambda _c, lv: (refreshes.append(lv) or "OK"),
            auto_merge_fn=lambda _c, lv: (merged.append(lv) or next(responses)),
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )
        self._disconnect(watcher, current, clock)
        self.assertEqual(
            watcher.step(), [("lv_game_pc1", "AUTO_MERGE_FAILED")]
        )
        self.assertEqual(watcher.states["lv_game_pc1"].state, "RETRY_WAIT")
        self.assertEqual(refreshes, [])

        clock.advance(29.0)
        self.assertEqual(watcher.step(), [])
        self.assertEqual(refreshes, [])

        clock.advance(1.0)
        self.assertEqual(
            watcher.step(),
            [("lv_game_pc1", "AUTO_MERGE_OK"), ("lv_game_pc1", "OK")],
        )
        self.assertEqual(merged, ["lv_game_pc1", "lv_game_pc1"])
        self.assertEqual(refreshes, ["lv_game_pc1"])

    def test_auto_merge_failure_with_review_on_holds_for_review(self):
        clock = FakeClock()
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        refreshes: list[str] = []
        watcher = wc.CloneDisconnectWatcher(
            self._make_cfg(),
            query_fn=lambda _c: dict(current),
            refresh_fn=lambda _c, lv: (refreshes.append(lv) or "OK"),
            auto_merge_fn=lambda _c, lv: "FAILED",
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )
        self._disconnect(watcher, current, clock, protection=True)
        with mock.patch.object(mcc, "_now", clock):
            self.assertEqual(
                watcher.step(), [("lv_game_pc1", "AUTO_MERGE_FAILED")]
            )
            self.assertEqual(watcher.states["lv_game_pc1"].state, "HOLD_WAIT")
            self.assertTrue(mcc.get_hold("lv_game_pc1", self.state_dir)["active"])
            self.assertEqual(refreshes, [])

    def test_auto_merge_lock_busy_defers_then_retries(self):
        clock = FakeClock()
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        responses = iter(["LOCK_BUSY", "OK"])
        refreshes: list[str] = []
        watcher = wc.CloneDisconnectWatcher(
            self._make_cfg(retry=15.0),
            query_fn=lambda _c: dict(current),
            refresh_fn=lambda _c, lv: (refreshes.append(lv) or "OK"),
            auto_merge_fn=lambda _c, lv: next(responses),
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )
        self._disconnect(watcher, current, clock)
        self.assertEqual(
            watcher.step(), [("lv_game_pc1", "AUTO_MERGE_LOCK_BUSY")]
        )
        self.assertEqual(watcher.states["lv_game_pc1"].state, "RETRY_WAIT")
        self.assertEqual(refreshes, [])

        clock.advance(15.0)
        self.assertEqual(
            watcher.step(),
            [("lv_game_pc1", "AUTO_MERGE_OK"), ("lv_game_pc1", "OK")],
        )
        self.assertEqual(refreshes, ["lv_game_pc1"])

    def test_trigger_clone_auto_merge_respects_busy_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "updater.lock"
            holder = nc.ExclusiveLock(lock_path)
            self.assertTrue(holder.acquire())
            try:
                cfg = wc.WatcherConfig(lock_file=lock_path, clones=("lv_game_pc1",))
                with mock.patch.object(wc.subprocess, "run") as mock_run:
                    outcome = wc.trigger_clone_auto_merge(cfg, "lv_game_pc1")
                self.assertEqual(outcome, "LOCK_BUSY")
                mock_run.assert_not_called()
            finally:
                holder.release()

    def test_trigger_clone_auto_merge_invokes_auto_merge_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "updater.lock"
            cfg = wc.WatcherConfig(
                lock_file=lock_path,
                clones=("lv_game_pc1",),
                dry_run=True,
            )
            fake_proc = subprocess.CompletedProcess(args=[], returncode=0, stdout="OK", stderr="")
            with mock.patch.object(wc.subprocess, "run", return_value=fake_proc) as mock_run:
                outcome = wc.trigger_clone_auto_merge(cfg, "lv_game_pc1")
            self.assertEqual(outcome, "OK")
            called_cmd = mock_run.call_args.args[0]
            self.assertTrue(called_cmd[1].endswith("merge_clone_changes.py"))
            self.assertIn("auto-merge", called_cmd)
            self.assertIn("--clone", called_cmd)
            self.assertIn("--dry-run", called_cmd)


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
            holder = nc.ExclusiveLock(lock_path)
            self.assertTrue(holder.acquire())
            try:
                cfg = wc.WatcherConfig(lock_file=lock_path, clones=("lv_game_pc1",))
                with mock.patch.object(wc.subprocess, "run") as mock_run:
                    outcome = wc.trigger_clone_refresh(cfg, "lv_game_pc1")
                self.assertEqual(outcome, "LOCK_BUSY")
                mock_run.assert_not_called()
            finally:
                holder.release()

    def test_trigger_clone_refresh_invokes_refresh_clones_with_single_clone(self):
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
            self.assertTrue(called_cmd[1].endswith("refresh_clones.py"))
            self.assertFalse(any("update_all_games.py" in part for part in called_cmd))
            self.assertNotIn("--refresh-only", called_cmd)
            self.assertIn("--clones", called_cmd)
            clones_idx = called_cmd.index("--clones")
            self.assertEqual(called_cmd[clones_idx + 1], "lv_game_pc1")
            self.assertIn("--dry-run", called_cmd)

    def test_resolve_watcher_config_env_and_cli_precedence(self):
        parser = wc.build_arg_parser()

        # Default values
        args_default = parser.parse_args([])
        cfg_default = wc.resolve_watcher_config(args_default, env={})
        self.assertEqual(cfg_default.debounce_sec, 5.0)
        self.assertEqual(cfg_default.poll_interval, 2.0)
        self.assertEqual(cfg_default.lock_retry_sec, 15.0)
        self.assertEqual(cfg_default.clones, ("lv_game_pc1", "lv_game_pc2", "lv_game_pc3"))

        # Env overrides
        env = {
            "DISCONNECT_DELAY_SEC": "9.5",
            "POLL_INTERVAL_SEC": "1.5",
            "LOCK_RETRY_SEC": "20",
            "WATCH_CLONES": "lv_game_pc1, lv_game_pc3",
        }
        cfg_env = wc.resolve_watcher_config(args_default, env=env)
        self.assertEqual(cfg_env.debounce_sec, 9.5)
        self.assertEqual(cfg_env.poll_interval, 1.5)
        self.assertEqual(cfg_env.lock_retry_sec, 20.0)
        self.assertEqual(cfg_env.clones, ("lv_game_pc1", "lv_game_pc3"))

        # CLI --disconnect-delay & --debounce override env
        args_cli = parser.parse_args(["--disconnect-delay", "12", "--clones", "lv_game_pc2"])
        cfg_cli = wc.resolve_watcher_config(args_cli, env=env)
        self.assertEqual(cfg_cli.debounce_sec, 12.0)
        self.assertEqual(cfg_cli.clones, ("lv_game_pc2",))

        args_debounce = parser.parse_args(["--debounce", "3"])
        cfg_debounce = wc.resolve_watcher_config(args_debounce, env=env)
        self.assertEqual(cfg_debounce.debounce_sec, 3.0)

        with self.assertRaises(ValueError):
            wc.resolve_watcher_config(parser.parse_args(["--clones", "../escape"]), env=env)

    def test_install_watcher_print_flags_and_config_only_lifecycle(self):
        script = Path(__file__).resolve().parent / "install_watcher.sh"
        repo_dir = Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as env_tmp:
            dot_env = Path(env_tmp) / ".env"
            dot_env.write_text("NAS_RUN_AS_USER=nasuser\n", encoding="utf-8")
            base_env = {
                k: v
                for k, v in os.environ.items()
                if k
                not in {
                    "DISCONNECT_DELAY_SEC",
                    "DEBOUNCE_SEC",
                    "POLL_INTERVAL_SEC",
                    "POLL_INTERVAL",
                    "LOCK_RETRY_SEC",
                    "WATCH_CLONES",
                    "CONFIG_PATH",
                    "SERVICE_PATH",
                    "RUN_AS_USER",
                    "NAS_RUN_AS_USER",
                    "NAS_ENV_FILE",
                }
            }
            base_env["NAS_ENV_FILE"] = str(dot_env)

            res_help = subprocess.run(
                ["bash", str(script), "--help"],
                env=base_env,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertIn("--disconnect-delay", res_help.stdout)
            self.assertIn("DISCONNECT_DELAY_SEC", res_help.stdout)

            res = subprocess.run(
                ["bash", str(script), "--print"],
                env=base_env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertIn("[Unit]", res.stdout)
            self.assertIn("watch_clones.py --run-as nasuser", res.stdout)
            self.assertIn("DISCONNECT_DELAY_SEC=5", res.stdout)
            self.assertIn(f"EnvironmentFile=-{repo_dir}/.env", res.stdout)
            self.assertIn("EnvironmentFile=-/etc/default/nas-clone-watcher", res.stdout)
            self.assertIn("WantedBy=multi-user.target", res.stdout)

            res_custom = subprocess.run(
                [
                    "bash",
                    str(script),
                    "--print",
                    "--disconnect-delay",
                    "12",
                    "--clones",
                    "lv_game_pc1,lv_game_pc2",
                ],
                env=base_env,
                text=True,
                capture_output=True,
                check=True,
            )
            self.assertIn("DISCONNECT_DELAY_SEC=12", res_custom.stdout)
            self.assertIn("WATCH_CLONES=lv_game_pc1,lv_game_pc2", res_custom.stdout)

            res_bad = subprocess.run(
                ["bash", str(script), "--print", "--disconnect-delay", "-1"],
                env=base_env,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(res_bad.returncode, 0)
            self.assertIn("must be >= 0", res_bad.stderr)

            # --config-only create/preserve/update lifecycle with mocked active systemctl restart
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                cfg_path = tmp_path / "default" / "nas-clone-watcher"
                svc_path = tmp_path / "systemd" / "nas-clone-watcher.service"
                svc_path.parent.mkdir(parents=True)
                svc_path.write_text("EnvironmentFile=-\n", encoding="utf-8")

                bin_dir = tmp_path / "bin"
                bin_dir.mkdir()
                sys_log = tmp_path / "systemctl.log"
                fake_systemctl = bin_dir / "systemctl"
                fake_systemctl.write_text(
                    f"#!/usr/bin/env bash\n"
                    f"printf '%s\\n' \"$*\" >> {str(sys_log)!r}\n"
                    f"if [[ \"$1\" == \"is-active\" ]]; then exit 0; fi\n"
                    f"exit 0\n",
                    encoding="utf-8",
                )
                fake_systemctl.chmod(0o755)

                env = {
                    **base_env,
                    "CONFIG_PATH": str(cfg_path),
                    "SERVICE_PATH": str(svc_path),
                    "PATH": f"{bin_dir}:{base_env.get('PATH', '')}",
                }

                subprocess.run(
                    ["bash", str(script), "--config-only"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertIn("DISCONNECT_DELAY_SEC=5", cfg_path.read_text(encoding="utf-8"))

                cfg_path.write_text("# Keep me\nCUSTOM_FLAG=hello\nDISCONNECT_DELAY_SEC=5\n", encoding="utf-8")
                subprocess.run(
                    ["bash", str(script), "--config-only"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(
                    cfg_path.read_text(encoding="utf-8"),
                    "# Keep me\nCUSTOM_FLAG=hello\nDISCONNECT_DELAY_SEC=5\n",
                )

                res_upd = subprocess.run(
                    ["bash", str(script), "--config-only", "--disconnect-delay", "14"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                updated = cfg_path.read_text(encoding="utf-8")
                self.assertIn("CUSTOM_FLAG=hello", updated)
                self.assertIn("DISCONNECT_DELAY_SEC=14", updated)
                self.assertIn("Restarted nas-clone-watcher.service", res_upd.stdout)
                self.assertIn("restart nas-clone-watcher.service", sys_log.read_text(encoding="utf-8"))


class _WatcherChildProcessGroupTests(unittest.TestCase):
    def test_timeout_kills_child_process_group_and_grandchildren(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pid_file = Path(td) / "grandchild.pid"
            code = (
                "import pathlib, subprocess, sys, time\n"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                "pathlib.Path(sys.argv[1]).write_text(str(p.pid))\n"
                "time.sleep(60)\n"
            )
            with self.assertRaises(subprocess.TimeoutExpired):
                wc._run_watcher_child([sys.executable, "-c", code, str(pid_file)], timeout=1)
            self.assertTrue(pid_file.is_file())
            gpid = int(pid_file.read_text().strip())
            deadline = time.monotonic() + 3.0
            alive = True
            while time.monotonic() < deadline:
                try:
                    stat = Path(f"/proc/{gpid}/stat").read_text()
                    state = stat.rsplit(")", 1)[1].split()[0]
                    alive = state != "Z"
                except OSError:
                    alive = False
                if not alive:
                    break
                time.sleep(0.05)
            self.assertFalse(alive, f"grandchild process {gpid} survived watcher timeout")


class SmartAutoMergeFanoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "clone-state"
        self.maint_dir = Path(self.tmp.name) / "maint-state"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_auto_merge_refreshes_clean_idle_siblings_only(self) -> None:
        clock = FakeClock()
        cfg = wc.WatcherConfig(
            clones=("lv_game_pc1", "lv_game_pc2", "lv_game_pc3", "lv_game_pc4"),
            poll_interval=2.0,
            debounce_sec=5.0,
            lock_retry_sec=15.0,
            clone_state_dir=self.state_dir,
            maintenance_state_dir=self.maint_dir,
        )
        # Only pc1 has auto-merge enabled.
        mcc.set_auto_merge("lv_game_pc1", True, self.state_dir)
        # pc3 is IDLE and clean since last refresh (base_gen=0).
        mcc.record_clone_lineage("lv_game_pc3", base_gen=0, clone_lv_uuid="u-pc3", base=self.state_dir)
        # pc4 is IDLE but dirty (had writes / not clean).
        mcc.record_clone_lineage("lv_game_pc4", base_gen=0, clone_lv_uuid="u-pc4", base=self.state_dir)
        mcc.mark_clone_dirty("lv_game_pc4", self.state_dir)

        sessions = {
            "lv_game_pc1": ["iqn:pc1"],
            "lv_game_pc2": ["iqn:pc2"],
            "lv_game_pc3": [],
            "lv_game_pc4": [],
        }
        refreshed: list[str] = []

        def fake_auto_merge(_cfg, clone_lv: str) -> str:
            # Simulate a real merge bumping master_gen from 0 -> 1.
            mcc.bump_master_generation(
                self.state_dir,
                updated_by=clone_lv,
                scope_ids=("steam:wuthering waves:core",),
            )
            return "OK"

        def fake_refresh(_cfg, clone_lv: str) -> str:
            refreshed.append(clone_lv)
            return "OK"

        watcher = wc.CloneDisconnectWatcher(
            cfg,
            query_fn=lambda _c: dict(sessions),
            refresh_fn=fake_refresh,
            auto_merge_fn=fake_auto_merge,
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )

        # Initial poll: pc1 & pc2 ACTIVE, pc3 & pc4 IDLE.
        watcher.step()
        # pc1 disconnects.
        sessions["lv_game_pc1"] = []
        clock.advance(2.0)
        watcher.step()
        clock.advance(5.0)
        with mock.patch.object(
            mcc.nc,
            "get_lv_info",
            return_value=nc.LvInfo("vg_raid0", "lv_game_pc3", "Vwi-a-tz--", lv_uuid="u-pc3"),
        ):
            outcomes = watcher.step()

        self.assertIn(("lv_game_pc1", "AUTO_MERGE_OK"), outcomes)
        # pc1 refreshed + clean idle pc3 refreshed; ACTIVE pc2 and dirty pc4 untouched!
        self.assertEqual(refreshed, ["lv_game_pc1", "lv_game_pc3"])


class AiDisconnectTriageWatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name) / "clone-state"
        self.maint_dir = Path(self.tmp.name) / "maint-state"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_cfg(self, debounce: float = 5.0) -> wc.WatcherConfig:
        return wc.WatcherConfig(
            clones=("lv_game_pc1",),
            poll_interval=2.0,
            debounce_sec=debounce,
            lock_retry_sec=15.0,
            clone_state_dir=self.state_dir,
            maintenance_state_dir=self.maint_dir,
            hold_seconds=1800.0,
        )

    def test_advisory_disconnect_starts_ai_triage_immediately_then_refreshes_or_holds(self) -> None:
        import ai_advisor as aia

        aia.set_config({"mode": "advisory", "skip_when_vm_running": False}, self.state_dir)

        # Case 1: auto-merge OFF, protection OFF -> runs ai-triage right after debounce, then refreshes
        clock = FakeClock()
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        triage_calls: list[str] = []
        refreshes: list[str] = []
        watcher = wc.CloneDisconnectWatcher(
            self._make_cfg(),
            query_fn=lambda _c: dict(current),
            refresh_fn=lambda _c, lv: (refreshes.append(lv) or "OK"),
            ai_triage_fn=lambda _c, lv: (triage_calls.append(lv) or "OK"),
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )
        with mock.patch.object(aia, "check_vm_schedule_blocks_ai", return_value=None):
            watcher.step()
            current["lv_game_pc1"] = []
            clock.advance(2.0)
            watcher.step()
            self.assertEqual(watcher.states["lv_game_pc1"].state, "DISCONNECTING")
            clock.advance(5.0)
            watcher.step()
        self.assertEqual(triage_calls, ["lv_game_pc1"])
        self.assertEqual(refreshes, ["lv_game_pc1"])
        self.assertEqual(watcher.states["lv_game_pc1"].state, "IDLE")

        # Case 2: auto-merge OFF, protection ON -> runs ai-triage right after debounce, then holds (no refresh!)
        mcc.set_protection("lv_game_pc1", True, self.state_dir)
        clock2 = FakeClock()
        current2 = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        triage_calls2: list[str] = []
        refreshes2: list[str] = []
        watcher2 = wc.CloneDisconnectWatcher(
            self._make_cfg(),
            query_fn=lambda _c: dict(current2),
            refresh_fn=lambda _c, lv: (refreshes2.append(lv) or "OK"),
            ai_triage_fn=lambda _c, lv: (triage_calls2.append(lv) or "OK"),
            clock_fn=clock2,
            logger_fn=lambda _m: None,
        )
        with (
            mock.patch.object(mcc, "_now", clock2),
            mock.patch.object(aia, "check_vm_schedule_blocks_ai", return_value=None),
        ):
            watcher2.step()
            current2["lv_game_pc1"] = []
            clock2.advance(2.0)
            watcher2.step()
            clock2.advance(5.0)
            watcher2.step()
        self.assertEqual(triage_calls2, ["lv_game_pc1"])
        self.assertEqual(refreshes2, [])
        self.assertEqual(watcher2.states["lv_game_pc1"].state, "HOLD_WAIT")

    def test_disconnect_skips_ai_triage_when_vm_update_scheduled_within_30_min(self) -> None:
        import ai_advisor as aia

        aia.set_config({"mode": "on", "skip_when_vm_running": True}, self.state_dir)
        clock = FakeClock()
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        triage_calls: list[str] = []
        refreshes: list[str] = []
        logs: list[str] = []
        watcher = wc.CloneDisconnectWatcher(
            self._make_cfg(),
            query_fn=lambda _c: dict(current),
            refresh_fn=lambda _c, lv: (refreshes.append(lv) or "OK"),
            ai_triage_fn=lambda _c, lv: (triage_calls.append(lv) or "OK"),
            clock_fn=clock,
            logger_fn=logs.append,
        )
        with mock.patch.object(
            aia,
            "check_vm_schedule_blocks_ai",
            return_value="Skipped AI triage: VM update scheduled at 04:00 (in 15m, within 30m guard window).",
        ):
            watcher.step()
            current["lv_game_pc1"] = []
            clock.advance(2.0)
            watcher.step()
            clock.advance(5.0)
            watcher.step()

        self.assertEqual(triage_calls, [])
        self.assertEqual(refreshes, ["lv_game_pc1"])
        self.assertTrue(any("VM update scheduled at 04:00" in line for line in logs))

    def test_ai_triage_failure_retries_when_protection_off_and_holds_when_protection_on(self) -> None:
        import ai_advisor as aia

        aia.set_config({"mode": "advisory", "skip_when_vm_running": False}, self.state_dir)

        # Case 1: protection OFF -> FAILED retries ai_triage after >= 30s instead of refreshing
        clock = FakeClock()
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        triage_results = iter(["FAILED", "OK"])
        triage_calls: list[str] = []
        refreshes: list[str] = []
        watcher = wc.CloneDisconnectWatcher(
            self._make_cfg(),
            query_fn=lambda _c: dict(current),
            refresh_fn=lambda _c, lv: (refreshes.append(lv) or "OK"),
            ai_triage_fn=lambda _c, lv: (triage_calls.append(lv) or next(triage_results)),
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )
        with mock.patch.object(aia, "check_vm_schedule_blocks_ai", return_value=None):
            watcher.step()
            current["lv_game_pc1"] = []
            clock.advance(2.0)
            watcher.step()
            clock.advance(5.0)
            watcher.step()

            self.assertEqual(triage_calls, ["lv_game_pc1"])
            self.assertEqual(refreshes, [])
            self.assertEqual(watcher.states["lv_game_pc1"].state, "RETRY_WAIT")
            self.assertEqual(watcher.states["lv_game_pc1"].pending_action, "ai_triage")

            # Before 30s backoff expires, must not retry or refresh
            clock.advance(29.0)
            watcher.step()
            self.assertEqual(triage_calls, ["lv_game_pc1"])
            self.assertEqual(refreshes, [])

            # At 30s backoff, retries ai_triage -> OK -> refreshes cleanly
            clock.advance(1.0)
            watcher.step()
            self.assertEqual(triage_calls, ["lv_game_pc1", "lv_game_pc1"])
            self.assertEqual(refreshes, ["lv_game_pc1"])
            self.assertEqual(watcher.states["lv_game_pc1"].state, "IDLE")

        # Case 2: protection ON -> FAILED places clone in HOLD_WAIT and never refreshes
        mcc.set_protection("lv_game_pc1", True, self.state_dir)
        clock2 = FakeClock()
        current2 = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        refreshes2: list[str] = []
        watcher2 = wc.CloneDisconnectWatcher(
            self._make_cfg(),
            query_fn=lambda _c: dict(current2),
            refresh_fn=lambda _c, lv: (refreshes2.append(lv) or "OK"),
            ai_triage_fn=lambda _c, lv: "FAILED",
            clock_fn=clock2,
            logger_fn=lambda _m: None,
        )
        with (
            mock.patch.object(mcc, "_now", clock2),
            mock.patch.object(aia, "check_vm_schedule_blocks_ai", return_value=None),
        ):
            watcher2.step()
            current2["lv_game_pc1"] = []
            clock2.advance(2.0)
            watcher2.step()
            clock2.advance(5.0)
            watcher2.step()
            self.assertEqual(watcher2.states["lv_game_pc1"].state, "HOLD_WAIT")
            self.assertEqual(refreshes2, [])
            hold = mcc.get_hold("lv_game_pc1", self.state_dir, now=clock2())
            self.assertTrue(hold["active"])
            self.assertIn("AI triage failed", hold.get("reason") or "")

    def test_refresh_failed_enters_retry_wait_and_retries(self) -> None:
        clock = FakeClock()
        current = {"lv_game_pc1": ["iqn.pc1/tpg1 (dynamic:iqn.win1)"]}
        outcomes_seq = iter(["FAILED", "OK"])
        calls: list[str] = []

        def fake_refresh(_cfg, lv: str) -> str:
            calls.append(lv)
            return next(outcomes_seq)

        watcher = wc.CloneDisconnectWatcher(
            self._make_cfg(),
            query_fn=lambda _c: dict(current),
            refresh_fn=fake_refresh,
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )
        watcher.step()
        current["lv_game_pc1"] = []
        clock.advance(2.0)
        watcher.step()
        clock.advance(5.0)
        outcomes = watcher.step()

        self.assertEqual(outcomes, [("lv_game_pc1", "FAILED")])
        self.assertEqual(calls, ["lv_game_pc1"])
        st = watcher.states["lv_game_pc1"]
        self.assertEqual(st.state, "RETRY_WAIT")
        self.assertEqual(st.pending_action, "refresh")
        self.assertIsNotNone(st.next_retry_at)
        self.assertGreaterEqual(st.next_retry_at, clock() + 30.0)

        # Before 30s backoff expires, must not retry
        clock.advance(29.0)
        watcher.step()
        self.assertEqual(calls, ["lv_game_pc1"])

        # At 30s backoff, retries and succeeds -> IDLE
        clock.advance(1.0)
        outcomes2 = watcher.step()
        self.assertEqual(outcomes2, [("lv_game_pc1", "OK")])
        self.assertEqual(calls, ["lv_game_pc1", "lv_game_pc1"])
        self.assertEqual(watcher.states["lv_game_pc1"].state, wc.cs.CLONE_STATE_IDLE)


class WatcherZfsAndEnvWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "clone-state"
        self.maint_dir = self.root / "maint-state"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_dotenv_resolution_for_maintenance_dir_ai_mode_and_empty_clones_sentinel(self) -> None:
        env_file = self.root / ".env"
        custom_maint = self.root / "custom-maint"
        env_file.write_text(
            f"NAS_MAINTENANCE_STATE_DIR={custom_maint}\n"
            "NAS_AI_MODE=advisory\n"
            "NAS_STORAGE_BACKEND=zfs\n"
            "NAS_CLONES=none\n",
            encoding="utf-8",
        )
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in {
                "NAS_MAINTENANCE_STATE_DIR",
                "NAS_AI_MODE",
                "NAS_STORAGE_BACKEND",
                "NAS_CLONES",
                "WATCH_CLONES",
                "CLONES",
            }
        }
        clean_env["NAS_ENV_FILE"] = str(env_file)

        # Ensure fast paths resolve from .env even when helper modules are not loaded
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.dict(sys.modules, {"maintenance_mount": None, "ai_advisor": None}),
        ):
            self.assertEqual(wc._default_maintenance_state_dir(), custom_maint)
            self.assertTrue(wc._is_ai_active_fast(self.state_dir))
            parser = wc.build_arg_parser()
            cfg = wc.resolve_watcher_config(parser.parse_args([]))
            self.assertEqual(cfg.storage_backend, "zfs")
            self.assertEqual(cfg.clones, ())
            self.assertEqual(cfg.maintenance_state_dir, custom_maint)

            env_file.write_text("NAS_AI_MODE=off\n", encoding="utf-8")
            self.assertFalse(wc._is_ai_active_fast(self.state_dir))

    def test_storage_backend_flag_and_none_clones_sentinel_cli_env_precedence(self) -> None:
        parser = wc.build_arg_parser()
        cfg_cli_zfs = wc.resolve_watcher_config(
            parser.parse_args(["--storage-backend", "zfs", "--clones", " NONE "]),
            env={"NAS_STORAGE_BACKEND": "lvm"},
        )
        self.assertEqual(cfg_cli_zfs.storage_backend, "zfs")
        self.assertEqual(cfg_cli_zfs.clones, ())

        cfg_env_zfs = wc.resolve_watcher_config(
            parser.parse_args([]),
            env={"NAS_STORAGE_BACKEND": "zfs", "WATCH_CLONES": "none"},
        )
        self.assertEqual(cfg_env_zfs.storage_backend, "zfs")
        self.assertEqual(cfg_env_zfs.clones, ())

        for empty_val in ("", ",,,"):
            with self.subTest(empty_val=empty_val):
                with self.assertRaises(ValueError):
                    wc.resolve_watcher_config(
                        parser.parse_args(["--clones", empty_val]),
                        env={},
                    )

        # Zero-clone watcher idles cleanly without errors
        watcher = wc.CloneDisconnectWatcher(
            cfg_cli_zfs,
            query_fn=lambda _c: {},
            logger_fn=lambda _m: None,
        )
        self.assertEqual(watcher.states, {})
        self.assertEqual(watcher.step(), [])
        with mock.patch.object(wc.cs, "query_all_clone_sessions", return_value={}):
            self.assertEqual(wc.main(["--once", "--clones", "none"]), 0)

    def test_child_triggers_forward_storage_backend_and_maintenance_state_dir(self) -> None:
        lock_path = self.root / "updater.lock"
        cfg = wc.WatcherConfig(
            vg="zpool_games",
            clones=("lv_game_pc1",),
            lock_file=lock_path,
            clone_state_dir=self.state_dir,
            maintenance_state_dir=self.maint_dir,
            storage_backend="zfs",
            dry_run=True,
        )
        seen_cmds: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            seen_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")

        with mock.patch.object(wc.subprocess, "run", side_effect=fake_run):
            self.assertEqual(wc.trigger_clone_refresh(cfg, "lv_game_pc1"), "OK")
            self.assertEqual(wc.trigger_clone_auto_merge(cfg, "lv_game_pc1"), "OK")
            self.assertEqual(wc.trigger_clone_ai_triage(cfg, "lv_game_pc1"), "OK")

        refresh_cmd, merge_cmd, triage_cmd = seen_cmds
        for cmd in seen_cmds:
            idx = cmd.index("--storage-backend")
            self.assertEqual(cmd[idx + 1], "zfs")
            m_idx = cmd.index("--maintenance-state-dir")
            self.assertEqual(cmd[m_idx + 1], str(self.maint_dir))

        self.assertLess(merge_cmd.index("--storage-backend"), merge_cmd.index("auto-merge"))
        self.assertLess(merge_cmd.index("--maintenance-state-dir"), merge_cmd.index("auto-merge"))
        self.assertLess(triage_cmd.index("--storage-backend"), triage_cmd.index("ai-triage"))
        self.assertLess(triage_cmd.index("--maintenance-state-dir"), triage_cmd.index("ai-triage"))

    def test_query_all_clone_sessions_and_clean_sibling_refresh_forward_zfs_backend(self) -> None:
        cfg = wc.WatcherConfig(
            vg="zpool_games",
            clones=("lv_game_pc1", "lv_game_pc2"),
            clone_state_dir=self.state_dir,
            maintenance_state_dir=self.maint_dir,
            storage_backend="zfs",
        )
        with mock.patch.object(
            wc.cs, "query_all_clone_sessions", return_value={"lv_game_pc1": [], "lv_game_pc2": []}
        ) as q_mock:
            wc.query_all_clone_sessions(cfg)
        q_mock.assert_called_once_with("zpool_games", ("lv_game_pc1", "lv_game_pc2"), backend="zfs")

        # TypeError fallback when clone_serving.query_all_clone_sessions only accepts 2 args
        calls: list[tuple] = []

        def legacy_query(vg, clones):
            calls.append((vg, clones))
            return {c: [] for c in clones}

        with mock.patch.object(wc.cs, "query_all_clone_sessions", side_effect=legacy_query):
            self.assertEqual(
                wc.query_all_clone_sessions(cfg),
                {"lv_game_pc1": [], "lv_game_pc2": []},
            )
        self.assertEqual(calls, [("zpool_games", ("lv_game_pc1", "lv_game_pc2"))])

        # CloneDisconnectWatcher forwards backend to default query_all_clone_sessions and is_clone_clean_since_refresh
        clock = FakeClock()
        mcc.set_auto_merge("lv_game_pc1", True, self.state_dir)
        mcc.record_clone_lineage("lv_game_pc2", base_gen=0, clone_lv_uuid="z-u2", base=self.state_dir)
        session_seq = iter(
            [
                {"lv_game_pc1": ["iqn:pc1"], "lv_game_pc2": []},
                {"lv_game_pc1": [], "lv_game_pc2": []},
                {"lv_game_pc1": [], "lv_game_pc2": []},
            ]
        )

        def fake_cs_query(vg, clones, *, backend=None, **_kw):
            self.assertEqual(vg, "zpool_games")
            self.assertEqual(backend, "zfs")
            return next(session_seq)

        def fake_auto_merge(_cfg, lv: str) -> str:
            mcc.bump_master_generation(
                self.state_dir,
                updated_by=lv,
                scope_ids=("steam:wuthering waves:core",),
            )
            return "OK"

        refreshed: list[str] = []
        clean_backends: list[str | None] = []
        orig_clean = mcc.is_clone_clean_since_refresh

        def spy_clean(*args, **kwargs):
            clean_backends.append(kwargs.get("storage_backend"))
            return orig_clean(*args, **kwargs)

        watcher = wc.CloneDisconnectWatcher(
            cfg,
            refresh_fn=lambda _c, lv: (refreshed.append(lv) or "OK"),
            auto_merge_fn=fake_auto_merge,
            clock_fn=clock,
            logger_fn=lambda _m: None,
        )
        zfs_lv2 = nc.LvInfo("zpool_games", "lv_game_pc2", "Vwi-a-z---", lv_uuid="z-u2", backend="zfs")
        with (
            mock.patch.object(wc.cs, "query_all_clone_sessions", side_effect=fake_cs_query),
            mock.patch.object(mcc, "is_clone_clean_since_refresh", side_effect=spy_clean),
            mock.patch.object(mcc.nc, "get_lv_info", return_value=zfs_lv2) as get_lv_mock,
        ):
            watcher.step()
            clock.advance(2.0)
            watcher.step()
            clock.advance(cfg.debounce_sec)
            outcomes = watcher.step()

        self.assertIn(("lv_game_pc1", "AUTO_MERGE_OK"), outcomes)
        self.assertEqual(clean_backends, ["zfs"])
        get_lv_mock.assert_called_once_with("zpool_games", "lv_game_pc2", backend="zfs")
        self.assertEqual(refreshed, ["lv_game_pc1", "lv_game_pc2"])


if __name__ == "__main__":
    unittest.main()
