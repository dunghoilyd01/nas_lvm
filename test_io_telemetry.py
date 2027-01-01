#!/usr/bin/env python3
"""Unit tests for io_telemetry.py (per-client I/O, latency, shared cache, suggestions)."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

REPO_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO_DIR))

import io_telemetry as it  # noqa: E402


def _stat(reads=0, writes=0, sec_r=0, sec_w=0, read_ms=0, write_ms=0, inflight=0):
    return {
        "reads_completed": reads,
        "writes_completed": writes,
        "sectors_read": sec_r,
        "sectors_written": sec_w,
        "read_ms": read_ms,
        "write_ms": write_ms,
        "io_in_progress": inflight,
    }


def _device(name, kname, available=True):
    return {
        "clone_lv": name,
        "available": available,
        "kname": kname,
        "major_minor": "253:1",
        "identity": f"id-{kname}",
        "error": "" if available else "missing",
    }


class _Clock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class TestLatencyMetrics(unittest.TestCase):
    def test_average_latency_uses_completed_requests(self) -> None:
        prev = {"sda": _stat(reads=10, writes=5, sec_r=100, sec_w=50, read_ms=100, write_ms=100)}
        curr = {"sda": _stat(reads=110, writes=55, sec_r=2148, sec_w=1074, read_ms=510, write_ms=700)}
        rates = it.compute_clone_io_rates(prev, curr, 2.0)["sda"]
        self.assertAlmostEqual(rates["read_iops"], 50.0)
        self.assertAlmostEqual(rates["write_iops"], 25.0)
        self.assertAlmostEqual(rates["avg_read_latency_ms"], 410 / 100)
        self.assertAlmostEqual(rates["avg_write_latency_ms"], 600 / 50)
        self.assertAlmostEqual(rates["avg_total_latency_ms"], 6.733)

    def test_idle_device_latency_is_none_not_zero(self) -> None:
        prev = {"sda": _stat()}
        curr = {"sda": _stat()}
        rates = it.compute_clone_io_rates(prev, curr, 1.0)["sda"]
        self.assertIsNone(rates["avg_read_latency_ms"])
        self.assertIsNone(rates["avg_write_latency_ms"])
        self.assertIsNone(rates["avg_total_latency_ms"])


class TestSharedCache(unittest.TestCase):
    def test_zfs_arc_interval_deltas_and_demand_rate(self) -> None:
        first = it.collect_zfs_arc_snapshot(
            arc_provider=lambda: {
                "available": True,
                "hits": 100,
                "misses": 10,
                "demand_data_hits": 80,
                "demand_data_misses": 5,
                "l2_present": True,
                "l2_hits": 10,
                "l2_misses": 5,
                "l2_size_bytes": 1024,
            }
        )
        second = it.collect_zfs_arc_snapshot(
            arc_provider=lambda: {
                "available": True,
                "hits": 200,
                "misses": 40,
                "demand_data_hits": 160,
                "demand_data_misses": 25,
                "l2_present": True,
                "l2_hits": 30,
                "l2_misses": 15,
                "l2_size_bytes": 1024,
            }
        )
        payload = it.build_cache_payload(first, second, 5.0)
        self.assertTrue(payload["interval_ready"])
        self.assertEqual(payload["read_hits"], 100)
        self.assertEqual(payload["read_misses"], 30)
        self.assertAlmostEqual(payload["read_hit_percent"], 76.92)
        self.assertAlmostEqual(payload["demand_data_hit_percent"], 80.0)
        self.assertAlmostEqual(payload["l2_hit_percent"], 66.67)

    def test_lvm_dm_cache_cumulative_and_identity_reset(self) -> None:
        lvs = [
            {
                "vg_name": "vg_raid0",
                "lv_name": "thinpool_game",
                "role": "thin-pool",
                "cache": {
                    "type": "cache",
                    "mode": "writethrough",
                    "cache_lv": "cachepool",
                    "read_hits": 90,
                    "read_misses": 10,
                    "read_hit_percent": 90.0,
                    "write_hits": 5,
                    "write_misses": 5,
                    "write_hit_percent": 50.0,
                    "dirty_blocks": 0,
                    "used_percent": 99.0,
                },
            }
        ]
        snap = it.collect_lvm_cache_snapshot(vg="vg_raid0", preferred_lvs=("thinpool_game",), lvs_provider=lambda: lvs)
        self.assertEqual(snap["backend"], "lvm-dm-cache")
        self.assertTrue(snap["available"])
        payload = it.build_cache_payload(None, snap, 5.0)
        self.assertFalse(payload["interval_ready"])
        self.assertEqual(payload["read_hit_percent"], 90.0)  # falls back to cumulative
        other = dict(snap)
        other["identity"] = "lvm:different"
        self.assertIsNone(it._cache_delta(snap, other))

    def test_no_lvm_cache_returns_none_backend(self) -> None:
        snap = it.collect_lvm_cache_snapshot(vg="vg", lvs_provider=lambda: [])
        self.assertEqual(snap["backend"], "none")
        self.assertFalse(snap["available"])


class TestMonitor(unittest.TestCase):
    def _monitor(self, stats, devices, cache=None, clock=None):
        stats_src = iter(stats)
        devs = devices
        return it.CloneActivityMonitor(
            vg="vg_raid0",
            clones=tuple(devs.keys()),
            backend="lvm",
            stat_provider=lambda: next(stats_src),
            cache_provider=(lambda: cache) if cache else None,
            device_resolver=lambda vg, clones, backend: devs,
            clock=clock or _Clock(),
            cache_interval_sec=0,
        )

    def test_first_sample_is_baseline_and_never_subtracts_old_counters(self) -> None:
        devices = {"lv_game_pc1": _device("lv_game_pc1", "dm-7"), "lv_game_pc2": _device("lv_game_pc2", "dm-8")}
        stats = [
            {"dm-7": _stat(reads=1000, writes=500, sec_r=100000, sec_w=50000, read_ms=50000, write_ms=25000),
             "dm-8": _stat()},
            {"dm-7": _stat(reads=1010, writes=505, sec_r=100200, sec_w=50050, read_ms=50150, write_ms=25050, inflight=2),
             "dm-8": _stat(reads=10, sec_r=100)},
        ]
        mon = self._monitor(stats, devices)
        first = mon.sample()
        self.assertEqual(first["interval_sec"], 0.0)
        self.assertEqual(first["all_clients"]["total_iops"], 0.0)
        self.assertIsNone(first["clones"][0]["avg_total_latency_ms"])

        mon._clock = lambda: 1.0  # type: ignore[assignment]
        second = mon.sample()
        pc1 = second["clones"][0]
        self.assertAlmostEqual(pc1["read_iops"], 10.0)
        self.assertAlmostEqual(pc1["avg_total_latency_ms"], 200 / 15, places=3)
        self.assertEqual(pc1["queue_depth"], 2)
        pc2 = second["clones"][1]
        self.assertAlmostEqual(pc2["read_iops"], 10.0)
        self.assertAlmostEqual(pc2["avg_read_latency_ms"], 0.0)
        allc = second["all_clients"]
        self.assertAlmostEqual(allc["read_iops"], 20.0)
        self.assertAlmostEqual(allc["total_iops"], 25.0)
        # I/O-weighted across clients: (200ms + 0ms) / (15 + 10) ops.
        self.assertAlmostEqual(allc["avg_total_latency_ms"], 200 / 25, places=3)

    def test_identity_change_resets_baseline(self) -> None:
        devices = {"lv_game_pc1": _device("lv_game_pc1", "dm-7")}
        stats = [
            {"dm-7": _stat(reads=900, writes=0, sec_r=9000)},
            {"dm-7": _stat(reads=950, writes=0, sec_r=9500)},
            {"dm-7": _stat(reads=5, writes=0, sec_r=50)},
        ]
        mon = self._monitor(stats, devices)
        mon.sample()
        mon._clock = lambda: 1.0  # type: ignore[assignment]
        second = mon.sample()
        self.assertAlmostEqual(second["clones"][0]["read_iops"], 50.0)
        # Refresh recreated the LV: new dm name and identity.
        devices["lv_game_pc1"] = dict(_device("lv_game_pc1", "dm-9"), identity="id-new")
        mon._clock = lambda: 2.0  # type: ignore[assignment]
        third_stats = mon.sample()
        self.assertTrue(third_stats["clones"][0]["baseline_reset"])
        self.assertGreaterEqual(third_stats["clones"][0]["read_iops"], 0.0)
        self.assertEqual(third_stats["all_clients"]["total_iops"], 0.0)

    def test_unavailable_device_reports_error(self) -> None:
        devices = {"lv_game_pc1": _device("lv_game_pc1", "", available=False)}
        mon = self._monitor([{}, {}], devices)
        mon.sample()
        payload = mon.sample()
        rec = payload["clones"][0]
        self.assertFalse(rec["available"])
        self.assertTrue(rec["error"])
        self.assertEqual(payload["suggestions"], [])

    def test_rolling_average_spans_window(self) -> None:
        devices = {"lv_game_pc1": _device("lv_game_pc1", "dm-7")}
        stats = [
            {"dm-7": _stat(reads=0, sec_r=0)},
            {"dm-7": _stat(reads=10, sec_r=100)},
            {"dm-7": _stat(reads=20, sec_r=200)},
        ]
        clock = _Clock()
        mon = self._monitor(stats, devices, clock=clock)
        mon.sample()
        clock.now = 1.0
        mon.sample()
        clock.now = 2.0
        payload = mon.sample()
        avg = payload["clones"][0]["avg_1m"]
        self.assertIsNotNone(avg)
        self.assertAlmostEqual(avg["window_sec"], 2.0)
        self.assertAlmostEqual(avg["read_iops"], 10.0)
        self.assertAlmostEqual(payload["all_clients"]["avg_1m"]["read_iops"], 10.0)


class TestSuggestions(unittest.TestCase):
    def _record(self, name, iops=100.0, lat=40.0, available=True):
        return {
            "clone_lv": name,
            "available": available,
            "total_iops": iops,
            "read_iops": iops,
            "write_iops": 0.0,
            "avg_total_latency_ms": lat,
            "avg_read_latency_ms": lat,
            "avg_write_latency_ms": None,
            "avg_1m": None,
        }

    def test_low_arc_hit_with_latency_suggests_cache_review(self) -> None:
        cache = {
            "backend": "zfs-arc",
            "available": True,
            "read_hit_percent": 40.0,
            "l2_present": False,
        }
        allc = {"read_iops": 200.0, "write_iops": 0.0, "avg_read_latency_ms": 30.0, "avg_total_latency_ms": 30.0}
        out = it.build_suggestions([self._record("lv_game_pc1")], allc, cache)
        self.assertTrue(any(s["code"] == "zfs_low_cache_hit_no_l2" for s in out))

    def test_passthrough_cache_suggestion_is_info(self) -> None:
        cache = {"backend": "lvm-dm-cache", "available": True, "mode": "passthrough", "read_hit_percent": 95.0}
        allc = {"read_iops": 100.0, "write_iops": 0.0, "avg_read_latency_ms": 25.0, "avg_total_latency_ms": 25.0}
        out = it.build_suggestions([self._record("lv_game_pc1")], allc, cache)
        item = next(s for s in out if s["code"] == "lvm_cache_passthrough")
        self.assertEqual(item["severity"], "info")

    def test_no_suggestions_when_idle(self) -> None:
        cache = {"backend": "none", "available": False}
        allc = {"read_iops": 0.0, "write_iops": 0.0, "avg_read_latency_ms": None, "avg_total_latency_ms": None}
        self.assertEqual(it.build_suggestions([self._record("pc1", iops=0.0, lat=None)], allc, cache), [])

    def test_single_client_outlier(self) -> None:
        cache = {"backend": "lvm-dm-cache", "available": True, "mode": "writethrough", "read_hit_percent": 96.0}
        records = [self._record("pc1", lat=8.0), self._record("pc2", lat=60.0)]
        allc = {"read_iops": 200.0, "write_iops": 0.0, "avg_read_latency_ms": 20.0, "avg_total_latency_ms": 20.0}
        out = it.build_suggestions(records, allc, cache)
        self.assertTrue(any(s["code"] == "single_client_latency_outlier" for s in out))


class TestDeviceResolution(unittest.TestCase):
    def test_resolve_clone_device_reads_uevent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dev_root = root / "dev-block"
            (dev_root / "253:7").mkdir(parents=True)
            (dev_root / "253:7" / "uevent").write_text("MAJOR=253\nMINOR=7\nDEVNAME=dm-7\n", encoding="utf-8")
            devs = root / "devs"
            devs.mkdir()
            fake = devs / "dm-7"
            fake.write_text("", encoding="utf-8")

            class _Stat:
                st_rdev = (253 << 8) | 7
                st_ino = 1
                st_ctime_ns = 2

            res = it.resolve_clone_device(
                "vg",
                "lv_game_pc1",
                "lvm",
                dev_path_fn=lambda vg, lv, backend=None: str(fake),
                stat_fn=lambda p: _Stat() if str(p) == str(fake) else _Stat(),
                realpath_fn=lambda p: str(fake),
                sys_block_root=root / "sys-block",
                sys_dev_block_root=dev_root,
            )
            self.assertTrue(res["available"], res["error"])
            self.assertEqual(res["kname"], "dm-7")
            self.assertEqual(res["major_minor"], "253:7")
            self.assertTrue(res["identity"])

    def test_missing_device_is_unavailable(self) -> None:
        def _raise(_p):
            raise FileNotFoundError("nope")

        res = it.resolve_clone_device("vg", "lv_game_pc1", "lvm", stat_fn=_raise)
        self.assertFalse(res["available"])
        self.assertTrue(res["error"])


if __name__ == "__main__":
    unittest.main()
