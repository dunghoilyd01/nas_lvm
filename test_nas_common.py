#!/usr/bin/env python3
"""Unit tests for nas_common.py."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nas_common as nc


class _SilentLogger(nc.RunLogger):
    def __init__(self, tmp_dir: Path, file_prefix: str = "update") -> None:
        super().__init__(tmp_dir, file_prefix=file_prefix)
        self.lines: list[str] = []

    def log(self, message: str) -> None:
        self.lines.append(str(message))


class TestNasCommon(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.logger = _SilentLogger(self.tmp_path / "logs")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_exclusive_lock_readonly_inode_and_is_lock_busy(self) -> None:
        ro_dir = self.tmp_path / "ro_lock_dir"
        ro_dir.mkdir()
        lock_file = ro_dir / "nas-game-updater.lock"
        lock_file.write_text("1234\n", encoding="utf-8")
        lock_file.chmod(0o444)
        ro_dir.chmod(0o555)

        lock1 = nc.ExclusiveLock(lock_file)
        lock2 = nc.ExclusiveLock(lock_file)
        try:
            self.assertFalse(nc.is_lock_busy(lock_file))
            self.assertTrue(lock1.acquire())
            self.assertEqual(lock1.active_path, lock_file)
            self.assertTrue(nc.is_lock_busy(lock_file))

            # Second contender must detect contention on the SAME inode
            self.assertFalse(lock2.acquire())
            self.assertEqual(lock2.active_path, lock_file)
        finally:
            lock2.release()
            lock1.release()
            ro_dir.chmod(0o755)
            lock_file.chmod(0o644)

    def test_run_logger_prefix_isolation(self) -> None:
        log_dir = self.tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "update-2026-01-01-000001.log").write_text("u1\n", encoding="utf-8")
        (log_dir / "update-2026-01-01-000002.log").write_text("u2\n", encoding="utf-8")
        (log_dir / "refresh-2026-01-01-000001.log").write_text("r1\n", encoding="utf-8")
        (log_dir / "refresh-2026-01-01-000002.log").write_text("r2\n", encoding="utf-8")

        refresh_logger = nc.RunLogger(log_dir, retention=2, file_prefix="refresh")
        refresh_logger.open()
        refresh_logger.close()

        update_logs = sorted(p.name for p in log_dir.glob("update-*.log"))
        refresh_logs = sorted(p.name for p in log_dir.glob("refresh-*.log"))
        self.assertEqual(
            update_logs,
            ["update-2026-01-01-000001.log", "update-2026-01-01-000002.log"],
        )
        self.assertEqual(len(refresh_logs), 2)

    def test_thinpool_headroom_guard(self) -> None:
        class Cfg:
            vg = "vg_raid0"
            thinpool_lv = "thinpool_game"
            max_pool_data_pct = 95.0
            max_pool_meta_pct = 95.0

        cfg = Cfg()
        healthy = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 47.99, 38.36)
        with patch.object(nc, "get_lv_info", return_value=healthy):
            self.assertIsNotNone(nc.check_thinpool_headroom(cfg, self.logger))

        full_data = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 96.5, 40.0)
        with patch.object(nc, "get_lv_info", return_value=full_data):
            with self.assertRaises(nc.SafetyAbortError):
                nc.check_thinpool_headroom(cfg, self.logger)

        full_meta = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 50.0, 95.1)
        with patch.object(nc, "get_lv_info", return_value=full_meta):
            with self.assertRaises(nc.SafetyAbortError):
                nc.check_thinpool_headroom(cfg, self.logger)

    def test_parse_bool_flag_and_parse_env_float(self) -> None:
        for val in ("1", "true", "TRUE", " yes ", "on", "enable", "ENABLED"):
            self.assertTrue(nc.parse_bool_flag(val), f"expected True for {val!r}")
        for val in ("0", "false", "FALSE", " no ", "off", "disable", "Disabled"):
            self.assertFalse(nc.parse_bool_flag(val), f"expected False for {val!r}")
        self.assertTrue(nc.parse_bool_flag(None, default=True))
        self.assertFalse(nc.parse_bool_flag("   ", default=False))
        with self.assertRaises(ValueError):
            nc.parse_bool_flag("maybe")

        self.assertEqual(nc.parse_env_float(("A", "B"), 5.0, {}), 5.0)
        self.assertEqual(nc.parse_env_float(("A", "B"), 5.0, {"A": " ", "B": "7.5"}), 7.5)
        self.assertEqual(nc.parse_env_float(("A", "B"), 5.0, {"A": "3", "B": "9"}), 3.0)
        with self.assertRaises(ValueError):
            nc.parse_env_float(("A",), 5.0, {"A": "nan"})
        with self.assertRaises(ValueError):
            nc.parse_env_float(("A",), 5.0, {"A": "not-a-number"})

    def test_parse_schedule_times_and_renderers(self) -> None:
        self.assertEqual(nc.parse_schedule_times("04:00,06:00,08:00"), ("04:00", "06:00", "08:00"))
        self.assertEqual(nc.parse_schedule_times("8, 4, 6, 4"), ("04:00", "06:00", "08:00"))
        self.assertEqual(
            nc.parse_schedule_times("12am, 4AM, 12pm, 6:30pm, 11:05 PM"),
            ("00:00", "04:00", "12:00", "18:30", "23:05"),
        )
        self.assertEqual(nc.parse_schedule_times("04:00,"), ("04:00",))

        for bad in ("", "   ", ",", "04:00,,06:00", "25:00", "04:60", "0AM", "13PM", "abc", "4:5"):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                nc.parse_schedule_times(bad)

        self.assertEqual(
            nc.format_systemd_on_calendar(("04:00", "06:00", "08:00")),
            ["*-*-* 04,06,08:00:00"],
        )
        self.assertEqual(
            nc.format_systemd_on_calendar(("04:00", "06:30", "08:00")),
            ["*-*-* 04,08:00:00", "*-*-* 06:30:00"],
        )
        self.assertEqual(
            nc.format_cron_schedules(("04:00", "06:00", "08:00")),
            ["0 4,6,8 * * *"],
        )
        self.assertEqual(
            nc.format_cron_schedules(("04:00", "06:30", "08:00")),
            ["0 4,8 * * *", "30 6 * * *"],
        )

    def test_cli_schedule_flags(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = nc.main(["--normalize-times", "8AM, 4, 6:30AM"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "04:00,06:30,08:00")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = nc.main(["--systemd-calendar", "4AM,6:30AM,8AM"])
        self.assertEqual(rc, 0)
        self.assertEqual(
            buf.getvalue().strip().splitlines(),
            ["*-*-* 04,08:00:00", "*-*-* 06:30:00"],
        )

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = nc.main(["--cron-schedules", "4AM,6:30AM,8AM"])
        self.assertEqual(rc, 0)
        self.assertEqual(
            buf.getvalue().strip().splitlines(),
            ["0 4,8 * * *", "30 6 * * *"],
        )

        err = io.StringIO()
        with redirect_stderr(err):
            rc_bad = nc.main(["--normalize-times", "13PM"])
        self.assertEqual(rc_bad, 2)
        self.assertIn("Invalid", err.getvalue())

    def test_parse_interval_minutes_and_renderers(self) -> None:
        self.assertEqual(nc.parse_interval_minutes(10), 10)
        self.assertEqual(nc.parse_interval_minutes("10"), 10)
        self.assertEqual(nc.parse_interval_minutes(" 15m "), 15)
        self.assertEqual(nc.parse_interval_minutes("30min"), 30)
        self.assertEqual(nc.parse_interval_minutes("1h"), 60)
        self.assertEqual(nc.parse_interval_minutes("2H"), 120)
        self.assertEqual(nc.parse_interval_minutes("24h"), 1440)

        for bad in ("", "  ", "0", "7", "45", "10s", "-5", "1.5h", "abc", True):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                nc.parse_interval_minutes(bad)

        self.assertEqual(nc.format_systemd_interval_calendar(5), "*-*-* *:00/05:00")
        self.assertEqual(nc.format_systemd_interval_calendar(10), "*-*-* *:00/10:00")
        self.assertEqual(nc.format_systemd_interval_calendar(60), "*-*-* 00/01:00:00")
        self.assertEqual(nc.format_systemd_interval_calendar(120), "*-*-* 00/02:00:00")
        self.assertEqual(nc.format_systemd_interval_calendar(1440), "*-*-* 00:00:00")

        self.assertEqual(nc.format_cron_interval(10), "*/10 * * * *")
        self.assertEqual(nc.format_cron_interval(60), "0 */1 * * *")
        self.assertEqual(nc.format_cron_interval(120), "0 */2 * * *")
        self.assertEqual(nc.format_cron_interval(1440), "0 0 * * *")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = nc.main(["--normalize-interval", "1h"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "60")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = nc.main(["--systemd-interval-calendar", "120"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "*-*-* 00/02:00:00")

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = nc.main(["--cron-interval", "10m"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), "*/10 * * * *")

        err = io.StringIO()
        with redirect_stderr(err):
            rc_bad = nc.main(["--normalize-interval", "7"])
        self.assertEqual(rc_bad, 2)
        self.assertIn("Allowed values", err.getvalue())

    def test_exclusive_lock_timeout_and_release(self) -> None:
        lock_file = self.tmp_path / "wait.lock"
        holder_fp = lock_file.open("a+")
        fcntl.flock(holder_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        try:
            lock_timeout = nc.ExclusiveLock(lock_file)
            self.assertFalse(lock_timeout.acquire(timeout=0.08, poll_interval=0.02))
            self.assertEqual(lock_timeout.active_path, lock_file)

            def release_soon() -> None:
                time.sleep(0.08)
                fcntl.flock(holder_fp.fileno(), fcntl.LOCK_UN)
                holder_fp.close()

            t = threading.Thread(target=release_soon, daemon=True)
            t.start()
            lock_waiter = nc.ExclusiveLock(lock_file)
            try:
                self.assertTrue(lock_waiter.acquire(timeout=1.0, poll_interval=0.02))
                self.assertEqual(lock_waiter.active_path, lock_file)
            finally:
                lock_waiter.release()
                t.join(timeout=1.0)
        finally:
            if not holder_fp.closed:
                try:
                    fcntl.flock(holder_fp.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                holder_fp.close()

    def test_dotenv_parsing_and_resolve_default_run_as(self) -> None:
        dot_env = self.tmp_path / ".env"
        dot_env.write_text(
            "# comment line\n"
            "\n"
            'NAS_RUN_AS_USER="nasuser"\n'
            "export STEAM_USER='steam_from_env'\n"
            "EMPTY_VAR=\n",
            encoding="utf-8",
        )
        parsed = nc.parse_env_file(dot_env)
        self.assertEqual(
            parsed,
            {
                "NAS_RUN_AS_USER": "nasuser",
                "STEAM_USER": "steam_from_env",
                "EMPTY_VAR": "",
            },
        )
        self.assertEqual(nc.parse_env_file(self.tmp_path / "missing.env"), {})

        # Precedence: os.environ > .env > default
        with patch.dict(
            os.environ,
            {"NAS_ENV_FILE": str(dot_env), "STEAM_USER": ""},
            clear=False,
        ):
            self.assertEqual(nc.resolve_env_value("STEAM_USER", "auto"), "steam_from_env")
            self.assertEqual(nc.resolve_env_value("UNSET_KEY", "fallback"), "fallback")

            os.environ["STEAM_USER"] = "process_user"
            self.assertEqual(nc.resolve_env_value("STEAM_USER", "auto"), "process_user")
            self.assertEqual(nc.resolve_default_run_as(preferred=""), "nasuser")

            os.environ["NAS_RUN_AS_USER"] = "env_override_user"
            self.assertEqual(nc.resolve_default_run_as(preferred=""), "env_override_user")

            # CLI flags read .env and env overrides consistently
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = nc.main(["--default-run-as"])
            self.assertEqual(rc, 0)
            self.assertEqual(buf.getvalue().strip(), "env_override_user")

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = nc.main(["--get-env", "STEAM_USER"])
            self.assertEqual(rc2, 0)
            self.assertEqual(buf2.getvalue().strip(), "process_user")

        # Disabling .env via NAS_ENV_FILE="" falls back to SUDO_USER / dir owner
        with patch.dict(os.environ, {"NAS_ENV_FILE": ""}, clear=False):
            os.environ.pop("NAS_RUN_AS_USER", None)
            os.environ.pop("RUN_AS_USER", None)
            os.environ["SUDO_USER"] = "root"
            with patch("nas_common.pwd.getpwuid", return_value=type("PW", (), {"pw_name": "dir_owner"})()):
                self.assertEqual(nc.resolve_default_run_as(preferred=""), "dir_owner")

        # load_dotenv respects override flag
        with patch.dict(os.environ, {"NAS_ENV_FILE": str(dot_env), "STEAM_USER": "keep_me"}, clear=False):
            nc.load_dotenv(override=False)
            self.assertEqual(os.environ["STEAM_USER"], "keep_me")
            nc.load_dotenv(override=True)
            self.assertEqual(os.environ["STEAM_USER"], "steam_from_env")

    def test_progress_tracker_atomic_io_and_line_parsing(self) -> None:
        custom_lock = self.tmp_path / "custom.lock"
        derived = nc.progress_file_for_lock(custom_lock)
        self.assertEqual(derived, self.tmp_path / "custom.lock.progress.json")

        tracker = nc.ProgressTracker(
            derived,
            action="install-steam",
            target_type="steam",
            target_id="4125930",
            target_name="Punishing: Gray Raven",
            unit="nas-game-manager-manual.service",
            min_write_interval_sec=0.05,
        )
        tracker.start("Starting Steam install...")
        self.assertEqual(os.stat(derived).st_mode & 0o777, 0o644)
        # SteamCMD indeterminate reconfiguring -> determinate download bytes
        tracker.feed_line("Update state (0x3) reconfiguring, progress: 0.00 (0 / 0)")
        self.assertIsNone(tracker.data["percent"])
        self.assertEqual(tracker.data["stage"], "reconfiguring")

        tracker.feed_line("Update state (0x61) downloading, progress: 42.50 (1024 / 2048)")
        self.assertEqual(tracker.data["stage"], "downloading")
        self.assertEqual(tracker.data["percent"], 42.5)
        self.assertEqual(tracker.data["bytes_done"], 1024)
        self.assertEqual(tracker.data["bytes_total"], 2048)

        # HoYo multi-package weighted percentage (package 2 of 2 at 50% -> 75.0%)
        tracker.feed_line("[HoYo] [PROGRESS] hoyo 2/2 pkg=ja-jp biz=nap_global name=Zenless Zone Zero")
        self.assertEqual(tracker.data["phase"], "hoyo")
        self.assertEqual(tracker.data["items_done"], 1)
        self.assertEqual(tracker.data["items_total"], 2)
        tracker.feed_line("[HoYo] Downloading 50.0% (1.0 GiB / 2.0 GiB)")
        self.assertEqual(tracker.data["percent"], 75.0)
        self.assertEqual(tracker.data["bytes_total"], 2 * 1024**3)

        # Timestamped HoYo lines (as emitted by hoyo_nas_updater.py -> manage_games.py)
        tracker.feed_line(
            "[2026-12-20 16:03:22] [PROGRESS] hoyo 1/2 pkg=game biz=hkrpg_global name=Honkai Star Rail"
        )
        self.assertEqual(tracker.data["phase"], "hoyo")
        self.assertEqual(tracker.data["target_id"], "hkrpg_global")
        self.assertEqual(tracker.data["target_name"], "Honkai Star Rail")
        self.assertEqual(tracker.data["items_done"], 0)
        self.assertEqual(tracker.data["items_total"], 2)
        self.assertEqual(tracker.data["percent"], 0.0)
        self.assertEqual(tracker.data["stage"], "downloading")

        # Tool prefix + timestamp + stage transitions (verifying -> downloading -> patching)
        tracker.feed_line("[HoYo] [2026-12-20 16:03:23] Verifying game: 40.0% (400.0 MiB / 1.00 GiB)")
        self.assertEqual(tracker.data["stage"], "verifying")
        self.assertEqual(tracker.data["percent"], 20.0)
        tracker.feed_line("[2026-12-20 16:03:24] Downloading game: 60.0% (600.0 MiB / 1.00 GiB)")
        self.assertEqual(tracker.data["stage"], "downloading")
        self.assertEqual(tracker.data["percent"], 30.0)
        tracker.feed_line("[2026-12-20 16:03:25] Patching game: 80.0% (800.0 MiB / 1.00 GiB)")
        self.assertEqual(tracker.data["stage"], "patching")
        self.assertEqual(tracker.data["percent"], 40.0)

        # Optional pkg= for batch HoYo uninstall lines
        uninst_tracker = nc.ProgressTracker(
            derived,
            action="uninstall-hoyo",
            target_type="hoyo",
            target_id="hk4e_global,nap_global",
            min_write_interval_sec=0.05,
        )
        uninst_tracker.feed_line(
            "[2026-12-20 16:04:00] [PROGRESS] hoyo 1/2 biz=hk4e_global name=Genshin Impact"
        )
        self.assertEqual(uninst_tracker.data["stage"], "uninstalling")
        self.assertEqual(uninst_tracker.data["message"], "Removing Genshin Impact (1/2)")
        self.assertEqual(uninst_tracker.data["percent"], 0.0)

        # Finish cancelled writes terminal metadata cleanly
        tracker.finish("cancelled", message="Stopped safely")
        loaded = nc.read_progress_file(derived)
        assert loaded is not None
        self.assertEqual(loaded["state"], "cancelled")
        self.assertFalse(loaded["cancellable"])
        self.assertEqual(loaded["message"], "Stopped safely")
        for key in (
            "net_rx_bps",
            "net_tx_bps",
            "disk_read_bps",
            "disk_write_bps",
            "net_rx_bytes",
            "net_tx_bytes",
            "disk_read_bytes",
            "disk_write_bytes",
        ):
            self.assertIn(key, loaded)

    def test_proc_throughput_parsers(self) -> None:
        net_sample = """Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo: 1000 1 0 0 0 0 0 0 1000 1 0 0 0 0 0 0
  eth0: 5000 5 0 0 0 0 0 0 2000 2 0 0 0 0 0 0
docker0: 999 9 0 0 0 0 0 0 999 9 0 0 0 0 0 0
   br0: 7000 7 0 0 0 0 0 0 7000 7 0 0 0 0 0 0
veth123: 1 1 0 0 0 0 0 0 1 1 0 0 0 0 0 0
 enp1s0: 300 3 0 0 0 0 0 0 400 4 0 0 0 0 0 0
"""
        self.assertEqual(nc.parse_proc_net_dev(net_sample), (5300, 2400))

        disk_sample = """
   8       0 sda 100 0 2000 0 50 0 4000 0 0 0 0 0 0 0
   8       1 sda1 100 0 2000 0 50 0 4000 0 0 0 0 0 0 0
 259       0 nvme0n1 10 0 100 0 20 0 200 0 0 0 0 0 0 0
 259       1 nvme0n1p1 10 0 100 0 20 0 200 0 0 0 0 0 0 0
   7       0 loop0 1 0 999 0 1 0 999 0 0 0 0 0 0 0
 253       0 dm-0 1 0 1000 0 1 0 1000 0 0 0 0 0 0 0
"""
        self.assertEqual(
            nc.parse_proc_diskstats(disk_sample),
            ((2000 + 100) * 512, (4000 + 200) * 512),
        )

    def test_progress_io_sampling_with_fake_proc_files(self) -> None:
        net_file = self.tmp_path / "net_dev"
        disk_file = self.tmp_path / "diskstats"
        net_file.write_text(
            " eth0: 1000 1 0 0 0 0 0 0 500 1 0 0 0 0 0 0\n",
            encoding="utf-8",
        )
        disk_file.write_text(
            "   8       0 sda 1 0 100 0 1 0 50 0 0 0 0 0 0 0\n",
            encoding="utf-8",
        )
        tracker = nc.ProgressTracker(
            None,
            action="install-steam",
            min_write_interval_sec=0.05,
        )
        orig_net = nc.read_network_counters
        orig_disk = nc.read_disk_counters
        with (
            patch.object(nc, "read_network_counters", side_effect=lambda: orig_net(net_file)),
            patch.object(nc, "read_disk_counters", side_effect=lambda: orig_disk(disk_file)),
        ):
            tracker._sample_io_locked()
            self.assertEqual(tracker.data["net_rx_bps"], 0)
            self.assertEqual(tracker.data["disk_write_bps"], 0)
            net_file.write_text(
                " eth0: 2500 2 0 0 0 0 0 0 900 2 0 0 0 0 0 0\n",
                encoding="utf-8",
            )
            disk_file.write_text(
                "   8       0 sda 1 0 300 0 1 0 250 0 0 0 0 0 0 0\n",
                encoding="utf-8",
            )
            with patch.object(nc.time, "monotonic", return_value=tracker._prev_net[0] + 2.0):
                tracker._sample_io_locked()
        self.assertGreater(tracker.data["net_rx_bps"], 0)
        self.assertGreater(tracker.data["disk_write_bps"], 0)
        self.assertEqual(tracker.data["net_rx_bytes"], 1500)
        self.assertEqual(tracker.data["disk_write_bytes"], 200 * 512)
        tracker.finish("completed", message="done")

    def test_get_lvs_info_batches_single_lvs_call_and_respects_patched_get_lv_info(self) -> None:
        import subprocess

        calls: list[list[str]] = []
        lvs_out = (
            "  thinpool_game|vg_raid0|twi-aotz--|||54.94|34.24\n"
            "  lv_game_master|vg_raid0|Vwi-a-tz--||thinpool_game|50.62|\n"
            "  lv_game_pc1|vg_raid0|Vwi-a-tz--|lv_game_master|thinpool_game|0.12|\n"
        )

        def fake_run(cmd: list[str], env=None, timeout=None):
            calls.append(list(cmd))
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=lvs_out, stderr="")

        with patch.object(nc, "run_capture", side_effect=fake_run):
            info_map = nc.get_lvs_info(
                "vg_raid0",
                ("thinpool_game", "lv_game_master", "lv_game_pc1", "lv_missing"),
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "lvs")
        self.assertEqual(info_map["thinpool_game"].data_percent, 54.94)  # type: ignore[union-attr]
        self.assertEqual(info_map["lv_game_master"].pool_lv, "thinpool_game")  # type: ignore[union-attr]
        self.assertEqual(info_map["lv_game_pc1"].origin, "lv_game_master")  # type: ignore[union-attr]
        self.assertIsNone(info_map["lv_missing"])

        # 9-column output including lv_uuid and thin_id parses cleanly too.
        lvs_v2 = (
            "  lv_game_master|vg_raid0|Vwi-a-tz--||thinpool_game|50.62||abc-uuid-1|1\n"
            "  lv_game_pc1|vg_raid0|Vwi-a-tz--|lv_game_master|thinpool_game|0.12||def-uuid-2|7\n"
        )
        parsed_v2 = nc._parse_lv_info_lines(lvs_v2)
        self.assertEqual(parsed_v2[("vg_raid0", "lv_game_master")].lv_uuid, "abc-uuid-1")
        self.assertEqual(parsed_v2[("vg_raid0", "lv_game_master")].thin_id, 1)
        self.assertEqual(parsed_v2[("vg_raid0", "lv_game_pc1")].thin_id, 7)

        # thin_delta XML parsing
        xml_zero = '<superblock><diff left="1" right="7"><same begin="0" length="100"/></diff></superblock>'
        xml_diff = (
            '<superblock><diff left="1" right="7">'
            '<same begin="0" length="100"/>'
            '<different begin="100" length="4"/>'
            '<right_only begin="200" length="2"/>'
            "</diff></superblock>"
        )
        self.assertEqual(nc.parse_thin_delta_changed_blocks(xml_zero), 0)
        self.assertEqual(nc.parse_thin_delta_changed_blocks(xml_diff), 6)
        self.assertIsNone(nc.parse_thin_delta_changed_blocks("not-xml"))

        # Patched get_lv_info must still be honored seamlessly.
        fake_lv = nc.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-a-tz--")
        with patch.object(nc, "get_lv_info", return_value=fake_lv) as mock_single:
            patched_map = nc.get_lvs_info("vg_raid0", ("lv_game_pc1", "lv_game_pc2"))
        self.assertEqual(mock_single.call_count, 2)
        self.assertIs(patched_map["lv_game_pc1"], fake_lv)
        self.assertIs(patched_map["lv_game_pc2"], fake_lv)

    def test_build_user_command_hides_sensitive_env_vars_via_runuser_whitelist(self) -> None:
        with (
            patch.object(nc.os, "geteuid", return_value=0),
            patch.object(nc, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
        ):
            wrapped, env = nc.build_user_command(
                ["python3", "update_steam_library.py"],
                "nasuser",
                extra_env={"STEAM_BETA_PASSWORD": "s3cr3t", "FOO": "bar"},
            )
        self.assertFalse(any("s3cr3t" in tok for tok in wrapped))
        self.assertEqual(wrapped[0], "runuser")
        self.assertIn("-w", wrapped)
        self.assertEqual(wrapped[wrapped.index("-w") + 1], "STEAM_BETA_PASSWORD")
        self.assertEqual(env["STEAM_BETA_PASSWORD"], "s3cr3t")
        self.assertIn("FOO=bar", wrapped)

    def test_install_queue_persistence_pruning_secrets_and_reset_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            lock_path = tmp_path / "nas.lock"
            q_path = nc.install_queue_file_for_lock(lock_path)
            self.assertEqual(q_path, tmp_path / "nas.lock.queue.json")

            # Add 25 finished items + 1 pending + 1 running -> prune keeps only newest MAX_QUEUE_HISTORY_ITEMS terminal
            def _seed(data: dict) -> None:
                data["worker_state"] = "running"
                data["worker_active"] = True
                for i in range(25):
                    data["items"].append(
                        {
                            "id": f"q-done-{i}",
                            "kind": "install-steam",
                            "target_type": "steam",
                            "target_id": str(1000 + i),
                            "status": "completed",
                        }
                    )
                data["items"].append(
                    {"id": "q-run", "kind": "install-steam", "target_type": "steam", "target_id": "570", "status": "running"}
                )
                data["items"].append(
                    {"id": "q-pend", "kind": "install-hoyo", "target_type": "hoyo", "target_id": "nap_global", "status": "pending"}
                )

            updated, _ = nc.update_install_queue(q_path, _seed)
            statuses = [it["id"] for it in updated["items"]]
            self.assertIn("q-run", statuses)
            self.assertIn("q-pend", statuses)
            self.assertNotIn("q-done-0", statuses)
            self.assertIn("q-done-24", statuses)
            self.assertEqual(len(updated["items"]), nc.MAX_QUEUE_HISTORY_ITEMS + 2)

            # Secret file permissions and one-shot consume
            secret_file = nc.write_queue_item_secret(q_path, "q-pend", "beta-pw-123")
            self.assertEqual(secret_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(secret_file.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(nc.consume_queue_item_secret(q_path, "q-pend"), "beta-pw-123")
            self.assertFalse(secret_file.exists())
            self.assertIsNone(nc.consume_queue_item_secret(q_path, "q-pend"))

            # delete_queue_item_secret removes unconsumed file safely
            secret_file2 = nc.write_queue_item_secret(q_path, "q-del", "pw2")
            self.assertTrue(secret_file2.exists())
            nc.delete_queue_item_secret(q_path, "q-del")
            self.assertFalse(secret_file2.exists())

            # ProgressTracker.reset_target switches target cleanly
            prog_path = nc.progress_file_for_lock(lock_path)
            tracker = nc.ProgressTracker(
                prog_path, action="process-queue", target_type="queue", target_id=""
            )
            tracker.start("Starting queue...")
            tracker.reset_target(
                action="install-steam",
                target_type="steam",
                target_id="570",
                target_name="Dota 2",
                message="Starting Dota 2...",
                queue_item_id="q-run",
            )
            prog = nc.read_progress_file(prog_path)
            assert prog is not None
            self.assertEqual(prog["action"], "install-steam")
            self.assertEqual(prog["target_id"], "570")
            self.assertEqual(prog["target_name"], "Dota 2")
            self.assertEqual(prog["queue_item_id"], "q-run")
            self.assertIsNone(prog["percent"])
            tracker.finish("completed", message="Done")

            # storage_lock_file_for_lock handles custom, env override, and default lock paths
            self.assertEqual(nc.storage_lock_file_for_lock(lock_path), tmp_path / "nas.lock.storage.lock")
            override_lock = tmp_path / "custom_storage.lock"
            with patch.dict(os.environ, {"NAS_STORAGE_LOCK_FILE": str(override_lock)}, clear=False):
                self.assertEqual(nc.storage_lock_file_for_lock(nc.DEFAULT_LOCK_FILE), override_lock)
                self.assertEqual(nc.storage_lock_file_for_lock(None), override_lock)
            with patch.dict(os.environ, {"NAS_STORAGE_LOCK_FILE": ""}, clear=False):
                self.assertEqual(
                    nc.storage_lock_file_for_lock(None), Path(nc.DEFAULT_STORAGE_LOCK_FILE)
                )

    def test_garena_progress_markers_and_custom_schedule_helpers(self) -> None:
        # Subdir validation
        self.assertEqual(nc.validate_relative_subdir("32837"), "32837")
        self.assertEqual(nc.validate_relative_subdir("Garena\\Games\\32837/"), "Garena/Games/32837")
        for bad in ("", "/abs/path", "C:\\Games\\32837", "../escape", "-bad"):
            with self.assertRaises(ValueError):
                nc.validate_relative_subdir(bad)

        # Custom interval minutes (any user-defined X in 1..10080)
        self.assertEqual(nc.parse_custom_interval_minutes("25"), 25)
        self.assertEqual(nc.parse_custom_interval_minutes("45m"), 45)
        self.assertEqual(nc.parse_custom_interval_minutes("2h"), 120)
        self.assertEqual(nc.format_systemd_custom_interval_lines(30), ["OnCalendar=*-*-* *:00/30:00"])
        self.assertEqual(
            nc.format_systemd_custom_interval_lines(45),
            ["OnBootSec=2min", "OnUnitActiveSec=45min"],
        )
        self.assertEqual(nc.parse_garena_schedule_mode("daily"), "daily")
        self.assertEqual(nc.parse_garena_schedule_mode("times"), "daily")
        self.assertEqual(nc.parse_garena_schedule_mode("interval"), "interval")
        with self.assertRaises(ValueError):
            nc.parse_custom_interval_minutes(0)

        # ProgressTracker parses [GARENA_PROGRESS] JSON markers
        with tempfile.TemporaryDirectory() as tmp:
            prog_path = Path(tmp) / "garena.progress.json"
            tracker = nc.ProgressTracker(
                prog_path,
                action="garena-update",
                target_type="garena",
                target_id="32837",
                target_name="FC Online (Garena)",
                min_write_interval_sec=0.05,
            )
            tracker.start("Starting Garena update...")
            tracker.feed_line(
                '[Garena] [GARENA_PROGRESS] {"phase":"garena","stage":"downloading","percent":42.5,'
                '"bytes_done":425000,"bytes_total":1000000,"items_done":12,"items_total":30,'
                '"speed_bps":5000000,"eta_sec":115,"current_file":"data/test.big","message":"Downloading data/test.big"}'
            )
            data = nc.read_progress_file(prog_path)
            assert data is not None
            self.assertEqual(data["phase"], "garena")
            self.assertEqual(data["stage"], "downloading")
            self.assertEqual(data["percent"], 42.5)
            self.assertEqual(data["bytes_done"], 425000)
            self.assertEqual(data["bytes_total"], 1000000)
            self.assertEqual(data["items_done"], 12)
            self.assertEqual(data["items_total"], 30)
            self.assertEqual(data["speed_bps"], 5000000)
            self.assertEqual(data["eta_sec"], 115)
            self.assertEqual(data["current_file"], "data/test.big")
            tracker.finish("completed", message="Done")

    def test_resolve_default_allow_legacy_vm_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("NAS_ALLOW_LEGACY_VM_UPDATE", None)
                self.assertFalse(nc.resolve_default_allow_legacy_vm_update(env_file=env_path))
                env_path.write_text("NAS_ALLOW_LEGACY_VM_UPDATE=true\n", encoding="utf-8")
                self.assertTrue(nc.resolve_default_allow_legacy_vm_update(env_file=env_path))
                env_path.write_text("NAS_ALLOW_LEGACY_VM_UPDATE=false\n", encoding="utf-8")
                self.assertFalse(nc.resolve_default_allow_legacy_vm_update(env_file=env_path))
                env_path.write_text("NAS_ALLOW_LEGACY_VM_UPDATE=notabool\n", encoding="utf-8")
                self.assertFalse(nc.resolve_default_allow_legacy_vm_update(env_file=env_path))

    def test_resolve_default_clones_empty_sentinel(self) -> None:
        self.assertEqual(nc.EMPTY_CLONES_SENTINEL, "none")
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=False):
                for key in ("NAS_CLONES", "WATCH_CLONES", "CLONES"):
                    os.environ.pop(key, None)

                self.assertEqual(nc.resolve_default_clones(env_file=env_path), nc.DEFAULT_CLONES)

                env_path.write_text("NAS_CLONES=none\n", encoding="utf-8")
                self.assertEqual(nc.resolve_default_clones(env_file=env_path), ())
                self.assertEqual(nc.resolve_default_clones_csv(env_file=env_path), "")

                env_path.write_text("NAS_CLONES= NONE \n", encoding="utf-8")
                self.assertEqual(nc.resolve_default_clones(env_file=env_path), ())

                env_path.write_text("NAS_CLONES=lv_a, lv_b, lv_a\n", encoding="utf-8")
                self.assertEqual(
                    nc.resolve_default_clones(env_file=env_path), ("lv_a", "lv_b")
                )

            with patch.dict(os.environ, {"NAS_CLONES": "none"}, clear=False):
                self.assertEqual(nc.resolve_default_clones(env_file=env_path), ())

    def test_find_loop_holders_forwards_backend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing_sys_block"
            with patch.object(nc, "clone_dev_identities", return_value=set()) as cdi:
                nc.find_loop_holders("zpool_games", "lv_game_pc1", sys_block_root=missing, backend="zfs")
                nc.find_loop_holders("zpool_games", "lv_game_pc1", missing, "zfs")
        self.assertEqual(cdi.call_count, 2)
        for call in cdi.call_args_list:
            self.assertEqual(call.kwargs.get("backend"), "zfs")

    def test_build_user_command_forwards_sophon_downloader_bin(self) -> None:
        self.assertIn("SOPHON_DOWNLOADER_BIN", nc._USER_ENV_PASSTHROUGH_KEYS)
        with (
            patch.object(nc.os, "geteuid", return_value=0),
            patch.object(nc, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
            patch.dict(os.environ, {"SOPHON_DOWNLOADER_BIN": "/opt/sophon/hoyo"}, clear=False),
        ):
            wrapped, _ = nc.build_user_command(["echo", "ok"], "nasuser")
        self.assertIn("SOPHON_DOWNLOADER_BIN=/opt/sophon/hoyo", wrapped)

    def test_run_streaming_cancel_kills_whole_process_group(self) -> None:
        pid_file = self.tmp_path / "pids.json"
        script = self.tmp_path / "spawn-downloader.py"
        script.write_text(
            "import json, os, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(pid_file)!r}, 'w').write(json.dumps({{'runner': os.getpid(), 'child': child.pid}}))\n"
            "print('started', flush=True)\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )

        def _cancel_on_start(line: str) -> None:
            if "started" in line:
                raise SystemExit(143)

        # Private logger that ignores writes during streaming.
        class _Logger:
            def log(self, _message: str) -> None:
                pass

        with self.assertRaises(SystemExit) as ctx:
            nc.run_streaming(
                [sys.executable, str(script)],
                _Logger(),  # type: ignore[arg-type]
                line_callback=_cancel_on_start,
                term_grace_sec=2.0,
            )
        self.assertEqual(ctx.exception.code, 143)
        pids = json.loads(pid_file.read_text(encoding="utf-8"))
        for pid in pids.values():
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    os.kill(int(pid), 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                self.fail(f"process {pid} is still alive after run_streaming cleanup")


if __name__ == "__main__":
    unittest.main()
