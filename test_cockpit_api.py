#!/usr/bin/env python3
"""Unit tests for cockpit/nas_cockpit_api.py, install_cockpit.sh, and Cockpit assets."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from dataclasses import replace
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

REPO_DIR = Path(__file__).resolve().parent
COCKPIT_DIR = REPO_DIR / "cockpit"
sys.path.insert(0, str(REPO_DIR))
sys.path.insert(0, str(COCKPIT_DIR))

import clone_serving as cs
import merge_clone_changes as mcc
import nas_cockpit_api as api
import nas_common as nc


def _cp(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


class _StrictCspHtmlChecker(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.violations: list[str] = []
        self._in_script = False
        self._script_has_src = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag.lower() == "style":
            self.violations.append("Inline <style> tag is forbidden under strict Cockpit CSP.")
        if tag.lower() == "script":
            self._in_script = True
            self._script_has_src = "src" in attr_map
            if not self._script_has_src:
                self.violations.append("Inline <script> tag without src is forbidden.")
        for k in attr_map:
            if k == "style":
                self.violations.append(f"Inline style attribute on <{tag}> is forbidden.")
            if k.startswith("on"):
                self.violations.append(f"Inline event handler '{k}' on <{tag}> is forbidden.")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script":
            self._in_script = False
            self._script_has_src = False

    def handle_data(self, data: str) -> None:
        if self._in_script and data.strip():
            self.violations.append("Non-empty inline <script> body is forbidden.")


class TestCockpitApi(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.sched_cfg = self.tmp_path / "nas-game-updater"
        self.watch_cfg = self.tmp_path / "nas-clone-watcher"
        self.systemd_dir = self.tmp_path / "systemd"
        self.systemd_dir.mkdir(parents=True)
        self.lock_file = self.tmp_path / "nas-game-updater.lock"
        self.log_dir = self.tmp_path / "logs"
        self.log_dir.mkdir(parents=True)

        self.paths = api.ApiPaths(
            repo_dir=REPO_DIR,
            schedule_config=self.sched_cfg,
            watcher_config=self.watch_cfg,
            systemd_dir=self.systemd_dir,
            lock_file=self.lock_file,
            log_dir=self.log_dir,
            vg="vg_raid0",
            master_lv="lv_game_master",
            thinpool_lv="thinpool_game",
            vm_name="tiny10",
            mount_dir=self.tmp_path / "mnt",
            run_as_user="nasuser",
            python_bin=sys.executable,
            clone_state_dir=self.tmp_path / "clone-state",
            maintenance_state_dir=self.tmp_path / "maintenance-state",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cli(self, argv: list[str], allow_nonroot: bool = True) -> tuple[int, dict]:
        env_patch = {
            "NAS_SCHEDULE_CONFIG": str(self.sched_cfg),
            "NAS_WATCHER_CONFIG": str(self.watch_cfg),
            "NAS_SYSTEMD_DIR": str(self.systemd_dir),
            "NAS_LOCK_FILE": str(self.lock_file),
            "NAS_LOG_DIR": str(self.log_dir),
            "NAS_MOUNT_DIR": str(self.paths.mount_dir),
            "NAS_CLONE_STATE_DIR": str(self.paths.clone_state_dir),
            "NAS_MAINTENANCE_STATE_DIR": str(self.paths.maintenance_state_dir),
            "NAS_RUN_AS_USER": "nasuser",
            "NAS_ENV_FILE": "",
        }
        if allow_nonroot:
            env_patch["NAS_ALLOW_NONROOT_TEST"] = "1"
        buf = io.StringIO()
        with patch.dict(os.environ, env_patch, clear=False):
            if not allow_nonroot:
                os.environ.pop("NAS_ALLOW_NONROOT_TEST", None)
            with redirect_stdout(buf):
                rc = api.main(argv)
        return rc, json.loads(buf.getvalue())

    def test_status_healthy_and_unix_timestamps(self) -> None:
        self.sched_cfg.write_text(
            "VM_UPDATE_TIMES=03:00,07:30\n"
            "STEAM_UPDATE_INTERVAL_MIN=15\n"
            "HOYO_UPDATE_INTERVAL_MIN=30\n"
            "AUTO_REFRESH_CLONES=false\n",
            encoding="utf-8",
        )
        self.watch_cfg.write_text(
            "DISCONNECT_DELAY_SEC=8\nPOLL_INTERVAL_SEC=1.5\nLOCK_RETRY_SEC=20\n"
            "WATCH_CLONES=lv_game_pc1,lv_game_pc2,lv_game_pc3\n",
            encoding="utf-8",
        )
        (self.systemd_dir / "nas-game-updater-vm.timer").write_text("[Timer]\n", encoding="utf-8")
        (self.systemd_dir / "nas-game-updater-vm.service").write_text("[Service]\n", encoding="utf-8")
        (self.systemd_dir / "nas-game-updater-steam.timer").write_text("[Timer]\n", encoding="utf-8")
        (self.systemd_dir / "nas-game-updater-steam.service").write_text("[Service]\n", encoding="utf-8")
        (self.systemd_dir / "nas-game-updater-hoyo.timer").write_text("[Timer]\n", encoding="utf-8")
        (self.systemd_dir / "nas-game-updater-hoyo.service").write_text("[Service]\n", encoding="utf-8")
        (self.systemd_dir / "nas-clone-watcher.service").write_text("[Service]\n", encoding="utf-8")

        show_output = "\n".join(
            [
                "Id=nas-game-updater-vm.timer",
                "LoadState=loaded",
                "ActiveState=active",
                "SubState=waiting",
                "UnitFileState=enabled",
                "Result=success",
                "ExecMainStatus=0",
                "MainPID=0",
                "NextElapseUSecRealtime=@1796839200.000000",
                "LastTriggerUSec=@1796796000.000000",
                "",
                "Id=nas-game-updater-vm.service",
                "LoadState=loaded",
                "ActiveState=inactive",
                "SubState=dead",
                "UnitFileState=static",
                "Result=success",
                "ExecMainStatus=0",
                "MainPID=0",
                "StateChangeTimestampUSec=@1796796300.000000",
                "",
                "Id=nas-clone-watcher.service",
                "LoadState=loaded",
                "ActiveState=active",
                "SubState=running",
                "UnitFileState=enabled",
                "Result=success",
                "ExecMainStatus=0",
                "MainPID=4321",
                "ActiveEnterTimestampUSec=@1796790000.000000",
            ]
        )

        clone_map = {
            "lv_game_pc1": cs.CloneServingStatus(
                clone_lv="lv_game_pc1",
                backend="lio",
                state="IDLE",
                targets=("iqn.2026-01.lan.nas-host:game-pc1/tpg1",),
                lv_exists=True,
                lv_active=True,
                lv_attr="Vwi-a-tz--",
            ),
            "lv_game_pc2": cs.CloneServingStatus(
                clone_lv="lv_game_pc2",
                backend="lio",
                state="ACTIVE",
                active_sessions=("iqn.2026-01.lan.nas-host:game-pc2/tpg1 (dynamic:pc2)",),
                targets=("iqn.2026-01.lan.nas-host:game-pc2/tpg1",),
                lv_exists=True,
                lv_active=True,
                lv_open=True,
                lv_attr="Vwi-aotz--",
            ),
            "lv_game_pc3": cs.CloneServingStatus(
                clone_lv="lv_game_pc3",
                backend="lio",
                state="IDLE",
                targets=("iqn.2026-01.lan.nas-host:game-pc3/tpg1",),
                lv_exists=True,
                lv_active=True,
                lv_attr="Vwi-a-tz--",
            ),
        }

        def fake_get_lv(vg: str, lv: str):
            if lv == "thinpool_game":
                return nc.LvInfo(vg, lv, "twi-aotz--", "", "", 47.5, 38.2)
            if lv == "lv_game_master":
                return nc.LvInfo(vg, lv, "Vwi-a-tz--", "", "thinpool_game")
            return None

        def fake_run_capture(cmd: list[str], env=None, timeout=None):
            if cmd[:2] == ["systemctl", "show"]:
                return _cp(0, stdout=show_output)
            if cmd[:2] == ["timedatectl", "show"]:
                return _cp(0, stdout="Asia/Ho_Chi_Minh\n")
            return _cp(0)

        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemctl"),
            patch.object(nc, "run_capture", side_effect=fake_run_capture),
            patch.object(nc, "get_lv_info", side_effect=fake_get_lv),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(cs, "verify_master_quiescent"),
            patch.object(cs, "get_clone_serving_statuses", return_value=clone_map),
        ):
            rc, payload = self._run_cli(["--cockpit", "status"])

        self.assertEqual(rc, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["system"]["timezone"], "Asia/Ho_Chi_Minh")
        self.assertEqual(payload["thinpool"]["data_percent"], 47.5)
        self.assertEqual(payload["thinpool"]["metadata_percent"], 38.2)
        self.assertTrue(payload["master"]["quiescent"])
        self.assertEqual(payload["schedule"]["update_times"], ["03:00", "07:30"])
        self.assertFalse(payload["schedule"]["auto_refresh_clones"])
        self.assertTrue(payload["schedule"]["timer_installed"])
        self.assertFalse(payload["schedule"]["legacy_timer_installed"])
        self.assertEqual(payload["schedule"]["targets"]["vm"]["times"], ["03:00", "07:30"])
        self.assertEqual(payload["schedule"]["targets"]["steam"]["interval_min"], 15)
        self.assertEqual(payload["schedule"]["targets"]["hoyo"]["interval_min"], 30)
        self.assertEqual(payload["schedule"]["targets"]["steam"]["clone_refresh"], "if_changed")
        self.assertEqual(payload["watcher"]["disconnect_delay_sec"], 8.0)
        self.assertEqual(payload["watcher"]["poll_interval_sec"], 1.5)
        self.assertEqual(payload["watcher"]["lock_retry_sec"], 20.0)
        self.assertEqual(payload["clones"][1]["state"], "ACTIVE")
        self.assertEqual(payload["units"]["nas-game-updater-vm.timer"]["next_elapse_epoch_ms"], 1796839200000)
        self.assertEqual(payload["units"]["nas-clone-watcher.service"]["main_pid"], 4321)
        self.assertFalse(payload["active_job"]["running"])

    def test_systemd_timestamp_fallback_and_external_lock_detection(self) -> None:
        # Simulate older systemd failing --timestamp=unix, succeeding without it,
        # legacy timer warning detection, and an active external lock held with PID.
        (self.systemd_dir / "nas-game-updater.timer").write_text("[Timer]\n", encoding="utf-8")
        fallback_show = "\n".join(
            [
                "Id=nas-game-updater-vm.timer",
                "LoadState=loaded",
                "ActiveState=active",
                "SubState=waiting",
                "UnitFileState=enabled",
                "NextElapseUSecRealtime=Wed 2026-12-09 04:00:00 UTC",
                "LastTriggerUSec=n/a",
            ]
        )

        def fake_run_capture(cmd: list[str], env=None, timeout=None):
            if cmd[:2] == ["systemctl", "show"]:
                if "--timestamp=unix" in cmd:
                    return _cp(1, stderr="unrecognized option '--timestamp=unix'")
                return _cp(0, stdout=fallback_show)
            if cmd[:2] == ["timedatectl", "show"]:
                return _cp(1, stderr="unavailable")
            return _cp(0)

        lock = nc.ExclusiveLock(self.lock_file)
        self.assertTrue(lock.acquire())
        try:
            with (
                patch.object(api.shutil, "which", return_value="/usr/bin/systemctl"),
                patch.object(nc, "run_capture", side_effect=fake_run_capture),
                patch.object(nc, "get_lv_info", return_value=None),
                patch.object(nc, "get_incus_vm_state", return_value="RUNNING"),
                patch.object(nc, "is_mountpoint", return_value=False),
                patch.object(nc, "find_mounted_children", return_value=[]),
                patch.object(
                    cs,
                    "verify_master_quiescent",
                    side_effect=nc.SafetyAbortError("VM 'tiny10' is RUNNING"),
                ),
                patch.object(cs, "get_clone_serving_statuses", return_value={}),
            ):
                rc, payload = self._run_cli(["--cockpit", "status"])
        finally:
            lock.release()

        self.assertEqual(rc, 0)
        self.assertFalse(payload["master"]["quiescent"])
        self.assertIn("tiny10", payload["master"]["detail"])
        self.assertTrue(payload["lock"]["busy"])
        self.assertEqual(payload["lock"]["pid"], os.getpid())
        self.assertTrue(payload["active_job"]["running"])
        self.assertEqual(payload["active_job"]["kind"], "external")
        self.assertTrue(payload["schedule"]["legacy_timer_installed"])
        self.assertTrue(any("nas-game-updater.timer" in w for w in payload["warnings"]))
        timer_info = payload["units"]["nas-game-updater-vm.timer"]
        self.assertIsNotNone(timer_info["next_elapse_iso"])
        self.assertIsNotNone(timer_info["next_elapse_epoch_ms"])
        self.assertIsNone(timer_info["last_trigger_iso"])

    def test_validate_times_and_interval_valid_and_invalid(self) -> None:
        rc, ok_payload = self._run_cli(["validate-times", "--times", "4AM, 6:30am, 8"])
        self.assertEqual(rc, 0)
        self.assertEqual(ok_payload["times"], ["04:00", "06:30", "08:00"])
        self.assertEqual(ok_payload["on_calendar"], ["*-*-* 04,08:00:00", "*-*-* 06:30:00"])

        rc_cockpit, err_cockpit = self._run_cli(
            ["--cockpit", "validate-times", "--times", "13PM"]
        )
        self.assertEqual(rc_cockpit, 0)
        self.assertFalse(err_cockpit["ok"])
        self.assertEqual(err_cockpit["code"], "VALIDATION_ERROR")

        rc_cli, err_cli = self._run_cli(["validate-times", "--times", "13PM"])
        self.assertEqual(rc_cli, 2)
        self.assertFalse(err_cli["ok"])

        rc_int, int_payload = self._run_cli(["validate-interval", "--minutes", "2h"])
        self.assertEqual(rc_int, 0)
        self.assertEqual(int_payload["minutes"], 120)
        self.assertEqual(int_payload["on_calendar"], "*-*-* 00/02:00:00")
        self.assertEqual(int_payload["cron"], "0 */2 * * *")

        rc_bad_int, err_int = self._run_cli(["--cockpit", "validate-interval", "--minutes", "7"])
        self.assertEqual(rc_bad_int, 0)
        self.assertFalse(err_int["ok"])
        self.assertEqual(err_int["code"], "VALIDATION_ERROR")

    def test_save_schedule_delegates_to_install_schedule_and_systemctl(self) -> None:
        recorded: list[tuple[list[str], dict[str, str] | None]] = []

        def fake_run(cmd: list[str], env=None, timeout=None):
            recorded.append((list(cmd), dict(env) if env else None))
            return _cp(0, stdout="ok")

        # Without timer file -> --config-only
        with patch.object(nc, "run_capture", side_effect=fake_run):
            rc, payload = self._run_cli(
                [
                    "--cockpit",
                    "save-schedule",
                    "--target",
                    "vm",
                    "--times",
                    "3AM,6AM",
                    "--auto-refresh-clones",
                    "false",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["target"], "vm")
        self.assertEqual(
            recorded[-1][0],
            [
                "bash",
                str(REPO_DIR / "install_schedule.sh"),
                "--config-only",
                "--vm-times",
                "03:00,06:00",
                "--auto-refresh-clones",
                "false",
            ],
        )
        self.assertEqual(recorded[-1][1]["SYSTEMD_DIR"], str(self.systemd_dir))

        # Steam interval config-only save
        with patch.object(nc, "run_capture", side_effect=fake_run):
            rc_st, payload_st = self._run_cli(
                ["save-schedule", "--target", "steam", "--interval", "15"]
            )
        self.assertEqual(rc_st, 0)
        self.assertEqual(payload_st["interval_min"], 15)
        self.assertEqual(
            recorded[-1][0],
            [
                "bash",
                str(REPO_DIR / "install_schedule.sh"),
                "--config-only",
                "--steam-interval",
                "15",
            ],
        )

        # With timer file present -> --update-schedule --targets <target>
        vm_timer_path = self.systemd_dir / "nas-game-updater-vm.timer"
        vm_timer_path.write_text("[Timer]\n", encoding="utf-8")
        steam_timer_path = self.systemd_dir / "nas-game-updater-steam.timer"
        steam_timer_path.write_text("[Timer]\n", encoding="utf-8")
        recorded.clear()
        with patch.object(nc, "run_capture", side_effect=fake_run):
            self._run_cli(
                [
                    "save-schedule",
                    "--target",
                    "vm",
                    "--times",
                    "04:00,08:00",
                    "--auto-refresh-clones",
                    "true",
                ]
            )
            self._run_cli(["save-schedule", "--target", "steam", "--interval", "30"])
            self._run_cli(["save-schedule", "--target", "vm", "--action", "disable"])
            self._run_cli(["save-schedule", "--target", "vm", "--action", "enable"])
            self._run_cli(["save-schedule", "--target", "hoyo", "--action", "install", "--interval", "20"])
            self._run_cli(["save-schedule", "--action", "remove"])

        self.assertEqual(
            recorded[0][0],
            [
                "bash",
                str(REPO_DIR / "install_schedule.sh"),
                "--update-schedule",
                "--targets",
                "vm",
                "--vm-times",
                "04:00,08:00",
                "--auto-refresh-clones",
                "true",
            ],
        )
        self.assertEqual(
            recorded[1][0],
            [
                "bash",
                str(REPO_DIR / "install_schedule.sh"),
                "--update-schedule",
                "--targets",
                "steam",
                "--steam-interval",
                "30",
            ],
        )
        self.assertEqual(recorded[2][0], ["systemctl", "disable", "--now", "nas-game-updater-vm.timer"])
        self.assertEqual(recorded[3][0], ["systemctl", "enable", "--now", "nas-game-updater-vm.timer"])
        self.assertEqual(
            recorded[4][0],
            [
                "bash",
                str(REPO_DIR / "install_schedule.sh"),
                "--targets",
                "hoyo",
                "--hoyo-interval",
                "20",
            ],
        )
        self.assertEqual(recorded[5][0], ["bash", str(REPO_DIR / "install_schedule.sh"), "--remove"])

        # Validation: enable/disable without --target fails
        rc_notgt, err_notgt = self._run_cli(["--cockpit", "save-schedule", "--action", "enable"])
        self.assertEqual(rc_notgt, 0)
        self.assertEqual(err_notgt["code"], "VALIDATION_ERROR")

        # Permission denied check without root or NAS_ALLOW_NONROOT_TEST
        if os.geteuid() != 0:
            rc_perm, perm_payload = self._run_cli(
                ["--cockpit", "save-schedule", "--times", "04:00"],
                allow_nonroot=False,
            )
            self.assertEqual(rc_perm, 0)
            self.assertFalse(perm_payload["ok"])
            self.assertEqual(perm_payload["code"], "PERMISSION_DENIED")

    def test_save_watcher_validation_and_actions(self) -> None:
        recorded: list[list[str]] = []

        def fake_run(cmd: list[str], env=None, timeout=None):
            recorded.append(list(cmd))
            return _cp(0, stdout="ok")

        with patch.object(nc, "run_capture", side_effect=fake_run):
            rc, payload = self._run_cli(
                [
                    "save-watcher",
                    "--disconnect-delay",
                    "8",
                    "--poll-interval",
                    "1.5",
                    "--lock-retry-interval",
                    "20",
                    "--clones",
                    "lv_game_pc1, lv_game_pc2",
                ]
            )
            self._run_cli(["save-watcher", "--action", "install", "--disconnect-delay", "5"])
            self._run_cli(["save-watcher", "--action", "restart"])
            self._run_cli(["save-watcher", "--action", "disable"])

        self.assertEqual(rc, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(
            recorded[0],
            [
                "bash",
                str(REPO_DIR / "install_watcher.sh"),
                "--config-only",
                "--disconnect-delay",
                "8",
                "--poll-interval",
                "1.5",
                "--lock-retry-interval",
                "20",
                "--clones",
                "lv_game_pc1,lv_game_pc2",
            ],
        )
        self.assertEqual(
            recorded[1],
            ["bash", str(REPO_DIR / "install_watcher.sh"), "--disconnect-delay", "5"],
        )
        self.assertEqual(recorded[2], ["systemctl", "restart", "nas-clone-watcher.service"])
        self.assertEqual(recorded[3], ["systemctl", "disable", "--now", "nas-clone-watcher.service"])

        # Invalid numbers / LV names
        for bad_args in (
            ["--cockpit", "save-watcher", "--disconnect-delay", "-1"],
            ["--cockpit", "save-watcher", "--poll-interval", "0"],
            ["--cockpit", "save-watcher", "--lock-retry-interval", "nan"],
            ["--cockpit", "save-watcher", "--clones", "-badname"],
            ["--cockpit", "save-watcher", "--clones", "vg/lv"],
        ):
            rc_bad, bad_payload = self._run_cli(bad_args)
            self.assertEqual(rc_bad, 0)
            self.assertFalse(bad_payload["ok"])
            self.assertEqual(bad_payload["code"], "VALIDATION_ERROR")

        # Adjusting disconnect delay to 900s (15m) with restart/enable saves config cleanly
        recorded.clear()
        (self.systemd_dir / "nas-clone-watcher.service").write_text("[Service]\n", encoding="utf-8")

        def fake_run_active(cmd: list[str], env=None, timeout=None):
            recorded.append(list(cmd))
            if len(cmd) >= 3 and cmd[0] == "bash" and "--config-only" in cmd:
                return _cp(
                    0,
                    stdout="[+] Updated /etc/default/nas-clone-watcher.\n[+] Restarted nas-clone-watcher.service so updated settings take effect immediately.",
                )
            return _cp(0, stdout="ok")

        with patch.object(nc, "run_capture", side_effect=fake_run_active):
            rc_save_15m, p_save_15m = self._run_cli(
                ["save-watcher", "--action", "save", "--disconnect-delay", "900"]
            )
            rc_rst_15m, p_rst_15m = self._run_cli(
                ["save-watcher", "--action", "restart", "--disconnect-delay", "900"]
            )
            rc_en_15m, p_en_15m = self._run_cli(
                ["save-watcher", "--action", "enable", "--disconnect-delay", "300"]
            )

        self.assertEqual(rc_save_15m, 0)
        self.assertTrue(p_save_15m["restarted"])
        self.assertEqual(rc_rst_15m, 0)
        self.assertTrue(p_rst_15m["restarted"])
        self.assertEqual(rc_en_15m, 0)
        self.assertEqual(
            recorded[0],
            ["bash", str(REPO_DIR / "install_watcher.sh"), "--config-only", "--disconnect-delay", "900"],
        )
        # Active restart already happened during --config-only -> no duplicate systemctl restart
        self.assertEqual(
            recorded[1],
            ["bash", str(REPO_DIR / "install_watcher.sh"), "--config-only", "--disconnect-delay", "900"],
        )
        self.assertEqual(
            recorded[2],
            ["bash", str(REPO_DIR / "install_watcher.sh"), "--config-only", "--disconnect-delay", "300"],
        )
        self.assertEqual(recorded[3], ["systemctl", "enable", "--now", "nas-clone-watcher.service"])

    def test_force_update_and_force_refresh_behaviors(self) -> None:
        recorded: list[list[str]] = []

        def fake_run(cmd: list[str], env=None, timeout=None):
            recorded.append(list(cmd))
            if cmd[:2] == ["systemctl", "show"]:
                return _cp(0, stdout="")
            return _cp(0, stdout="")

        # 1. Default force-update always launches transient systemd-run unit
        (self.systemd_dir / "nas-game-updater-vm.service").write_text("[Service]\n", encoding="utf-8")
        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_run),
        ):
            rc, payload = self._run_cli(["force-update"])
        self.assertEqual(rc, 0)
        self.assertEqual(payload["unit"], "nas-game-updater-manual.service")
        self.assertEqual(payload["mode"], "transient")
        self.assertIn(["systemctl", "reset-failed", "nas-game-updater-manual.service"], recorded)

        # 2. Custom force-update -> systemd-run transient unit
        recorded.clear()
        self.sched_cfg.write_text("AUTO_REFRESH_CLONES=false\n", encoding="utf-8")
        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_run),
        ):
            rc, payload = self._run_cli(
                [
                    "force-update",
                    "--only",
                    "hoyo,steam",
                    "--refresh-clones",
                    "--dry-run",
                    "--no-fstrim",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(payload["unit"], "nas-game-updater-manual.service")
        self.assertEqual(payload["mode"], "transient")
        self.assertIn(["systemctl", "reset-failed", "nas-game-updater-manual.service"], recorded)
        run_cmd = next(c for c in recorded if c[0] == "systemd-run")
        self.assertIn("--unit=nas-game-updater-manual", run_cmd)
        self.assertIn("--property=TimeoutStartSec=infinity", run_cmd)
        self.assertNotIn("--property=TimeoutStartSec=0", run_cmd)
        self.assertIn("--setenv=AUTO_REFRESH_CLONES=false", run_cmd)
        self.assertIn("--only", run_cmd)
        self.assertIn("hoyo,steam", run_cmd)
        self.assertIn("--refresh-clones", run_cmd)
        self.assertIn("--dry-run", run_cmd)
        self.assertIn("--no-fstrim", run_cmd)

        # 3. Force-refresh single clone with --dry-run
        recorded.clear()
        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_run),
        ):
            rc, payload = self._run_cli(
                ["force-refresh", "--clones", "lv_game_pc2", "--dry-run"]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(payload["unit"], "nas-clone-refresh-manual.service")
        self.assertEqual(payload["clones"], ["lv_game_pc2"])
        run_cmd = next(c for c in recorded if c[0] == "systemd-run")
        self.assertIn("--unit=nas-clone-refresh-manual", run_cmd)
        self.assertIn("--property=TimeoutStartSec=infinity", run_cmd)
        self.assertNotIn("--property=TimeoutStartSec=0", run_cmd)
        self.assertIn("lv_game_pc2", run_cmd)
        self.assertIn("--dry-run", run_cmd)
        self.assertNotIn("--force", run_cmd)
        self.assertNotIn("--disconnect-clients", run_cmd)

        # 3b. Real force-refresh disconnects clients, bypasses the hold, and re-serves.
        recorded.clear()
        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_run),
        ):
            rc, payload = self._run_cli(["force-refresh", "--clones", "lv_game_pc2"])
        self.assertEqual(rc, 0)
        run_cmd = next(c for c in recorded if c[0] == "systemd-run")
        self.assertIn("--force", run_cmd)
        self.assertIn("--disconnect-clients", run_cmd)
        self.assertIn("--state-dir", run_cmd)
        self.assertNotIn("--discard", run_cmd)
        self.assertTrue(payload["force"])
        self.assertTrue(payload["disconnect_clients"])

        # 4. LOCK_BUSY rejection on both force-update and force-refresh
        lock = nc.ExclusiveLock(self.lock_file)
        self.assertTrue(lock.acquire())
        try:
            with patch.object(nc, "run_capture", side_effect=fake_run):
                rc_u, p_u = self._run_cli(["--cockpit", "force-update"])
                rc_r, p_r = self._run_cli(["--cockpit", "force-refresh"])
        finally:
            lock.release()
        self.assertEqual(rc_u, 0)
        self.assertFalse(p_u["ok"])
        self.assertEqual(p_u["code"], "LOCK_BUSY")
        self.assertEqual(rc_r, 0)
        self.assertFalse(p_r["ok"])
        self.assertEqual(p_r["code"], "LOCK_BUSY")

    def test_maintenance_mount_command_and_guard(self) -> None:
        calls: list[tuple[str, str, bool]] = []

        def fake_mount(target, cfg, _logger):
            calls.append(("mount", target, cfg.read_only))
            return {"changed": True, "message": f"Mounted {target}"}

        def fake_unmount(target, cfg, _logger):
            calls.append(("unmount", target, cfg.read_only))
            return {"changed": True, "message": f"Unmounted {target}"}

        with (
            patch.object(api.mm, "mount_target", side_effect=fake_mount),
            patch.object(api.mm, "unmount_target", side_effect=fake_unmount),
            patch.object(api.mm, "collect_status", return_value={"master": {}, "clones": []}),
        ):
            rc, payload = self._run_cli(
                ["maintenance-mount", "--target", "master", "--enabled", "true"]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["action"], "mount")
            self.assertEqual(payload["kind"], "master")
            self.assertEqual(payload["mount"]["message"], "Mounted master")

            rc, payload = self._run_cli(
                ["maintenance-mount", "--target", "lv_game_pc2", "--enabled", "false"]
            )
            self.assertEqual(rc, 0)
            self.assertEqual(payload["action"], "unmount")
            self.assertEqual(payload["target"], "lv_game_pc2")
            self.assertEqual(payload["kind"], "clone")
        self.assertEqual(
            calls, [("mount", "master", False), ("unmount", "lv_game_pc2", False)]
        )

        # Invalid targets are rejected before touching the host.
        rc, payload = self._run_cli(
            ["--cockpit", "maintenance-mount", "--target", "vg/lv", "--enabled", "true"]
        )
        self.assertEqual(rc, 0)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "VALIDATION_ERROR")

        # Active maintenance state blocks update/refresh/scan launches.
        self.paths.maintenance_state_dir.mkdir(parents=True, exist_ok=True)
        (self.paths.maintenance_state_dir / "master.json").write_text(
            json.dumps({"version": 1, "vg": "vg_raid0", "lv": "lv_game_master"}),
            encoding="utf-8",
        )
        with patch.object(nc, "run_capture", return_value=_cp(0, stdout="")):
            rc, payload = self._run_cli(["--cockpit", "force-update"])
            self.assertEqual(rc, 0)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["code"], "MAINTENANCE_MOUNTED")
            rc, payload = self._run_cli(["--cockpit", "force-refresh"])
            self.assertEqual(rc, 0)
            self.assertEqual(payload["code"], "MAINTENANCE_MOUNTED")

    def test_maintenance_unmount_busy_and_force_retry(self) -> None:
        busy_procs = [
            {"pid": 4242, "comm": "bash", "cmdline": "-bash", "user": "huynguyen"},
        ]
        busy_exc = api.mm.MaintenanceUnmountBusy(
            "umount /mnt/game_master failed: umount: /mnt/game_master: target is busy.",
            mount_dir="/mnt/game_master",
            busy_processes=busy_procs,
        )

        # Normal unmount failure returns structured payload with can_force_unmount=True
        with patch.object(api.mm, "unmount_target", side_effect=busy_exc):
            rc, payload = self._run_cli(
                ["--cockpit", "maintenance-mount", "--target", "master", "--enabled", "false"]
            )
        self.assertEqual(rc, 0)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "MAINTENANCE_UNMOUNT_FAILED")
        self.assertTrue(payload["can_force_unmount"])
        self.assertEqual(payload["target"], "master")
        self.assertEqual(payload["mount_dir"], "/mnt/game_master")
        self.assertEqual(payload["busy_processes"], busy_procs)
        self.assertIn("bash (PID 4242)", payload["detail"])

        # Force unmount retry passes force=True and succeeds
        force_calls: list[tuple[str, bool]] = []

        def fake_force_unmount(target, _cfg, _logger, *, force=False):
            force_calls.append((target, force))
            return {
                "changed": True,
                "forced": force,
                "killed_processes": busy_procs,
                "message": "Force-unmounted vg_raid0/lv_game_pc1 (terminated 1 busy process(es)) and restored its exports.",
            }

        with (
            patch.object(api.mm, "unmount_target", side_effect=fake_force_unmount),
            patch.object(api.mm, "collect_status", return_value={"master": {}, "clones": []}),
        ):
            rc, payload = self._run_cli(
                [
                    "--cockpit",
                    "maintenance-mount",
                    "--target",
                    "lv_game_pc1",
                    "--enabled",
                    "false",
                    "--force",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["forced"])
        self.assertEqual(payload["action"], "unmount")
        self.assertEqual(payload["target"], "lv_game_pc1")
        self.assertEqual(force_calls, [("lv_game_pc1", True)])

        # If force unmount itself still fails, can_force_unmount is False
        with patch.object(api.mm, "unmount_target", side_effect=busy_exc):
            rc, payload = self._run_cli(
                [
                    "--cockpit",
                    "maintenance-mount",
                    "--target",
                    "master",
                    "--enabled",
                    "false",
                    "--force",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "MAINTENANCE_UNMOUNT_FAILED")
        self.assertFalse(payload["can_force_unmount"])

    def test_clone_changes_commands_state_and_launch_units(self) -> None:
        recorded: list[list[str]] = []

        def fake_run(cmd: list[str], env=None, timeout=None):
            recorded.append(list(cmd))
            return _cp(0, stdout="")

        # Protection switch persists in the per-clone state directory.
        with patch.object(nc, "run_capture", side_effect=fake_run):
            rc, payload = self._run_cli(
                ["set-clone-protection", "--clone", "lv_game_pc1", "--enabled", "true"]
            )
        self.assertEqual(rc, 0)
        self.assertTrue(payload["protection"]["enabled"])
        self.assertTrue(
            mcc.protection_enabled("lv_game_pc1", self.paths.clone_state_dir)
        )

        # Auto-merge switch and editable whitelist persist independently.
        with patch.object(nc, "run_capture", side_effect=fake_run):
            rc, payload = self._run_cli(
                ["set-clone-auto-merge", "--clone", "lv_game_pc1", "--enabled", "true"]
            )
        self.assertEqual(rc, 0)
        self.assertTrue(payload["auto_merge"]["enabled"])
        self.assertTrue(mcc.auto_merge_enabled("lv_game_pc1", self.paths.clone_state_dir))

        rc, payload = self._run_cli(["clone-whitelist"])
        self.assertEqual(rc, 0)
        self.assertEqual(payload["whitelist"]["entries"], list(mcc.DEFAULT_WHITELIST))

        with patch.object(nc, "run_capture", side_effect=fake_run):
            rc, payload = self._run_cli(
                [
                    "set-clone-whitelist",
                    "--entry",
                    "Data/Mods",
                    "--entry",
                    "hoyo",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(payload["whitelist"]["entries"], ["Data/Mods", "hoyo"])
        self.assertEqual(
            mcc.whitelist_entries(self.paths.clone_state_dir), ["Data/Mods", "hoyo"]
        )

        rc, payload = self._run_cli(
            ["set-clone-whitelist", "--entry", "../escape"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(payload["code"], "VALIDATION_ERROR")

        rc, payload = self._run_cli(["cancel-scan-clone-changes", "--clone", "lv_game_pc1"])
        self.assertEqual(rc, 0)
        self.assertFalse(payload["cancelled"])

        # State + report commands are read-only and report decoded summaries.
        mcc.save_report(
            "lv_game_pc1",
            {
                "scanned_at": time.time(),
                "files": [
                    {"path": "Data/a.pak", "status": "eligible", "size": 5},
                    {"path": "Data/b.exe", "status": "blocked", "size": 6},
                ],
                "roots": ["Data"],
            },
            self.paths.clone_state_dir,
        )
        rc, payload = self._run_cli(["clone-changes", "--clone", "lv_game_pc1"])
        self.assertEqual(rc, 0)
        self.assertTrue(payload["clones"][0]["protection"]["enabled"])
        self.assertEqual(payload["clones"][0]["report"]["eligible_count"], 1)

        rc, payload = self._run_cli(["clone-changes-report", "--clone", "lv_game_pc1"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(payload["report"]["files"]), 2)
        self.assertEqual(payload["summary"]["blocked_count"], 1)

        # Async scan unit.
        recorded.clear()
        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_run),
        ):
            rc, payload = self._run_cli(
                ["scan-clone-changes", "--clone", "lv_game_pc1", "--roots", "Data"]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(payload["unit"], "nas-clone-changes-manual.service")
        run_cmd = next(c for c in recorded if c[0] == "systemd-run")
        self.assertTrue(any(part.endswith("merge_clone_changes.py") for part in run_cmd))
        self.assertIn("scan", run_cmd)
        self.assertIn("--roots", run_cmd)
        self.assertIn("Data", run_cmd)
        self.assertIn("--state-dir", run_cmd)

        # A scan without explicit roots scans the whole clone.
        recorded.clear()
        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_run),
        ):
            rc, payload = self._run_cli(["scan-clone-changes", "--clone", "lv_game_pc1"])
        self.assertEqual(rc, 0)
        run_cmd = next(c for c in recorded if c[0] == "systemd-run")
        self.assertNotIn("--roots", run_cmd)

        # Stop is accepted only while a scan run token is registered.
        with mcc.scan_run("lv_game_pc1", self.paths.clone_state_dir) as token:
            rc, payload = self._run_cli(
                ["cancel-scan-clone-changes", "--clone", "lv_game_pc1"]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(payload["cancelled"])
            self.assertTrue(
                mcc.scan_cancel_requested(
                    "lv_game_pc1", token, self.paths.clone_state_dir
                )
            )

        # Async merge unit re-validates and forwards paths via --paths-file (never huge argv).
        recorded.clear()
        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_run),
        ):
            rc, payload = self._run_cli(
                [
                    "merge-clone-changes",
                    "--clone",
                    "lv_game_pc1",
                    "--path",
                    "Data/a.pak",
                    "--path",
                    "Data/sub",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(payload["path_count"], 2)
        run_cmd = next(c for c in recorded if c[0] == "systemd-run")
        self.assertIn("merge", run_cmd)
        self.assertNotIn("--path", run_cmd)
        self.assertIn("--paths-file", run_cmd)
        paths_file_idx = run_cmd.index("--paths-file") + 1
        written_paths = json.loads(Path(run_cmd[paths_file_idx]).read_text(encoding="utf-8"))
        self.assertEqual(written_paths, ["Data/a.pak", "Data/sub"])

        # --paths-stdin supports large selections (e.g. 6000+ game update files) without argv bloat.
        recorded.clear()
        many_paths = [f"Games/PGR/asset_{i:05d}.ab" for i in range(6000)]
        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_run),
            patch.object(api.sys, "stdin", io.StringIO(json.dumps(many_paths))),
        ):
            rc, payload = self._run_cli(
                [
                    "merge-clone-changes",
                    "--clone",
                    "lv_game_pc1",
                    "--paths-stdin",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(payload["path_count"], 6000)
        self.assertEqual(payload["paths"], [])
        run_cmd = next(c for c in recorded if c[0] == "systemd-run")
        self.assertIn("--paths-file", run_cmd)
        self.assertNotIn("--path", run_cmd)
        paths_file_idx = run_cmd.index("--paths-file") + 1
        written_many = json.loads(Path(run_cmd[paths_file_idx]).read_text(encoding="utf-8"))
        self.assertEqual(written_many, many_paths)

        # Traversal is rejected before anything is launched.
        recorded.clear()
        with patch.object(nc, "run_capture", side_effect=fake_run):
            rc, payload = self._run_cli(
                [
                    "merge-clone-changes",
                    "--clone",
                    "lv_game_pc1",
                    "--path",
                    "../etc/passwd",
                ]
            )
        self.assertEqual(rc, 2)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "VALIDATION_ERROR")
        self.assertFalse(any(c[0] == "systemd-run" for c in recorded))

        # Discard clears the hold and launches a disconnect + refresh.
        mcc.set_hold("lv_game_pc1", 1800.0, base=self.paths.clone_state_dir)
        recorded.clear()
        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_run),
        ):
            rc, payload = self._run_cli(["discard-clone-changes", "--clone", "lv_game_pc1"])
        self.assertEqual(rc, 0)
        self.assertTrue(payload["hold_cleared"])
        run_cmd = next(c for c in recorded if c[0] == "systemd-run")
        self.assertIn("--discard", run_cmd)
        self.assertIn("--disconnect-clients", run_cmd)
        # The transient unit performs the actual clear; this fake launch does not run it.
        self.assertTrue(mcc.get_hold("lv_game_pc1", self.paths.clone_state_dir)["exists"])

        # Status summary exposes the new per-clone section for the UI.
        rc, payload = self._run_cli(["status"])
        self.assertEqual(rc, 0)
        self.assertIn("clone_changes", payload)
        self.assertEqual(
            payload["clone_changes"]["clones"][0]["clone"], "lv_game_pc1"
        )
        self.assertTrue(payload["clone_changes"]["clones"][0]["auto_merge"]["enabled"])
        self.assertEqual(
            payload["clone_changes"]["whitelist"]["entries"], ["Data/Mods", "hoyo"]
        )
        self.assertIn("master_state", payload["clone_changes"])
        self.assertIn("win_redirects", payload["clone_changes"])

        # Smart auto-merge master-state & Windows redirect API endpoints.
        rc, ms_payload = self._run_cli(["clone-master-state"])
        self.assertEqual(rc, 0)
        self.assertEqual(ms_payload["master_state"]["master_gen"], 0)

        rc, wr_payload = self._run_cli(["win-redirects"])
        self.assertEqual(rc, 0)
        self.assertEqual(wr_payload["redirects"]["source"], "default")

        custom_redirects = json.dumps(
            [
                {
                    "id": "wuwa_pso",
                    "kind": "shader_cache",
                    "master_rel_path": "SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/PSO",
                    "windows_target": r"C:\GameData\WuWa\PSO",
                    "seed_defaults": False,
                }
            ]
        )
        with patch.object(api.sys, "stdin", io.StringIO(custom_redirects)):
            rc, set_wr = self._run_cli(["set-win-redirects", "--entries-stdin"])
        self.assertEqual(rc, 0)
        self.assertEqual(set_wr["redirects"]["source"], "custom")
        self.assertEqual(len(set_wr["redirects"]["entries"]), 1)

        rc, scripts_payload = self._run_cli(["win-redirect-scripts", "--drive", "D:"])
        self.assertEqual(rc, 0)
        self.assertEqual(scripts_payload["drive"], "D:")
        self.assertIn("mklink /J", scripts_payload["master_setup_ps1"])
        self.assertIn(".nas_redirects.json", scripts_payload["client_bootstrap_ps1"])

        rc, reset_wr = self._run_cli(["set-win-redirects", "--reset"])
        self.assertEqual(rc, 0)
        self.assertEqual(reset_wr["redirects"]["source"], "default")

    def test_logs_and_journal_security_and_behavior(self) -> None:
        log1 = self.log_dir / "update-2026-12-09-040000.log"
        log_steam = self.log_dir / "steam-update-2026-12-09-041000.log"
        log_hoyo = self.log_dir / "hoyo-update-2026-12-09-042000.log"
        log_vm = self.log_dir / "vm-update-2026-12-09-040000.log"
        log2 = self.log_dir / "refresh-2026-12-09-050000.log"
        other_file = self.tmp_path / "secret.log"
        other_file.write_text("secret\n", encoding="utf-8")
        symlink_log = self.log_dir / "escape.log"
        symlink_log.symlink_to(other_file)
        (self.log_dir / "ignored.txt").write_text("not a log\n", encoding="utf-8")

        log1.write_text("line1\nline2\nline3\n", encoding="utf-8")
        log_steam.write_text("s1\n", encoding="utf-8")
        log_hoyo.write_text("h1\n", encoding="utf-8")
        log_vm.write_text("v1\n", encoding="utf-8")
        log2.write_text("r1\nr2\n", encoding="utf-8")
        os.utime(log1, (1000, 1000))
        os.utime(log_vm, (1100, 1100))
        os.utime(log_steam, (1200, 1200))
        os.utime(log_hoyo, (1300, 1300))
        os.utime(log2, (2000, 2000))

        rc, list_payload = self._run_cli(["list-logs"])
        self.assertEqual(rc, 0)
        names = [f["name"] for f in list_payload["files"]]
        self.assertEqual(
            names,
            [
                "refresh-2026-12-09-050000.log",
                "hoyo-update-2026-12-09-042000.log",
                "steam-update-2026-12-09-041000.log",
                "vm-update-2026-12-09-040000.log",
                "update-2026-12-09-040000.log",
            ],
        )
        self.assertEqual(list_payload["files"][0]["kind"], "refresh")
        self.assertEqual(list_payload["files"][1]["kind"], "update")
        self.assertEqual(list_payload["files"][2]["kind"], "update")
        self.assertEqual(list_payload["files"][3]["kind"], "update")
        self.assertEqual(list_payload["files"][4]["kind"], "update")

        rc_read, read_payload = self._run_cli(
            ["read-log", "--name", "update-2026-12-09-040000.log", "--tail", "2"]
        )
        self.assertEqual(rc_read, 0)
        self.assertTrue(read_payload["truncated"])
        self.assertEqual(read_payload["lines"], 2)
        self.assertEqual(read_payload["content"], "line2\nline3")

        # Reject traversal & symlink escape
        for bad_name in ("../secret.log", "sub/a.log", "escape.log", "nope.txt"):
            rc_bad, bad_payload = self._run_cli(
                ["--cockpit", "read-log", "--name", bad_name]
            )
            self.assertEqual(rc_bad, 0)
            self.assertFalse(bad_payload["ok"])
            self.assertEqual(bad_payload["code"], "VALIDATION_ERROR")

        # Journal allowlist enforcement
        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/journalctl"),
            patch.object(nc, "run_capture", return_value=_cp(0, stdout="Dec 09 log line\n")),
        ):
            rc_j, j_payload = self._run_cli(
                ["journal", "--unit", "nas-game-updater-steam.service", "--lines", "50"]
            )
        self.assertEqual(rc_j, 0)
        self.assertEqual(j_payload["content"], "Dec 09 log line")

        rc_bad_j, bad_j_payload = self._run_cli(
            ["--cockpit", "journal", "--unit", "sshd.service"]
        )
        self.assertEqual(rc_bad_j, 0)
        self.assertFalse(bad_j_payload["ok"])
        self.assertEqual(bad_j_payload["code"], "VALIDATION_ERROR")

    def test_install_cockpit_script_modes(self) -> None:
        installer = COCKPIT_DIR / "install_cockpit.sh"
        dest_copy = self.tmp_path / "cockpit_copy"
        dest_link = self.tmp_path / "cockpit_link"

        p_print = subprocess.run(
            [str(installer), "--print"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_print.returncode, 0, p_print.stderr)
        self.assertIn("plugin-config.json", p_print.stdout)

        env = os.environ.copy()
        env["DEST_DIR"] = str(dest_copy)
        p_install = subprocess.run(
            [str(installer)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_install.returncode, 0, p_install.stderr)
        for fname in (
            "manifest.json",
            "index.html",
            "styles.css",
            "helpers.js",
            "app.js",
            "plugin-config.json",
        ):
            f = dest_copy / fname
            self.assertTrue(f.is_file(), f"Missing installed file: {fname}")
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o644)

        cfg = json.loads((dest_copy / "plugin-config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["repoDir"], str(REPO_DIR))
        self.assertEqual(cfg["apiScript"], str(COCKPIT_DIR / "nas_cockpit_api.py"))

        # Remove copy dir
        p_rm = subprocess.run(
            [str(installer), "--remove"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_rm.returncode, 0, p_rm.stderr)
        self.assertFalse(dest_copy.exists())

        # Symlink install leaves cockpit/ clean
        env["DEST_DIR"] = str(dest_link)
        p_sym = subprocess.run(
            [str(installer), "--symlink"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_sym.returncode, 0, p_sym.stderr)
        self.assertTrue(dest_link.is_symlink())
        self.assertEqual(dest_link.resolve(), COCKPIT_DIR.resolve())
        self.assertFalse((COCKPIT_DIR / "plugin-config.json").exists())

        p_rm_sym = subprocess.run(
            [str(installer), "--remove"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_rm_sym.returncode, 0, p_rm_sym.stderr)
        self.assertFalse(dest_link.exists())

    def test_cockpit_manifest_and_strict_csp_html(self) -> None:
        manifest = json.loads((COCKPIT_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], 0)
        self.assertIn("cockpit", manifest["requires"])
        self.assertEqual(manifest["menu"]["index"]["path"], "index.html")
        self.assertEqual(manifest["menu"]["index"]["label"], "NAS Game Updater")

        html_src = (COCKPIT_DIR / "index.html").read_text(encoding="utf-8")
        checker = _StrictCspHtmlChecker()
        checker.feed(html_src)
        checker.close()
        self.assertEqual(checker.violations, [])
        self.assertNotIn("<img", html_src.lower())

        app_src = (COCKPIT_DIR / "app.js").read_text(encoding="utf-8")
        self.assertNotIn('createElement("img")', app_src)

    def test_search_steam_and_hoyo_catalog(self) -> None:
        fake_store = [{"appid": "730", "name": "Counter-Strike 2", "price": "Free"}]
        with patch.object(api.mg, "search_steam_store", return_value=fake_store):
            rc, payload = self._run_cli(["search-steam", "--query", "Counter-Strike"])
        self.assertEqual(rc, 0)
        self.assertEqual(payload["items"], fake_store)

        rc_empty, empty_payload = self._run_cli(["--cockpit", "search-steam", "--query", "   "])
        self.assertEqual(rc_empty, 0)
        self.assertFalse(empty_payload["ok"])
        self.assertEqual(empty_payload["code"], "VALIDATION_ERROR")

        from hoyo_nas.api import BranchInfo, RemoteGameCatalogEntry

        fake_entry = RemoteGameCatalogEntry(
            region="OSREL",
            game_id="g1",
            biz="nap_global",
            name="Zenless Zone Zero",
            exe_file_name="ZenlessZoneZero.exe",
            default_install_dir="ZenlessZoneZero Game",
            audio_pkg_scan_dir="",
            main_branch=BranchInfo("main", "p1", "pw", "1.7.0"),
            pre_download_branch=None,
        )
        with patch.object(api.HoyoApiClient, "fetch_catalog", return_value=[fake_entry]):
            rc_cat, cat_payload = self._run_cli(["hoyo-catalog", "--regions", "osrel"])
        self.assertEqual(rc_cat, 0)
        self.assertEqual(cat_payload["regions"], ["OSREL"])
        self.assertEqual(cat_payload["games"][0]["biz"], "nap_global")
        self.assertEqual(cat_payload["games"][0]["live_version"], "1.7.0")

    def test_zfs_tuning_shrink_restore_wrap_zfs_errors(self) -> None:
        for action, fn_name in (
            ("shrink-now", "shrink_arc_before_vm_start"),
            ("restore-now", "restore_arc_after_vm_stop"),
        ):
            args = argparse.Namespace(
                action=action, dry_run=True, vm_mb=1024, daytime_mb=2048,
                params_json="", persist_modprobe=False,
            )
            with (
                patch.object(api.zb, fn_name, side_effect=api.zb.ZfsError("ZFS_ERROR", "zfs failed")),
                self.assertRaises(api.ApiError) as ctx,
            ):
                api.cmd_storage_zfs_tuning(self.paths, args)
            self.assertEqual(ctx.exception.code, "ZFS_ERROR")
            self.assertIn("zfs failed", ctx.exception.message)

    def test_is_pid_alive_rejects_booleans_and_recognizes_current_pid(self) -> None:
        self.assertFalse(api._is_pid_alive(True))
        self.assertFalse(api._is_pid_alive(False))
        self.assertFalse(api._is_pid_alive(0))
        self.assertFalse(api._is_pid_alive(-5))
        self.assertTrue(api._is_pid_alive(os.getpid()))

    def test_maintenance_config_uses_explicit_storage_backend(self) -> None:
        paths = replace(self.paths, storage_backend="zfs", vg="zpool_games")
        cfg = api._maintenance_config(paths)
        self.assertEqual(cfg.storage_backend, "zfs")

    def test_call_cs_with_backend_checks_signature_without_swallowing_typeerror(self) -> None:
        calls: list[str | None] = []

        def accepts(x: str, *, backend: str | None = None) -> tuple[str, str | None]:
            calls.append(backend)
            return x, backend

        def fixed(x: str) -> str:
            return x

        def internal_error(*, backend: str | None = None) -> None:
            calls.append(backend)
            raise TypeError("internal failure")

        self.assertEqual(
            api._call_cs_with_backend(accepts, "a", storage_backend="zfs"), ("a", "zfs")
        )
        self.assertEqual(api._call_cs_with_backend(fixed, "b", storage_backend="zfs"), "b")
        with self.assertRaisesRegex(TypeError, "internal failure"):
            api._call_cs_with_backend(internal_error, storage_backend="zfs")
        self.assertEqual(calls, ["zfs", "zfs"])

    def test_fco_status_detects_umu_run_in_run_as_user_home(self) -> None:
        fake_home = self.tmp_path / "home"
        umu_bin = fake_home / ".local" / "bin" / "umu-run"
        umu_bin.parent.mkdir(parents=True)
        umu_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        env_file = self.tmp_path / "empty.env"
        env_file.write_text("", encoding="utf-8")
        paths = replace(self.paths, env_file=env_file, run_as_user="nasuser")
        with (
            patch.object(api.nc, "lookup_user_info", return_value=(1000, 1000, str(fake_home))),
            patch.object(api.shutil, "which", return_value=None),
            patch.object(api.nc, "build_base_env", return_value={"PATH": ""}),
            patch.dict(os.environ, {"FCO_WINE_RUNTIME": "auto", "FCO_WINE_PREFIX": ""}, clear=False),
        ):
            st = api._collect_fco_status(paths)
        self.assertTrue(st["wine"]["tools"]["umu"])
        self.assertTrue(st["wine"]["runtime_ready"])

    def test_single_clone_commands_reject_multiple_clone_names(self) -> None:
        cases = [
            ["add-clone", "--clone", "lv_game_pc1,lv_game_pc2"],
            ["remove-clone", "--clone", "lv_game_pc1,lv_game_pc2"],
            ["set-target-iqn", "--target", "lv_game_pc1,lv_game_pc2", "--iqn", "iqn.2026-01.lan.nas:pc"],
            ["set-clone-initiator", "--clone", "lv_game_pc1,lv_game_pc2"],
        ]
        for argv in cases:
            rc, payload = self._run_cli(argv)
            self.assertEqual(rc, 2, msg=(argv, payload))
            self.assertEqual(payload.get("code"), "VALIDATION_ERROR", msg=(argv, payload))

    def test_sync_master_redirects_uses_orchestrator_config_with_env(self) -> None:
        env_file = self.tmp_path / ".env"
        env_file.write_text(
            "NAS_HOYO_SUBDIR=myhoyo\nNAS_STEAM_SUBDIR=MySteam\nNAS_GARENA_SUBDIR=9999\n",
            encoding="utf-8",
        )
        paths = replace(
            self.paths,
            env_file=env_file,
            storage_backend="zfs",
            vg="zpool_games",
        )
        captured: dict[str, object] = {}
        mount_root = self.tmp_path

        class FakeQuiesce:
            def __init__(self, cfg, _logger) -> None:
                captured["cfg"] = cfg

            def __enter__(self):
                return self

            def __exit__(self, *_args) -> None:
                pass

        class FakeMount:
            def __init__(self, _cfg, _logger, *, read_only: bool = False) -> None:
                self.read_only = read_only

            def __enter__(self) -> Path:
                return mount_root

            def __exit__(self, *_args) -> None:
                pass

        with (
            patch.object(api.mm, "is_managed", return_value=False),
            patch.object(api.nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(api.cs, "MasterIscsiQuiesce", FakeQuiesce),
            patch.object(api.uag, "MasterVolumeMount", FakeMount),
            patch.object(api.wr, "get_redirects", return_value={"entries": []}),
            patch.object(api.wr, "sync_master_manifest", return_value=True),
        ):
            self.assertTrue(api._sync_master_redirects_best_effort(paths))

        cfg = captured["cfg"]
        self.assertEqual(type(cfg).__name__, "OrchestratorConfig")
        self.assertEqual(cfg.hoyo_subdir, "myhoyo")
        self.assertEqual(cfg.steam_subdir, "MySteam")
        self.assertEqual(cfg.garena_subdir, "9999")
        self.assertEqual(cfg.storage_backend, "zfs")

    def test_scan_games_readonly_mount_and_offline_fallback(self) -> None:
        mnt = self.tmp_path / "mnt_scan"
        steamapps = mnt / "SteamLibrary" / "steamapps"
        steamapps.mkdir(parents=True)
        (steamapps / "appmanifest_730.acf").write_text(
            '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"Counter-Strike 2"\n'
            '\t"installdir"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"100"\n'
            '\t"SizeOnDisk"\t\t"1073741824"\n}\n',
            encoding="utf-8",
        )
        hoyo_game = mnt / "hoyo" / "ZenlessZoneZero Game"
        hoyo_game.mkdir(parents=True)
        (hoyo_game / "config.ini").write_text(
            "[General]\r\ngame_version=1.6.0\r\n", encoding="utf-8"
        )
        (hoyo_game / ".hoyo_nas_meta.json").write_text(
            json.dumps(
                {
                    "biz": "nap_global",
                    "region": "OSREL",
                    "game_id": "g1",
                    "name": "Zenless Zone Zero",
                    "audio_langs": ["ja-jp", "en-us"],
                }
            ),
            encoding="utf-8",
        )

        mount_modes: list[bool] = []

        class FakeMasterIscsi:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args) -> None:
                pass

        class FakeReadOnlyMount:
            def __init__(self, _cfg, _logger, *, read_only: bool = False) -> None:
                mount_modes.append(read_only)

            def __enter__(self) -> Path:
                return mnt

            def __exit__(self, *_args) -> None:
                pass

        from hoyo_nas.api import BranchInfo, HoyoApiError, RemoteGameCatalogEntry

        fake_entry = RemoteGameCatalogEntry(
            region="OSREL",
            game_id="g1",
            biz="nap_global",
            name="Zenless Zone Zero",
            exe_file_name="ZenlessZoneZero.exe",
            default_install_dir="ZenlessZoneZero Game",
            audio_pkg_scan_dir="",
            main_branch=BranchInfo("main", "p1", "pw", "1.7.0"),
            pre_download_branch=None,
        )

        with (
            patch.object(nc, "run_capture", return_value=_cp(0, stdout="")),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(api.HoyoApiClient, "fetch_catalog", return_value=[fake_entry]),
            patch.object(cs, "MasterIscsiQuiesce", FakeMasterIscsi),
            patch.object(api.uag, "MasterVolumeMount", FakeReadOnlyMount),
        ):
            rc, payload = self._run_cli(["scan-games", "--regions", "OSREL"])

        self.assertEqual(rc, 0)
        self.assertEqual(mount_modes, [True])
        self.assertEqual(payload["steam"][0]["appid"], "730")
        self.assertEqual(payload["steam"][0]["size_on_disk"], 1073741824)
        self.assertTrue(payload["hoyo"][0]["installed"])
        self.assertEqual(payload["hoyo"][0]["local_version"], "1.6.0")
        self.assertEqual(payload["hoyo"][0]["live_version"], "1.7.0")
        self.assertEqual(payload["hoyo"][0]["action"], "UPDATE_AVAILABLE")
        self.assertEqual(payload["hoyo"][0]["audio_langs"], ["en-us", "ja-jp"])

        # Offline catalog failure still returns local Steam & HoYo games with catalog_warning
        with (
            patch.object(nc, "run_capture", return_value=_cp(0, stdout="")),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(
                api.HoyoApiClient, "fetch_catalog", side_effect=HoyoApiError("offline")
            ),
            patch.object(cs, "MasterIscsiQuiesce", FakeMasterIscsi),
            patch.object(api.uag, "MasterVolumeMount", FakeReadOnlyMount),
        ):
            rc_off, off_payload = self._run_cli(["scan-games"])

        self.assertEqual(rc_off, 0)
        self.assertIn("offline", off_payload["catalog_warning"])
        self.assertEqual(len(off_payload["steam"]), 1)
        self.assertEqual(off_payload["hoyo"][0]["biz"], "nap_global")
        self.assertEqual(off_payload["hoyo"][0]["action"], "OFFLINE")

        # Rejects scan when tiny10 is RUNNING
        with (
            patch.object(nc, "run_capture", return_value=_cp(0, stdout="")),
            patch.object(nc, "get_incus_vm_state", return_value="RUNNING"),
        ):
            rc_busy, busy_payload = self._run_cli(["--cockpit", "scan-games"])
        self.assertEqual(rc_busy, 0)
        self.assertFalse(busy_payload["ok"])
        self.assertEqual(busy_payload["code"], "MASTER_BUSY")

    def test_game_install_uninstall_async_launchers_and_status(self) -> None:
        recorded: list[list[str]] = []

        def fake_run(cmd: list[str], env=None, timeout=None):
            recorded.append(list(cmd))
            if cmd[:2] == ["systemctl", "show"]:
                return _cp(
                    0,
                    stdout=(
                        "Id=nas-game-manager-manual.service\n"
                        "LoadState=loaded\n"
                        "ActiveState=inactive\n"
                        "SubState=dead\n"
                    ),
                )
            return _cp(0, stdout="")

        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_run),
        ):
            rc_is, p_is = self._run_cli(
                [
                    "install-steam",
                    "--appid",
                    "570,476580",
                    "--branch",
                    "public",
                    "--validate",
                    "--refresh-clones",
                ]
            )
            rc_us, p_us = self._run_cli(
                ["uninstall-steam", "--appid", "730", "--no-refresh-clones"]
            )
            rc_ih, p_ih = self._run_cli(
                [
                    "install-hoyo",
                    "--biz",
                    "nap_global",
                    "--audio",
                    "jp,en",
                    "--regions",
                    "OSREL",
                    "--no-refresh-clones",
                ]
            )
            rc_uh, p_uh = self._run_cli(
                [
                    "uninstall-hoyo",
                    "--biz",
                    "nap_global",
                    "--regions",
                    "OSREL",
                    "--refresh-clones",
                ]
            )

        self.assertEqual((rc_is, rc_us, rc_ih, rc_uh), (0, 0, 0, 0))
        self.assertEqual(p_is["unit"], "nas-game-manager-manual.service")
        self.assertEqual(p_us["appid"], "730")
        self.assertEqual(p_ih["audio"], ["en-us", "ja-jp"])
        self.assertEqual(p_uh["biz"], "nap_global")

        run_cmds = [c for c in recorded if c[0] == "systemd-run"]
        self.assertEqual(len(run_cmds), 4)
        self.assertIn("--install-steam", run_cmds[0])
        self.assertIn("570,476580", run_cmds[0])
        self.assertIn("--validate", run_cmds[0])
        self.assertIn("--refresh-clones", run_cmds[0])

        self.assertIn("--uninstall-steam", run_cmds[1])
        self.assertIn("730", run_cmds[1])
        self.assertIn("--no-refresh-clones", run_cmds[1])
        self.assertIn("--property=TimeoutStartSec=infinity", run_cmds[1])
        self.assertNotIn("--property=TimeoutStartSec=0", run_cmds[1])

        self.assertIn("--install-hoyo", run_cmds[2])
        self.assertIn("en-us,ja-jp", run_cmds[2])

        self.assertIn("--uninstall-hoyo", run_cmds[3])
        self.assertIn("nap_global", run_cmds[3])

        # Reject uninstalling 228980
        rc_bad, p_bad = self._run_cli(
            ["--cockpit", "uninstall-steam", "--appid", "228980"]
        )
        self.assertEqual(rc_bad, 0)
        self.assertEqual(p_bad["code"], "VALIDATION_ERROR")

        # Active nas-game-manager-manual.service blocks new installs and shows in status
        def active_mgr_run(cmd: list[str], env=None, timeout=None):
            if cmd[:2] == ["systemctl", "show"]:
                return _cp(
                    0,
                    stdout=(
                        "Id=nas-game-manager-manual.service\n"
                        "LoadState=loaded\n"
                        "ActiveState=activating\n"
                        "SubState=start\n"
                        "MainPID=5555\n"
                    ),
                )
            return _cp(0, stdout="Dec 10 manager log\n")

        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemctl"),
            patch.object(nc, "run_capture", side_effect=active_mgr_run),
            patch.object(nc, "get_lv_info", return_value=None),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(cs, "verify_master_quiescent"),
            patch.object(cs, "get_clone_serving_statuses", return_value={}),
        ):
            rc_st, st_payload = self._run_cli(["status"])
            rc_busy, busy_payload = self._run_cli(
                ["--cockpit", "install-steam", "--appid", "730"]
            )
            rc_j, j_payload = self._run_cli(
                ["journal", "--unit", "nas-game-manager-manual.service", "--lines", "20"]
            )

        self.assertEqual(rc_st, 0)
        self.assertTrue(st_payload["active_job"]["running"])
        self.assertEqual(st_payload["active_job"]["unit"], "nas-game-manager-manual.service")
        self.assertEqual(st_payload["active_job"]["kind"], "manage")
        self.assertEqual(rc_busy, 0)
        self.assertEqual(busy_payload["code"], "LOCK_BUSY")
        self.assertEqual(rc_j, 0)
        self.assertIn("manager log", j_payload["content"])

    def test_status_idle_master_lio_quiescent_and_set_master_expose(self) -> None:
        # 1. Idle LIO backstore on lv_game_master with tiny10 STOPPED -> master.quiescent = True
        idle_iscsi = {
            "exposed": True,
            "state": "EXPOSED",
            "backstores": ["block/game-master"],
            "targets": ["iqn.2026-11.lan.nas:game-master/tpg1"],
            "active_sessions": [],
            "has_saved_backup": True,
            "saved_backstores": ["block/game-master"],
            "saved_targets": ["iqn.2026-11.lan.nas:game-master/tpg1"],
            "backup_file": str(self.tmp_path / "master_lio_backup.json"),
            "can_expose": False,
            "can_unexpose": True,
        }
        only_lio_holders = nc.OpenLvHolders(
            lio_backstores=[("iblock_3/game-master", "/dev/vg_raid0/lv_game_master")]
        )

        with (
            patch.object(api.shutil, "which", return_value=None),
            patch.object(nc, "get_lv_info", return_value=None),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(cs, "get_master_iscsi_status", return_value=idle_iscsi),
            patch.object(
                cs,
                "verify_master_quiescent",
                side_effect=nc.SafetyAbortError("Master LV is open via LIO"),
            ),
            patch.object(cs, "inspect_lv_holders", return_value=only_lio_holders),
            patch.object(cs, "get_clone_serving_statuses", return_value={}),
        ):
            rc_idle, st_idle = self._run_cli(["status"])

        self.assertEqual(rc_idle, 0)
        self.assertTrue(st_idle["master"]["quiescent"])
        self.assertEqual(st_idle["master"]["iscsi"]["state"], "EXPOSED")
        self.assertIn("auto-detached", st_idle["master"]["detail"])

        # 2. Active iSCSI session on lv_game_master -> master.quiescent = False
        active_iscsi = dict(idle_iscsi)
        active_iscsi["state"] = "ACTIVE"
        active_iscsi["active_sessions"] = ["iqn.2026-11.lan.nas:game-master/tpg1 (dynamic:admin)"]
        active_iscsi["can_unexpose"] = False

        with (
            patch.object(api.shutil, "which", return_value=None),
            patch.object(nc, "get_lv_info", return_value=None),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(cs, "get_master_iscsi_status", return_value=active_iscsi),
            patch.object(
                cs,
                "verify_master_quiescent",
                side_effect=nc.SafetyAbortError("Master LV is open via LIO"),
            ),
            patch.object(cs, "get_clone_serving_statuses", return_value={}),
        ):
            rc_act, st_act = self._run_cli(["status"])

        self.assertEqual(rc_act, 0)
        self.assertFalse(st_act["master"]["quiescent"])
        self.assertEqual(st_act["master"]["iscsi"]["state"], "ACTIVE")
        self.assertIn("active iSCSI session", st_act["master"]["detail"])

        # 3. set-master-expose delegates under ExclusiveLock and handles errors cleanly
        unexp_iscsi = dict(idle_iscsi, exposed=False, state="UNEXPOSED", can_expose=True, can_unexpose=False)
        with (
            patch.object(api.shutil, "which", return_value=None),
            patch.object(
                cs,
                "unexpose_master_lio",
                return_value={"changed": True, "exposed": False, "detail": "Unexposed cleanly"},
            ) as mock_unexp,
            patch.object(cs, "get_master_iscsi_status", return_value=unexp_iscsi),
        ):
            rc_u, p_u = self._run_cli(["set-master-expose", "--expose", "false"])
        self.assertEqual(rc_u, 0)
        self.assertTrue(p_u["ok"])
        self.assertFalse(p_u["exposed"])
        mock_unexp.assert_called_once()

        with (
            patch.object(api.shutil, "which", return_value=None),
            patch.object(
                cs,
                "expose_master_lio",
                return_value={"changed": True, "exposed": True, "detail": "Exposed cleanly"},
            ) as mock_exp,
            patch.object(cs, "get_master_iscsi_status", return_value=idle_iscsi),
        ):
            rc_e, p_e = self._run_cli(["set-master-expose", "--expose", "true"])
        self.assertEqual(rc_e, 0)
        self.assertTrue(p_e["ok"])
        self.assertTrue(p_e["exposed"])
        mock_exp.assert_called_once()

        # SafetyAbortError -> MASTER_BUSY
        with (
            patch.object(api.shutil, "which", return_value=None),
            patch.object(
                cs,
                "expose_master_lio",
                side_effect=nc.SafetyAbortError("No saved LIO target backup found"),
            ),
        ):
            rc_mb, p_mb = self._run_cli(["--cockpit", "set-master-expose", "--expose", "true"])
        self.assertEqual(rc_mb, 0)
        self.assertEqual(p_mb["code"], "MASTER_BUSY")

        # Held lock -> LOCK_BUSY
        lock = nc.ExclusiveLock(self.lock_file)
        self.assertTrue(lock.acquire())
        try:
            with patch.object(api.shutil, "which", return_value=None):
                rc_lk, p_lk = self._run_cli(["--cockpit", "set-master-expose", "--expose", "false"])
        finally:
            lock.release()
        self.assertEqual(rc_lk, 0)
        self.assertEqual(p_lk["code"], "LOCK_BUSY")

        # Permission denied when non-root without NAS_ALLOW_NONROOT_TEST
        if os.geteuid() != 0:
            rc_perm, p_perm = self._run_cli(
                ["--cockpit", "set-master-expose", "--expose", "false"],
                allow_nonroot=False,
            )
            self.assertEqual(rc_perm, 0)
            self.assertEqual(p_perm["code"], "PERMISSION_DENIED")

    def test_browse_steam_f2p_and_steam_dlcs(self) -> None:
        fake_browse = {
            "query": "dota",
            "free_only": True,
            "sort": "reviews",
            "tag": "strategy",
            "start": 25,
            "count": 10,
            "total_count": 40,
            "has_more": True,
            "items": [
                {
                    "appid": "570",
                    "name": "Dota 2",
                    "price": "Free",
                    "is_free": True,
                    "release_date": "9 Jul, 2013",
                    "review_summary": "Very Positive (82%)",
                }
            ],
        }
        with patch.object(api.steam_store, "browse_steam_games", return_value=fake_browse) as mock_b:
            rc, payload = self._run_cli(
                [
                    "browse-steam-f2p",
                    "--query",
                    "dota",
                    "--free-only",
                    "true",
                    "--sort",
                    "reviews",
                    "--tag",
                    "strategy",
                    "--start",
                    "25",
                    "--count",
                    "10",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["items"][0]["appid"], "570")
        mock_b.assert_called_once_with(
            query="dota",
            free_only=True,
            sort="reviews",
            tag="strategy",
            start=25,
            count=10,
        )

        # Validation checks
        rc_bad_sort, bad_sort = self._run_cli(["--cockpit", "browse-steam-f2p", "--sort", "bogus"])
        self.assertEqual(rc_bad_sort, 0)
        self.assertEqual(bad_sort["code"], "VALIDATION_ERROR")

        rc_bad_cnt, bad_cnt = self._run_cli(["--cockpit", "browse-steam-f2p", "--count", "99"])
        self.assertEqual(rc_bad_cnt, 0)
        self.assertEqual(bad_cnt["code"], "VALIDATION_ERROR")

        with patch.object(
            api.steam_store,
            "browse_steam_games",
            side_effect=api.steam_store.SteamStoreError("HTTP 429"),
        ):
            rc_err, err_payload = self._run_cli(["--cockpit", "browse-steam-f2p"])
        self.assertEqual(rc_err, 0)
        self.assertEqual(err_payload["code"], "STEAM_STORE_ERROR")

        # steam-dlcs
        fake_dlcs = {
            "appid": "570",
            "game_name": "Dota 2",
            "total_dlc_count": 3,
            "free_dlc_count": 1,
            "paid_dlc_count": 2,
            "free_only": True,
            "truncated_lookups": False,
            "warnings": [],
            "dlcs": [
                {
                    "appid": "476580",
                    "name": "Dota 2 - Vulkan support",
                    "price": "Free",
                    "is_free": True,
                    "installed": True,
                    "has_windows_depot": True,
                    "is_optional_dlc": True,
                    "windows_supported": True,
                }
            ],
        }
        with patch.object(api.steam_store, "fetch_steam_game_dlcs", return_value=fake_dlcs) as mock_d:
            rc_d, p_d = self._run_cli(
                ["steam-dlcs", "--appid", "570", "--installed-dlcs", "476580"]
            )
        self.assertEqual(rc_d, 0)
        self.assertTrue(p_d["ok"])
        self.assertEqual(p_d["dlcs"][0]["appid"], "476580")
        mock_d.assert_called_once_with("570", free_only=True, installed_dlcs=("476580",))

        with patch.object(api.steam_store, "fetch_steam_game_dlcs", return_value=fake_dlcs) as mock_d2:
            rc_d2, _p_d2 = self._run_cli(
                ["steam-dlcs", "--appid", "570", "--free-only", "false"]
            )
        self.assertEqual(rc_d2, 0)
        mock_d2.assert_called_once_with("570", free_only=False, installed_dlcs=())

        rc_bad_id, bad_id = self._run_cli(["--cockpit", "steam-dlcs", "--appid", "570,440"])
        self.assertEqual(rc_bad_id, 0)
        self.assertEqual(bad_id["code"], "VALIDATION_ERROR")

        with patch.object(
            api.steam_store,
            "fetch_steam_game_dlcs",
            side_effect=api.steam_store.SteamStoreError("Network error"),
        ):
            rc_de, de_payload = self._run_cli(["--cockpit", "steam-dlcs", "--appid", "570"])
        self.assertEqual(rc_de, 0)
        self.assertEqual(de_payload["code"], "STEAM_STORE_ERROR")

    def test_status_vm_metadata_vm_power_and_read_vm_log(self) -> None:
        fake_repo = self.tmp_path / "repo_vm"
        fco_dir = fake_repo / "fco"
        fco_dir.mkdir(parents=True)
        (fco_dir / "update-fco.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        (fco_dir / "10-12-26-040000.log").write_text(
            "[2026-12-10 04:00:00] Starting FC Online update\nSTATUS=NO_UPDATE\n",
            encoding="utf-8",
        )
        outside = self.tmp_path / "secret.log"
        outside.write_text("SECRET\n", encoding="utf-8")
        (fco_dir / "escape.log").symlink_to(outside)

        serial_log = self.tmp_path / "fco_vm_status.log"
        serial_log.write_bytes(b"Booting Windows...\r\x00\nSTATUS=UPDATED\r\n")

        custom_paths = api.ApiPaths(
            repo_dir=fake_repo,
            schedule_config=self.sched_cfg,
            watcher_config=self.watch_cfg,
            systemd_dir=self.systemd_dir,
            lock_file=self.lock_file,
            log_dir=self.log_dir,
            vg="vg_raid0",
            master_lv="lv_game_master",
            thinpool_lv="thinpool_game",
            vm_name="tiny10",
            mount_dir=self.tmp_path / "mnt",
            run_as_user="nasuser",
            python_bin=sys.executable,
            clone_state_dir=self.tmp_path / "clone-state",
            maintenance_state_dir=self.tmp_path / "maintenance-state",
            vm_status_log=serial_log,
        )

        with (
            patch.object(api.ApiPaths, "from_env", return_value=custom_paths),
            patch.object(api.shutil, "which", return_value=None),
            patch.object(nc, "get_lv_info", return_value=None),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(cs, "verify_master_quiescent"),
            patch.object(cs, "get_clone_serving_statuses", return_value={}),
            patch.object(
                cs,
                "get_master_iscsi_status",
                return_value={
                    "exposed": False,
                    "state": "UNEXPOSED",
                    "backstores": [],
                    "targets": [],
                    "active_sessions": [],
                    "has_saved_backup": False,
                    "saved_backstores": [],
                    "saved_targets": [],
                    "backup_file": str(self.tmp_path / "backup.json"),
                    "can_expose": False,
                    "can_unexpose": False,
                },
            ),
        ):
            rc_st, st_payload = self._run_cli(["status"])

        self.assertEqual(rc_st, 0)
        self.assertEqual(st_payload["system"]["vm_status_log"], str(serial_log))
        vm_info = st_payload["vm"]
        self.assertEqual(vm_info["name"], "tiny10")
        self.assertEqual(vm_info["state"], "STOPPED")
        self.assertTrue(vm_info["status_log_exists"])
        self.assertEqual([g["id"] for g in vm_info["games"]], ["fco"])
        self.assertTrue(vm_info["games"][0]["script_exists"])
        self.assertEqual([f["name"] for f in vm_info["logs"]], ["10-12-26-040000.log"])

        # read-vm-log serial (strips \r and \x00), missing serial, file, traversal guard
        with patch.object(api.ApiPaths, "from_env", return_value=custom_paths):
            rc_s, s_payload = self._run_cli(["read-vm-log", "--source", "serial"])
            serial_log.unlink()
            rc_miss, miss_payload = self._run_cli(["read-vm-log", "--source", "serial"])
            rc_f, f_payload = self._run_cli(
                ["read-vm-log", "--source", "file", "--name", "10-12-26-040000.log"]
            )
            rc_badf, badf_payload = self._run_cli(
                ["--cockpit", "read-vm-log", "--source", "file", "--name", "../secret.log"]
            )
            rc_sym, sym_payload = self._run_cli(
                ["--cockpit", "read-vm-log", "--source", "file", "--name", "escape.log"]
            )

        self.assertEqual(rc_s, 0)
        self.assertTrue(s_payload["exists"])
        self.assertNotIn("\r", s_payload["content"])
        self.assertNotIn("\x00", s_payload["content"])
        self.assertIn("STATUS=UPDATED", s_payload["content"])
        self.assertEqual(rc_miss, 0)
        self.assertFalse(miss_payload["exists"])
        self.assertEqual(rc_f, 0)
        self.assertIn("STATUS=NO_UPDATE", f_payload["content"])
        self.assertEqual(rc_badf, 0)
        self.assertEqual(badf_payload["code"], "VALIDATION_ERROR")
        self.assertEqual(rc_sym, 0)
        self.assertEqual(sym_payload["code"], "VALIDATION_ERROR")

        # vm-power start refuses when master LV is not strictly quiescent (e.g. exposed or mounted)
        with (
            patch.object(api.ApiPaths, "from_env", return_value=custom_paths),
            patch.object(api.shutil, "which", return_value=None),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(
                cs,
                "verify_master_quiescent",
                side_effect=nc.SafetyAbortError("Master LV open via LIO backstore"),
            ),
            patch.object(nc, "run_capture") as mock_incus_blocked,
        ):
            rc_blk, blk_payload = self._run_cli(["--cockpit", "vm-power", "--action", "start"])
        self.assertEqual(rc_blk, 0)
        self.assertEqual(blk_payload["code"], "MASTER_BUSY")
        mock_incus_blocked.assert_not_called()

        # vm-power start -> stop -> force-stop happy paths via build_user_command
        ran_vm_cmds: list[list[str]] = []

        def fake_user_cmd(cmd: list[str], run_as_user: str = "nasuser", **_kw):
            ran_vm_cmds.append(list(cmd))
            return list(cmd), {}

        with (
            patch.object(api.ApiPaths, "from_env", return_value=custom_paths),
            patch.object(api.shutil, "which", return_value=None),
            patch.object(nc, "get_incus_vm_state", side_effect=["STOPPED", "RUNNING"]),
            patch.object(cs, "verify_master_quiescent"),
            patch.object(nc, "build_user_command", side_effect=fake_user_cmd),
            patch.object(nc, "run_capture", return_value=_cp(0, "started", "")),
        ):
            rc_go, go_payload = self._run_cli(["vm-power", "--action", "start"])
        self.assertEqual(rc_go, 0)
        self.assertTrue(go_payload["changed"])
        self.assertEqual(go_payload["vm_state"], "RUNNING")
        self.assertEqual(ran_vm_cmds[-1], ["incus", "start", "tiny10"])

        with (
            patch.object(api.ApiPaths, "from_env", return_value=custom_paths),
            patch.object(api.shutil, "which", return_value=None),
            patch.object(nc, "get_incus_vm_state", side_effect=["RUNNING", "STOPPED"]),
            patch.object(nc, "build_user_command", side_effect=fake_user_cmd),
            patch.object(nc, "run_capture", return_value=_cp(0, "stopped", "")),
        ):
            rc_stp, stp_payload = self._run_cli(["vm-power", "--action", "force-stop"])
        self.assertEqual(rc_stp, 0)
        self.assertTrue(stp_payload["changed"])
        self.assertEqual(stp_payload["vm_state"], "STOPPED")
        self.assertEqual(ran_vm_cmds[-1], ["incus", "stop", "--force", "tiny10"])

        # Already stopped -> clean no-op
        with (
            patch.object(api.ApiPaths, "from_env", return_value=custom_paths),
            patch.object(api.shutil, "which", return_value=None),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "run_capture") as mock_noop,
        ):
            rc_np, np_payload = self._run_cli(["vm-power", "--action", "stop"])
        self.assertEqual(rc_np, 0)
        self.assertFalse(np_payload["changed"])
        mock_noop.assert_not_called()

        # Held lock -> LOCK_BUSY; non-root -> PERMISSION_DENIED
        lock = nc.ExclusiveLock(self.lock_file)
        self.assertTrue(lock.acquire())
        try:
            with (
                patch.object(api.ApiPaths, "from_env", return_value=custom_paths),
                patch.object(api.shutil, "which", return_value=None),
            ):
                rc_lk, lk_payload = self._run_cli(["--cockpit", "vm-power", "--action", "start"])
        finally:
            lock.release()
        self.assertEqual(rc_lk, 0)
        self.assertEqual(lk_payload["code"], "LOCK_BUSY")

        if os.geteuid() != 0:
            with patch.object(api.ApiPaths, "from_env", return_value=custom_paths):
                rc_perm, perm_payload = self._run_cli(
                    ["--cockpit", "vm-power", "--action", "start"],
                    allow_nonroot=False,
                )
            self.assertEqual(rc_perm, 0)
            self.assertEqual(perm_payload["code"], "PERMISSION_DENIED")

    def test_steam_branches_and_install_steam_beta_password(self) -> None:
        fake_branches = {
            "appid": "570",
            "resolved_appid": "570",
            "game_name": "Dota 2",
            "source": "webapi",
            "warnings": [],
            "branches": [
                {
                    "name": "public",
                    "buildid": "27217480",
                    "description": "",
                    "timeupdated": 1760000000,
                    "updated_utc": "2025-10-09 00:00 UTC",
                    "pwdrequired": False,
                },
                {
                    "name": "beta",
                    "buildid": "27219000",
                    "description": "Public Beta",
                    "timeupdated": 1760100000,
                    "updated_utc": "2025-10-10 03:46 UTC",
                    "pwdrequired": True,
                },
            ],
        }
        with patch.object(api.steam_store, "fetch_steam_game_branches", return_value=fake_branches) as mock_b:
            rc_b, p_b = self._run_cli(["steam-branches", "--appid", "570"])
        self.assertEqual(rc_b, 0)
        self.assertTrue(p_b["ok"])
        self.assertEqual([b["name"] for b in p_b["branches"]], ["public", "beta"])
        mock_b.assert_called_once_with("570")

        rc_bad_id, bad_id = self._run_cli(["--cockpit", "steam-branches", "--appid", "570,730"])
        self.assertEqual(rc_bad_id, 0)
        self.assertEqual(bad_id["code"], "VALIDATION_ERROR")

        with patch.object(
            api.steam_store,
            "fetch_steam_game_branches",
            side_effect=api.steam_store.SteamStoreError("Mirror unreachable"),
        ):
            rc_err, err_payload = self._run_cli(["--cockpit", "steam-branches", "--appid", "570"])
        self.assertEqual(rc_err, 0)
        self.assertEqual(err_payload["code"], "STEAM_STORE_ERROR")

        # install-steam with --beta-password passes a 0600 secret file instead of argv/--setenv
        recorded: list[list[str]] = []
        observed_secret_files: list[tuple[str, int, str]] = []

        def fake_run(cmd: list[str], env=None, timeout=None):
            recorded.append(list(cmd))
            if cmd[:2] == ["systemctl", "show"]:
                return _cp(
                    0,
                    stdout="Id=nas-game-manager-manual.service\nLoadState=loaded\nActiveState=inactive\nSubState=dead\n",
                )
            if cmd[0] == "systemd-run" and "--beta-password-file" in cmd:
                pw_path = Path(cmd[cmd.index("--beta-password-file") + 1])
                observed_secret_files.append(
                    (
                        str(pw_path),
                        stat.S_IMODE(pw_path.stat().st_mode),
                        pw_path.read_text(encoding="utf-8"),
                    )
                )
            return _cp(0, stdout="")

        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_run),
        ):
            rc_inst, p_inst = self._run_cli(
                [
                    "install-steam",
                    "--appid",
                    "570",
                    "--branch",
                    "beta",
                    "--beta-password",
                    "mysecret",
                    "--validate",
                ]
            )
        self.assertEqual(rc_inst, 0)
        self.assertTrue(p_inst["ok"])
        self.assertEqual(p_inst["branch"], "beta")
        self.assertTrue(p_inst["has_beta_password"])
        self.assertNotIn("mysecret", json.dumps(p_inst))
        run_cmds = [c for c in recorded if c[0] == "systemd-run"]
        self.assertEqual(len(run_cmds), 1)
        self.assertFalse(any("mysecret" in arg for arg in run_cmds[0]))
        self.assertIn("--beta-password-file", run_cmds[0])
        self.assertNotIn("--beta-password", run_cmds[0])
        self.assertEqual(len(observed_secret_files), 1)
        self.assertEqual(observed_secret_files[0][1], 0o600)
        self.assertEqual(observed_secret_files[0][2], "mysecret")
        Path(observed_secret_files[0][0]).unlink(missing_ok=True)

        # Reject invalid beta password with quotes
        rc_bad_pw, p_bad_pw = self._run_cli(
            [
                "--cockpit",
                "install-steam",
                "--appid",
                "570",
                "--branch",
                "beta",
                "--beta-password",
                'bad"pw',
            ]
        )
        self.assertEqual(rc_bad_pw, 0)
        self.assertEqual(p_bad_pw["code"], "VALIDATION_ERROR")

    def test_progress_status_cancel_job_language_and_incomplete_scan(self) -> None:
        # 1) Seed active progress + verify cmd_status returns job_progress & KillMode/language forwarding
        nc.write_progress_file(
            self.paths.resolved_progress_file(),
            {
                "unit": api.MANAGER_MANUAL_UNIT,
                "action": "install-steam",
                "target_type": "steam",
                "target_id": "4125930",
                "target_name": "Punishing: Gray Raven",
                "state": "running",
                "phase": "steam",
                "stage": "downloading",
                "message": "Downloading...",
                "percent": 33.5,
                "started_at": time.time() - 5,
                "cancellable": True,
            },
        )
        recorded: list[list[str]] = []

        def fake_active_run(cmd: list[str], env=None, timeout=None):
            recorded.append(list(cmd))
            if cmd[:2] == ["systemctl", "show"]:
                return _cp(
                    0,
                    stdout=(
                        "Id=nas-game-manager-manual.service\n"
                        "LoadState=loaded\n"
                        "ActiveState=activating\n"
                        "SubState=start\n"
                        "MainPID=4242\n"
                    ),
                )
            return _cp(0, stdout="")

        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemctl"),
            patch.object(nc, "run_capture", side_effect=fake_active_run),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_lock_busy", return_value=True),
        ):
            st_active = api.cmd_status(self.paths)
            self.assertTrue(st_active["active_job"]["running"])
            self.assertEqual(st_active["active_job"]["unit"], api.MANAGER_MANUAL_UNIT)
            self.assertTrue(st_active["active_job"]["cancellable"])
            self.assertEqual(st_active["job_progress"]["percent"], 33.5)

            rc_c_deny, deny_res = self._run_cli(["--cockpit", "cancel-job"], allow_nonroot=False)
            self.assertEqual(rc_c_deny, 0)
            self.assertEqual(deny_res["code"], "PERMISSION_DENIED")

            rc_c, cancel_res = self._run_cli(["cancel-job"])
            self.assertEqual(rc_c, 0)

        self.assertTrue(cancel_res["cancelled"])
        self.assertEqual(cancel_res["unit"], api.MANAGER_MANUAL_UNIT)
        self.assertIn(["systemctl", "stop", "--no-block", api.MANAGER_MANUAL_UNIT], recorded)
        prog_after_cancel = nc.read_progress_file(self.paths.resolved_progress_file())
        assert prog_after_cancel is not None
        self.assertEqual(prog_after_cancel["state"], "cancelling")
        self.assertFalse(prog_after_cancel["cancellable"])

        # 1b) External lock holder PID (no systemd unit) falls back to SIGTERM via os.kill
        self.lock_file.write_text("43210\n", encoding="utf-8")
        killed: list[tuple[int, int]] = []
        with (
            patch.object(api.shutil, "which", return_value=None),
            patch.object(nc, "is_lock_busy", return_value=True),
            patch.object(api.os, "kill", side_effect=lambda p, s: killed.append((p, s))),
        ):
            rc_ext, ext_res = self._run_cli(["cancel-job"])
            self.assertEqual(rc_ext, 0)
        self.assertTrue(ext_res["cancelled"])
        self.assertEqual(ext_res["method"], "sigterm")
        self.assertEqual(killed, [(43210, api.signal.SIGTERM)])

        # 2) Idle cancel returns already_stopped cleanly
        with (
            patch.object(nc, "run_capture", return_value=_cp(0, stdout="")),
            patch.object(nc, "is_lock_busy", return_value=False),
        ):
            rc_idle, idle_cancel = self._run_cli(["cancel-job"])
            self.assertEqual(rc_idle, 0)
        self.assertTrue(idle_cancel["already_stopped"])
        self.assertFalse(idle_cancel["cancelled"])

        # 3) install-steam forwards --language, --name, and --property=KillMode=mixed
        inst_recorded: list[list[str]] = []

        def fake_idle_run(cmd: list[str], env=None, timeout=None):
            inst_recorded.append(list(cmd))
            if cmd[:2] == ["systemctl", "show"]:
                return _cp(0, stdout="LoadState=loaded\nActiveState=inactive\n")
            return _cp(0, stdout="")

        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_idle_run),
            patch.object(nc, "is_lock_busy", return_value=False),
        ):
            rc_pgr, p_pgr = self._run_cli(
                [
                    "install-steam",
                    "--appid",
                    "4125930",
                    "--language",
                    "english",
                    "--name",
                    "Punishing: Gray Raven",
                ]
            )
        self.assertEqual(rc_pgr, 0)
        self.assertEqual(p_pgr["language"], "english")
        run_cmd = next(c for c in inst_recorded if c[0] == "systemd-run")
        self.assertIn("--property=KillMode=mixed", run_cmd)
        self.assertIn("--language", run_cmd)
        self.assertEqual(run_cmd[run_cmd.index("--language") + 1], "english")
        seeded = nc.read_progress_file(self.paths.resolved_progress_file())
        assert seeded is not None
        self.assertEqual(seeded["target_name"], "Punishing: Gray Raven")

        # 4) Incomplete Steam (0 bytes / 0 depots) & Incomplete HoYo scan detection
        mnt_inc = self.tmp_path / "mnt_incomplete"
        steamapps = mnt_inc / "SteamLibrary" / "steamapps"
        steamapps.mkdir(parents=True)
        (steamapps / "appmanifest_4125930.acf").write_text(
            '"AppState"\n{\n\t"appid"\t\t"4125930"\n\t"name"\t\t"Punishing: Gray Raven"\n'
            '\t"installdir"\t\t"Punishing Gray Raven"\n\t"StateFlags"\t\t"4"\n'
            '\t"buildid"\t\t"26260993"\n\t"SizeOnDisk"\t\t"0"\n\t"InstalledDepots"\t{}\n}\n',
            encoding="utf-8",
        )
        hoyo_inc = mnt_inc / "hoyo" / "Genshin Impact game"
        hoyo_inc.mkdir(parents=True)
        (hoyo_inc / ".hoyo_nas_meta.json").write_text(
            json.dumps(
                {
                    "biz": "hk4e_global",
                    "region": "OSREL",
                    "game_id": "gopR6Cufr3",
                    "name": "Genshin Impact",
                    "audio_langs": ["ja-jp"],
                    "install_status": "incomplete",
                    "target_version": "5.5.0",
                }
            ),
            encoding="utf-8",
        )
        steam_rows = api._scan_steam_games_mounted(mnt_inc, "SteamLibrary")
        self.assertEqual(len(steam_rows), 1)
        self.assertTrue(steam_rows[0]["incomplete"])
        self.assertIn("0 bytes", steam_rows[0]["incomplete_reason"])

        hoyo_rows = api._scan_hoyo_games_mounted(mnt_inc, "hoyo", ("OSREL",), None)
        self.assertEqual(len(hoyo_rows), 1)
        self.assertFalse(hoyo_rows[0]["installed"])
        self.assertTrue(hoyo_rows[0]["incomplete"])
        self.assertEqual(hoyo_rows[0]["action"], "INCOMPLETE")

    def test_status_progress_unit_prefers_active_systemd_unit(self) -> None:
        nc.write_progress_file(
            self.paths.resolved_progress_file(),
            {
                "unit": api.LEGACY_SERVICE_UNIT,
                "action": "force-update",
                "target_type": "all",
                "target_id": "570",
                "target_name": "Auto Update",
                "state": "running",
                "phase": "steam",
                "stage": "downloading",
                "message": "Downloading...",
                "percent": 12.5,
                "started_at": time.time() - 5,
                "cancellable": True,
            },
        )

        def fake_active_run(cmd: list[str], env=None, timeout=None):
            if cmd[:2] == ["systemctl", "show"]:
                return _cp(
                    0,
                    stdout=(
                        "Id=nas-game-updater-steam.service\n"
                        "LoadState=loaded\n"
                        "ActiveState=active\n"
                        "SubState=running\n"
                        "MainPID=4242\n"
                    ),
                )
            return _cp(0, stdout="")

        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemctl"),
            patch.object(nc, "run_capture", side_effect=fake_active_run),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_lock_busy", return_value=True),
        ):
            payload = api.cmd_status(self.paths)

        self.assertEqual(payload["active_job"]["unit"], api.TARGET_SERVICE_UNITS["steam"])
        self.assertIsNotNone(payload["job_progress"])
        # The progress file's stale legacy unit must not be forwarded to cancel-job.
        self.assertEqual(payload["job_progress"]["unit"], api.TARGET_SERVICE_UNITS["steam"])
        self.assertEqual(payload["job_progress"]["percent"], 12.5)

    def test_install_steam_beta_password_stdin_and_cleanup_on_failure(self) -> None:
        recorded: list[list[str]] = []
        observed_pw: list[tuple[Path, int, str]] = []

        def fake_run(cmd: list[str], env=None, timeout=None):
            recorded.append(list(cmd))
            if cmd[:2] == ["systemctl", "show"]:
                return _cp(
                    0,
                    stdout="Id=nas-game-manager-manual.service\nLoadState=loaded\nActiveState=inactive\nSubState=dead\n",
                )
            if cmd[0] == "systemd-run" and "--beta-password-file" in cmd:
                pw_path = Path(cmd[cmd.index("--beta-password-file") + 1])
                observed_pw.append(
                    (pw_path, stat.S_IMODE(pw_path.stat().st_mode), pw_path.read_text(encoding="utf-8"))
                )
            return _cp(0, stdout="")

        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_run),
            patch.object(api.sys, "stdin", io.StringIO("stdinsecret\n")),
        ):
            rc_ok, p_ok = self._run_cli(
                [
                    "install-steam",
                    "--appid",
                    "570",
                    "--branch",
                    "beta",
                    "--beta-password-stdin",
                ]
            )
        self.assertEqual(rc_ok, 0)
        self.assertTrue(p_ok["has_beta_password"])
        self.assertNotIn("stdinsecret", json.dumps(p_ok))
        run_cmds = [c for c in recorded if c[0] == "systemd-run"]
        self.assertEqual(len(run_cmds), 1)
        self.assertFalse(any("stdinsecret" in arg for arg in run_cmds[0]))
        self.assertEqual(observed_pw[0][1], 0o600)
        self.assertEqual(observed_pw[0][2], "stdinsecret")
        observed_pw[0][0].unlink(missing_ok=True)

        # When _run_helper_command fails (non-zero returncode), the temporary secret file must be unlinked.
        recorded.clear()

        def fake_fail_run(cmd: list[str], env=None, timeout=None):
            recorded.append(list(cmd))
            if cmd[:2] == ["systemctl", "show"]:
                return _cp(
                    0,
                    stdout="Id=nas-game-manager-manual.service\nLoadState=loaded\nActiveState=inactive\nSubState=dead\n",
                )
            if cmd[0] == "systemd-run":
                return _cp(1, stderr="systemd-run failed")
            return _cp(0, stdout="")

        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_fail_run),
            patch.object(api.sys, "stdin", io.StringIO("failsecret\n")),
        ):
            rc_fail, p_fail = self._run_cli(
                [
                    "--cockpit",
                    "install-steam",
                    "--appid",
                    "570",
                    "--branch",
                    "beta",
                    "--beta-password-stdin",
                ]
            )
        self.assertEqual(rc_fail, 0)
        self.assertEqual(p_fail["code"], "COMMAND_FAILED")
        failed_run_cmds = [c for c in recorded if c[0] == "systemd-run"]
        self.assertEqual(len(failed_run_cmds), 1)
        pw_path_str = failed_run_cmds[0][failed_run_cmds[0].index("--beta-password-file") + 1]
        self.assertFalse(Path(pw_path_str).exists())

    def test_status_batches_lvs_and_deduplicates_holder_inspection(self) -> None:
        self.sched_cfg.write_text("", encoding="utf-8")
        self.watch_cfg.write_text("WATCH_CLONES=lv_game_pc1,lv_game_pc2\n", encoding="utf-8")
        all_lvs = {
            "thinpool_game": nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 52.0, 30.0),
            "lv_game_master": nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-aotz--", "", "thinpool_game"),
            "lv_game_pc1": nc.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-a-tz--", "lv_game_master", "thinpool_game"),
            "lv_game_pc2": nc.LvInfo("vg_raid0", "lv_game_pc2", "Vwi-a-tz--", "lv_game_master", "thinpool_game"),
        }
        idle_holders = nc.OpenLvHolders(
            lio_backstores=[("block/master", "/dev/vg_raid0/lv_game_master")],
        )
        master_lio_status = {
            "exposed": True,
            "state": "EXPOSED",
            "backstores": ["iblock/master"],
            "targets": ["iqn.2026-01.lan.nas:master/tpg1"],
            "active_sessions": [],
            "has_saved_backup": False,
            "saved_backstores": [],
            "saved_targets": [],
            "backup_file": str(self.paths.master_lio_backup),
            "can_expose": False,
            "can_unexpose": True,
        }
        clone_map = {
            "lv_game_pc1": cs.CloneServingStatus(clone_lv="lv_game_pc1", vg="vg_raid0", backend="lio", state="IDLE", lv_exists=True, lv_active=True),
            "lv_game_pc2": cs.CloneServingStatus(clone_lv="lv_game_pc2", vg="vg_raid0", backend="lio", state="IDLE", lv_exists=True, lv_active=True),
        }

        with (
            patch.object(nc, "get_lvs_info", return_value=all_lvs) as mock_lvs,
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(cs, "get_master_iscsi_status", return_value=master_lio_status),
            patch.object(cs, "inspect_lv_holders", return_value=idle_holders) as mock_holders,
            patch.object(cs, "get_clone_serving_statuses", return_value=clone_map) as mock_clone_statuses,
        ):
            payload = api.cmd_status(self.paths)

        self.assertTrue(payload["ok"])
        self.assertTrue(payload["master"]["quiescent"])
        mock_lvs.assert_called_once_with(
            "vg_raid0",
            ("thinpool_game", "lv_game_master", "lv_game_pc1", "lv_game_pc2"),
            backend="lvm",
        )
        # inspect_lv_holders is called exactly once because cmd_status prefetches & reuses holders.
        mock_holders.assert_called_once_with("vg_raid0", "lv_game_master")
        # verify get_clone_serving_statuses was invoked without passing lv_infos since it was patched in this test,
        # OR check separate unpatched pass-through behavior below.
        self.assertEqual(mock_clone_statuses.call_count, 1)

    def test_storage_clone_lifecycle_and_iqn_api_commands(self) -> None:
        # 1. Verify separate 'storage' sidebar entry & files are removed
        manifest = json.loads((COCKPIT_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertNotIn("storage", manifest["menu"])
        self.assertIn("lvm", manifest["menu"]["index"]["keywords"][0]["matches"])
        self.assertFalse((COCKPIT_DIR / "storage.html").exists())
        self.assertFalse((COCKPIT_DIR / "storage_entry.js").exists())

        # 2. save-storage-paths writes .env atomically
        dotenv_path = self.tmp_path / ".env"
        dotenv_path.write_text("NAS_RUN_AS_USER=nasuser\n", encoding="utf-8")
        with (
            patch.dict(os.environ, {"NAS_ENV_FILE": str(dotenv_path)}, clear=False),
            patch.object(nc, "run_capture", return_value=_cp(0, "")),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                os.environ["NAS_ALLOW_NONROOT_TEST"] = "1"
                rc_save = api.main(
                    [
                        "save-storage-paths",
                        "--mount-dir",
                        "/mnt/custom_game_master",
                        "--steam-download-staging",
                        "/mnt/fast_ext4_staging",
                    ]
                )
            save_payload = json.loads(buf.getvalue())
        self.assertEqual(rc_save, 0)
        self.assertTrue(save_payload["ok"])
        self.assertEqual(save_payload["values"]["NAS_MOUNT_DIR"], "/mnt/custom_game_master")
        self.assertEqual(
            save_payload["values"]["STEAM_DOWNLOAD_STAGING"], "/mnt/fast_ext4_staging"
        )

        # 3. storage-status & dry-run RAID/cache endpoints
        fake_inv = {
            "tools": {"lvs": True, "mkfs.ntfs": True},
            "supported_raid_types": [],
            "disks": [],
            "pvs": [],
            "vgs": [],
            "lvs": [],
            "paths": {"vg": "vg_raid0"},
        }
        with (
            patch.object(api.sm, "collect_storage_inventory", return_value=fake_inv),
            patch.object(cs, "get_clone_serving_statuses", return_value={}),
            patch.object(cs, "get_master_iscsi_status", return_value={"targets": ["iqn.2026-01.lan.nas:master/tpg1"]}),
        ):
            rc_st, st_payload = self._run_cli(["storage-status"])
        self.assertEqual(rc_st, 0)
        self.assertTrue(st_payload["ok"])
        self.assertEqual(
            st_payload["clone_defaults"]["suggested_clone_lv"], "lv_game_pc4"
        )
        self.assertEqual(
            st_payload["clone_defaults"]["suggested_iqn"],
            "iqn.2026-01.lan.nas:game-pc4",
        )

        # 4. add-clone, set-target-iqn, and remove-clone
        self.watch_cfg.write_text("WATCH_CLONES=lv_game_pc1,lv_game_pc2,lv_game_pc3\n", encoding="utf-8")
        pool_lv = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 30.0, 15.0)
        master_lv = nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game")

        def fake_lv_info(vg: str, lv: str):
            if lv == "thinpool_game":
                return pool_lv
            if lv == "lv_game_master":
                return master_lv
            return None

        with (
            patch.object(nc, "get_lv_info", side_effect=fake_lv_info),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(api.rc_mod, "recreate_thin_snapshot") as mock_snap,
            patch.object(
                cs,
                "provision_lio_clone_target",
                return_value={
                    "backend": "lio",
                    "backstore": "block/game_pc4",
                    "target_iqn": "iqn.2026-01.lan.nas-host:game-pc4",
                    "target": "iqn.2026-01.lan.nas-host:game-pc4/tpg1",
                },
            ) as mock_prov,
            patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
        ):
            rc_add, add_payload = self._run_cli(
                [
                    "add-clone",
                    "--clone",
                    "lv_game_pc4",
                    "--iqn",
                    "iqn.2026-01.lan.nas-host:game-pc4",
                ]
            )
        self.assertEqual(rc_add, 0)
        self.assertTrue(add_payload["ok"])
        self.assertTrue(add_payload["created_lv"])
        mock_snap.assert_called_once()
        mock_prov.assert_called_once()
        self.assertEqual(
            add_payload["clones"],
            ["lv_game_pc1", "lv_game_pc2", "lv_game_pc3", "lv_game_pc4"],
        )
        self.assertIn(
            "WATCH_CLONES=lv_game_pc1,lv_game_pc2,lv_game_pc3,lv_game_pc4",
            self.watch_cfg.read_text(encoding="utf-8"),
        )

        # set-target-iqn
        with (
            patch.object(
                cs,
                "change_lv_target_iqn",
                return_value={
                    "changed": True,
                    "backend": "lio",
                    "vg": "vg_raid0",
                    "lv": "lv_game_pc4",
                    "old_iqn": "iqn.2026-01.lan.nas-host:game-pc4",
                    "new_iqn": "iqn.2026-01.lan.nas-host:desk-4",
                    "detail": "Changed IQN",
                },
            ) as mock_iqn,
            patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
        ):
            rc_iqn, iqn_payload = self._run_cli(
                [
                    "set-target-iqn",
                    "--target",
                    "lv_game_pc4",
                    "--iqn",
                    "iqn.2026-01.lan.nas-host:desk-4",
                ]
            )
        self.assertEqual(rc_iqn, 0)
        self.assertTrue(iqn_payload["ok"])
        mock_iqn.assert_called_once()

        # remove-clone
        closed_pc4 = nc.LvInfo("vg_raid0", "lv_game_pc4", "Vwi-a-tz--", "lv_game_master", "thinpool_game")
        orig_run_capture = nc.run_capture

        def fake_rm_capture(cmd, env=None, timeout=None):
            if cmd[0] == "lvremove":
                return _cp(0, "")
            if cmd[0] == "udevadm":
                return _cp(0, "")
            return orig_run_capture(cmd, env=env, timeout=timeout)

        with (
            patch.object(
                cs,
                "deprovision_clone_target",
                return_value={
                    "removed_backstores": ["block/game_pc4"],
                    "removed_targets": ["iqn.2026-01.lan.nas-host:desk-4"],
                },
            ),
            patch.object(nc, "get_lv_info", return_value=closed_pc4),
            patch.object(nc, "run_capture", side_effect=fake_rm_capture),
            patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
        ):
            rc_rm, rm_payload = self._run_cli(["remove-clone", "--clone", "lv_game_pc4"])
        self.assertEqual(rc_rm, 0)
        self.assertTrue(rm_payload["ok"])
        self.assertTrue(rm_payload["lv_removed"])
        self.assertEqual(
            rm_payload["clones"],
            ["lv_game_pc1", "lv_game_pc2", "lv_game_pc3"],
        )

    def test_vg_pv_lv_removal_and_raid_setup_api_commands(self) -> None:
        # 1. storage-vg-remove unexports iSCSI, deletes VG, removes stale master_lio_backup.json, outputs pure JSON
        backup_file = self.tmp_path / "master_lio_backup.json"
        backup_file.write_text('{"targets":[]}', encoding="utf-8")

        fake_lvs = [
            {"vg_name": "vg_raid0", "lv_name": "thinpool_game", "role": "thin-pool"},
            {"vg_name": "vg_raid0", "lv_name": "lv_game_master", "role": "thin"},
        ]
        with (
            patch.dict(os.environ, {"NAS_MASTER_LIO_BACKUP": str(backup_file)}, clear=False),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
            patch.object(api.sm, "query_lvs", return_value=fake_lvs),
            patch.object(
                cs,
                "deprovision_clone_target",
                return_value={"removed_targets": ["iqn.2026-01.lan.nas:master"], "removed_backstores": ["block/master"]},
            ) as mock_deprov,
            patch.object(
                api.sm,
                "remove_volume_group",
                return_value={"dry_run": False, "vg": "vg_raid0", "removed_lvs": ["lv_game_master", "thinpool_game"], "wiped_pvs": ["/dev/sdb", "/dev/sdc"], "commands": ["vgremove -y vg_raid0"], "detail": "Deleted Volume Group vg_raid0."},
            ) as mock_vg_rm,
        ):
            rc_vg, vg_payload = self._run_cli(
                ["storage-vg-remove", "--vg", "vg_raid0", "--force-remove-lvs", "--unexport-iscsi"]
            )
        self.assertEqual(rc_vg, 0)
        self.assertTrue(vg_payload["ok"])
        self.assertEqual(mock_deprov.call_count, 1)
        mock_vg_rm.assert_called()
        self.assertFalse(backup_file.exists())

        # 2. storage-pv-remove dry-run & storage-lv-remove --force-configured --unexport-iscsi dry-run
        with patch.object(
            api.sm,
            "manage_physical_volume",
            return_value={"dry_run": True, "device": "/dev/sdd", "vg": "vg_raid0", "wipe_signatures": True, "commands": ["vgreduce vg_raid0 /dev/sdd", "pvremove -y /dev/sdd"], "detail": "Preview"},
        ):
            rc_pv, pv_payload = self._run_cli(["storage-pv-remove", "--device", "/dev/sdd", "--dry-run"])
        self.assertEqual(rc_pv, 0)
        self.assertTrue(pv_payload["ok"])

        with patch.object(
            api.sm,
            "remove_lvm_volume",
            return_value={"dry_run": True, "vg": "vg_raid0", "lv": "lv_game_master", "detached_cache": False, "commands": ["lvremove -y vg_raid0/lv_game_master"], "detail": "Preview"},
        ) as mock_lv_rm:
            rc_lv, lv_payload = self._run_cli(
                ["storage-lv-remove", "--vg", "vg_raid0", "--lv", "lv_game_master", "--force-configured", "--unexport-iscsi", "--dry-run"]
            )
        self.assertEqual(rc_lv, 0)
        self.assertTrue(lv_payload["ok"])
        self.assertTrue(mock_lv_rm.call_args.kwargs["allow_configured"])
        self.assertIn("Unexport", lv_payload["commands"][0])

        # 3. storage-raid-setup updates .env when --update-env-paths is set
        dotenv_path = self.tmp_path / ".env"
        dotenv_path.write_text("NAS_RUN_AS_USER=nasuser\n", encoding="utf-8")
        with (
            patch.dict(os.environ, {"NAS_ENV_FILE": str(dotenv_path)}, clear=False),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
            patch.object(
                api.sm,
                "setup_raid_lvm_stack",
                return_value={
                    "dry_run": False,
                    "vg": "vg_raid5",
                    "use_existing_vg": False,
                    "layout": "thinpool_master",
                    "raid_type": "raid5",
                    "pool_name": "thinpool_new",
                    "lv_name": "lv_master_new",
                    "dev_path": "/dev/vg_raid5/lv_master_new",
                    "filesystem": "gpt-ntfs",
                    "commands": ["vgcreate -y vg_raid5 /dev/sdb /dev/sdc /dev/sdd"],
                    "detail": "Provisioned RAID5 LVM",
                },
            ),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                os.environ["NAS_ALLOW_NONROOT_TEST"] = "1"
                rc_rw = api.main(
                    [
                        "storage-raid-setup",
                        "--vg",
                        "vg_raid5",
                        "--devices",
                        "/dev/sdb,/dev/sdc,/dev/sdd",
                        "--raid-type",
                        "raid5",
                        "--pool-name",
                        "thinpool_new",
                        "--lv-name",
                        "lv_master_new",
                        "--update-env-paths",
                    ]
                )
            rw_payload = json.loads(buf.getvalue())
        self.assertEqual(rc_rw, 0)
        self.assertTrue(rw_payload["ok"])
        self.assertTrue(rw_payload["env_updated"])
        saved_env = nc.parse_env_file(dotenv_path)
        self.assertEqual(saved_env["NAS_VG"], "vg_raid5")
        self.assertEqual(saved_env["NAS_THINPOOL_LV"], "thinpool_new")
        with (
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
            patch.object(api.sm, "collect_storage_inventory", return_value={"disks": [], "pvs": [], "vgs": [], "lvs": [], "host_mounts": [], "paths": {}, "tools": {}, "supported_raid_types": []}),
            patch.object(cs, "get_clone_serving_statuses", return_value={}),
            patch.object(cs, "get_master_iscsi_status", return_value={"exposed": False, "targets": [], "saved_targets": []}),
        ):
            rc_st, st_payload = self._run_cli(["storage-status"])
        self.assertEqual(rc_st, 0)
        self.assertEqual(st_payload["master_defaults"]["master_lv"], "lv_game_master")
        self.assertEqual(
            st_payload["clone_defaults"]["unprovisioned_clones"],
            ["lv_game_pc1", "lv_game_pc2", "lv_game_pc3"],
        )

        # 4. Fresh-NAS VM absence states are quiescent, while RUNNING and UNKNOWN remain blocked
        with patch.object(nc.shutil, "which", return_value=None):
            self.assertEqual(nc.get_incus_vm_state("tiny10", "nasuser"), "NOT_INSTALLED")
            self.assertTrue(nc.is_vm_quiescent_state("NOT_INSTALLED"))
        with (
            patch.object(nc.shutil, "which", return_value="/usr/bin/incus"),
            patch.object(nc, "run_capture", return_value=_cp(0, "")),
        ):
            self.assertEqual(nc.get_incus_vm_state("tiny10", "nasuser"), "NOT_FOUND")
            self.assertTrue(nc.is_vm_quiescent_state("NOT_FOUND"))
        with (
            patch.object(nc.shutil, "which", return_value="/usr/bin/incus"),
            patch.object(nc, "run_capture", return_value=_cp(1, "", "socket missing")),
        ):
            self.assertEqual(nc.get_incus_vm_state("tiny10", "nasuser"), "UNKNOWN")
            self.assertFalse(nc.is_vm_quiescent_state("UNKNOWN"))
        self.assertEqual(nc.get_incus_vm_state("", "nasuser"), "NOT_CONFIGURED")
        self.assertTrue(nc.is_vm_quiescent_state("NOT_CONFIGURED"))
        self.assertFalse(nc.is_vm_quiescent_state("RUNNING"))

        # 5. cmd_save_watcher creates missing .env; cmd_add_clone provisions already-configured MISSING clone without duplicating NAS_CLONES
        with tempfile.TemporaryDirectory() as fresh_td:
            fresh_dir = Path(fresh_td)
            fresh_env = fresh_dir / ".env"
            fresh_watch = fresh_dir / "nas-clone-watcher.conf"
            fresh_watch.write_text("WATCH_CLONES=lv_game_pc1,lv_game_pc2\n", encoding="utf-8")
            fresh_env_vars = {
                "NAS_ENV_FILE": str(fresh_env),
                "NAS_WATCHER_CONFIG": str(fresh_watch),
                "NAS_SCHEDULE_CONFIG": str(self.sched_cfg),
                "NAS_SYSTEMD_DIR": str(self.systemd_dir),
                "NAS_LOCK_FILE": str(self.lock_file),
                "NAS_LOG_DIR": str(self.log_dir),
                "NAS_MOUNT_DIR": str(self.paths.mount_dir),
                "NAS_CLONE_STATE_DIR": str(self.paths.clone_state_dir),
                "NAS_MAINTENANCE_STATE_DIR": str(self.paths.maintenance_state_dir),
                "NAS_RUN_AS_USER": "nasuser",
                "NAS_ALLOW_NONROOT_TEST": "1",
            }
            with (
                patch.dict(os.environ, fresh_env_vars, clear=False),
                patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
                patch.object(api, "_run_helper_command", return_value="Saved config"),
                patch.object(nc, "check_thinpool_headroom"),
                patch.object(nc, "get_incus_vm_state", return_value="NOT_INSTALLED"),
                patch.object(
                    nc,
                    "get_lv_info",
                    side_effect=lambda vg, lv: nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game") if lv == "lv_game_master" else None,
                ),
                patch.object(nc, "is_mountpoint", return_value=False),
                patch.object(nc, "find_mounted_children", return_value=[]),
                patch.object(cs, "unexpose_master_lio", return_value={"changed": False, "exposed": False}),
                patch.object(api.rc_mod, "recreate_thin_snapshot") as mock_fresh_snap,
                patch.object(
                    cs,
                    "provision_lio_clone_target",
                    return_value={"backend": "lio", "backstore": "block/game_pc1", "target_iqn": "iqn.2026-01.lan.nas:game-pc1", "target": "iqn.2026-01.lan.nas:game-pc1/tpg1"},
                ),
            ):
                b1 = io.StringIO()
                with redirect_stdout(b1):
                    rc_ws = api.main(["save-watcher", "--action", "save", "--clones", "lv_game_pc1,lv_game_pc2"])
                ws_payload = json.loads(b1.getvalue())
                self.assertEqual(rc_ws, 0)
                self.assertTrue(ws_payload["ok"])
                self.assertTrue(fresh_env.is_file())
                self.assertEqual(nc.parse_env_file(fresh_env)["NAS_CLONES"], "lv_game_pc1,lv_game_pc2")

                b2 = io.StringIO()
                with redirect_stdout(b2):
                    rc_prov_pc1 = api.main(["add-clone", "--clone", "lv_game_pc1", "--iqn", "iqn.2026-01.lan.nas:game-pc1"])
                pc1_payload = json.loads(b2.getvalue())
                self.assertEqual(rc_prov_pc1, 0)
                self.assertTrue(pc1_payload["ok"])
                mock_fresh_snap.assert_called_once()
                self.assertEqual(pc1_payload["clones"], ["lv_game_pc1", "lv_game_pc2"])
                self.assertEqual(nc.parse_env_file(fresh_env)["NAS_CLONES"], "lv_game_pc1,lv_game_pc2")

        # 6. Dispatch tests for new storage/iSCSI CLI subcommands
        with (
            patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
            patch.object(nc, "get_incus_vm_state", return_value="NOT_FOUND"),
            patch.object(nc, "get_lv_info", return_value=nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game")),
            patch.object(api.sm, "apply_disk_partition_plan", return_value={"dry_run": True, "commands": ["sfdisk /dev/sdb"]}) as mock_dp,
            patch.object(api.sm, "add_disk_partition", return_value={"dry_run": True, "partition": "/dev/nvme0n1p4", "commands": ["sfdisk --append /dev/nvme0n1"]}) as mock_pa,
            patch.object(api.sm, "delete_disk_partition", return_value={"dry_run": True, "commands": ["sfdisk --delete /dev/nvme0n1 3"]}) as mock_pd,
            patch.object(api.sm, "unmount_host_filesystem", return_value={"dry_run": True, "commands": ["umount /mnt/steam-staging"]}) as mock_um,
            patch.object(api.sm, "setup_steam_staging_volume", return_value={"dry_run": True, "commands": ["mkfs.ext4 /dev/vg_raid0/lv_steam_staging"]}) as mock_stg,
            patch.object(cs, "provision_master_lio_target", return_value={"target_iqn": "iqn.2026-01.lan.nas:lv-game-master", "backstore_name": "game_master", "exposed": False, "detail": "Provisioned master"}) as mock_pm,
        ):
            rc1, p1 = self._run_cli(["storage-disk-plan", "--device", "/dev/sdb", "--plan-json", '[{"role":"lvm","size":"remaining"}]', "--dry-run"])
            self.assertEqual(rc1, 0)
            self.assertTrue(p1["ok"])
            mock_dp.assert_called_once()

            rc2, p2 = self._run_cli(["storage-part-add", "--device", "/dev/nvme0n1", "--role", "lvm", "--size", "80G", "--dry-run"])
            self.assertEqual(rc2, 0)
            self.assertTrue(p2["ok"])
            mock_pa.assert_called_once()

            rc3, p3 = self._run_cli(["storage-part-delete", "--device", "/dev/nvme0n1p3", "--dry-run"])
            self.assertEqual(rc3, 0)
            self.assertTrue(p3["ok"])
            mock_pd.assert_called_once()

            rc4, p4 = self._run_cli(["storage-unmount", "--target", "/mnt/steam-staging", "--remove-fstab", "--dry-run"])
            self.assertEqual(rc4, 0)
            self.assertTrue(p4["ok"])
            mock_um.assert_called_once()

            rc5, p5 = self._run_cli(["storage-setup-staging", "--source-kind", "vg_lv", "--vg", "vg_raid0", "--size", "100G", "--dry-run"])
            self.assertEqual(rc5, 0)
            self.assertTrue(p5["ok"])
            mock_stg.assert_called_once()

            rc6, p6 = self._run_cli(["provision-master-iscsi", "--iqn", "iqn.2026-01.lan.nas:lv-game-master"])
            self.assertEqual(rc6, 0)
            self.assertTrue(p6["ok"])
            mock_pm.assert_called_once()

    def test_phase2_mdadm_delete_ptable_setup_mode_and_plan_json(self) -> None:
        # 1. Regression test for Mapping import fix in storage-raid-setup --plan-json
        plan_payload = {
            "cache_config": {"fast_device": "/dev/nvme0n1p3", "cache_size": "80%PVS", "wipe_signatures": True},
            "staging_config": {"source_kind": "vg_lv", "mount_point": "/mnt/steam-staging"},
        }
        with (
            patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
            patch.object(api.sm, "setup_raid_lvm_stack", return_value={"dry_run": True, "vg": "vg_new", "layout": "thinpool_master", "pool_name": "thinpool_game", "lv_name": "lv_game_master", "commands": ["vgcreate vg_new /dev/sdb /dev/sdc /dev/sdd"]}) as mock_stack,
        ):
            rc_pj, p_pj = self._run_cli(
                [
                    "storage-raid-setup",
                    "--vg",
                    "vg_new",
                    "--devices",
                    "/dev/sdb,/dev/sdc,/dev/sdd",
                    "--plan-json",
                    json.dumps(plan_payload),
                    "--dry-run",
                ]
            )
        self.assertEqual(rc_pj, 0)
        self.assertTrue(p_pj["ok"])
        self.assertEqual(mock_stack.call_args.kwargs["cache_config"], plan_payload["cache_config"])
        self.assertEqual(mock_stack.call_args.kwargs["staging_config"], plan_payload["staging_config"])

        # 2. storage-md-create / storage-md-manage / storage-md-delete / storage-delete-ptable dispatch & master backup cleanup
        backup_file = self.tmp_path / "master_lio_backup.json"
        setup_state_file = self.tmp_path / "setup_mode_state.json"
        custom_paths = api.ApiPaths(
            repo_dir=self.paths.repo_dir,
            schedule_config=self.sched_cfg,
            watcher_config=self.watch_cfg,
            systemd_dir=self.systemd_dir,
            lock_file=self.lock_file,
            log_dir=self.log_dir,
            vg="vg_raid0",
            master_lv="lv_game_master",
            thinpool_lv="thinpool_game",
            vm_name="tiny10",
            mount_dir=self.tmp_path / "mnt_master",
            run_as_user="nasuser",
            python_bin=sys.executable,
            clone_state_dir=self.paths.clone_state_dir,
            maintenance_state_dir=self.paths.maintenance_state_dir,
            master_lio_backup=backup_file,
            vm_status_log=self.paths.vm_status_log,
            setup_mode_state_file=setup_state_file,
        )
        backup_file.write_text("{}", encoding="utf-8")
        with (
            patch.object(api.ApiPaths, "from_env", return_value=custom_paths),
            patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(api.sm, "create_md_array", return_value={"dry_run": True, "md_device": "/dev/md0", "commands": ["mdadm --create /dev/md0"]}) as mock_mdc,
            patch.object(api.sm, "manage_md_array", return_value={"dry_run": True, "md_device": "/dev/md0", "commands": ["echo check > /sys/block/md0/md/sync_action"]}) as mock_mdm,
            patch.object(api.sm, "query_lvs", return_value=[{"vg_name": "vg_raid0", "lv_name": "lv_game_master", "role": "thin"}]),
            patch.object(cs, "deprovision_clone_target", return_value={"removed_targets": ["iqn.2026-01.lan.nas:master"], "removed_backstores": ["iblock/master"]}) as mock_dep,
            patch.object(
                api.sm,
                "delete_md_array",
                side_effect=[
                    {"dry_run": True, "md_device": "/dev/md0", "removed_vg": "vg_raid0", "commands": ["mdadm --stop /dev/md0"]},
                    {"dry_run": False, "md_device": "/dev/md0", "removed_vg": "vg_raid0", "commands": ["mdadm --stop /dev/md0"], "detail": "Stopped md0"},
                ],
            ) as mock_mdd,
            patch.object(
                api.sm,
                "delete_disk_partition_table",
                side_effect=[
                    {"dry_run": True, "device": "/dev/sdb", "removed_vgs": ["vg_other"], "commands": ["wipefs -a /dev/sdb"]},
                    {"dry_run": False, "device": "/dev/sdb", "removed_vgs": ["vg_other"], "commands": ["wipefs -a /dev/sdb"], "detail": "Wiped sdb"},
                ],
            ) as mock_dpt,
        ):
            rc1, p1 = self._run_cli(["storage-md-create", "--name", "md0", "--devices", "/dev/sdb,/dev/sdc,/dev/sdd", "--raid-level", "raid5", "--dry-run"])
            self.assertEqual(rc1, 0)
            self.assertTrue(p1["ok"])
            mock_mdc.assert_called_once()

            rc2, p2 = self._run_cli(["storage-md-manage", "--device", "/dev/md0", "--action", "scrub", "--dry-run"])
            self.assertEqual(rc2, 0)
            self.assertTrue(p2["ok"])
            mock_mdm.assert_called_once()

            rc3, p3 = self._run_cli(["storage-md-delete", "--device", "/dev/md0", "--remove-upper-vg", "--force-remove-lvs", "--unmount-non-system", "--unexport-iscsi"])
            self.assertEqual(rc3, 0)
            self.assertTrue(p3["ok"])
            self.assertEqual(mock_mdd.call_count, 2)
            mock_dep.assert_called_once()
            self.assertFalse(backup_file.exists())

            rc4, p4 = self._run_cli(["storage-delete-ptable", "--device", "/dev/sdb", "--detach-raid-member", "--force-stop-array", "--unmount-non-system"])
            self.assertEqual(rc4, 0)
            self.assertTrue(p4["ok"])
            self.assertEqual(mock_dpt.call_count, 2)

        # 3. Setup Mode enter -> idempotent re-enter -> exit
        units_active = {u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}
        for active_unit in (
            api.TARGET_TIMER_UNITS["vm"],
            api.TARGET_TIMER_UNITS["steam"],
            api.TARGET_TIMER_UNITS["hoyo"],
            api.WATCHER_SERVICE_UNIT,
        ):
            (self.systemd_dir / active_unit).write_text("[Unit]\n", encoding="utf-8")
            units_active[active_unit]["installed"] = True
            units_active[active_unit]["enabled"] = True
            units_active[active_unit]["running"] = True

        # Disabled legacy timer should stay untouched on exit
        units_after_enter = {u: dict(info) for u, info in units_active.items()}
        for active_unit in (
            api.TARGET_TIMER_UNITS["vm"],
            api.TARGET_TIMER_UNITS["steam"],
            api.TARGET_TIMER_UNITS["hoyo"],
            api.WATCHER_SERVICE_UNIT,
        ):
            units_after_enter[active_unit]["enabled"] = False
            units_after_enter[active_unit]["running"] = False

        # Maintenance state on pc1
        maint_dir = self.paths.maintenance_state_dir
        maint_dir.mkdir(parents=True, exist_ok=True)
        (maint_dir / "vg_raid0_lv_game_pc1.json").write_text(
            json.dumps({"lv": "lv_game_pc1", "mount_dir": str(self.tmp_path / "maint_pc1")}),
            encoding="utf-8",
        )

        setup_cmds: list[list[str]] = []

        def fake_setup_run(cmd: list[str], env=None, timeout=None):
            setup_cmds.append(list(cmd))
            return _cp(0, "")

        fake_proc_mounts = [
            {"device": "/dev/sda2", "mountpoint": "/", "fstype": "ext4", "options": "rw"},
            {"device": "/dev/sda1", "mountpoint": "/boot/efi", "fstype": "vfat", "options": "rw"},
            {"device": "/dev/mapper/vg_raid0-lv_media", "mountpoint": "/mnt/media/hdd", "fstype": "ext4", "options": "rw"},
            {"device": "/dev/mapper/vg_raid0-lv_media", "mountpoint": "/var/lib/incus/storage-pools/hdd-pool", "fstype": "ext4", "options": "rw"},
        ]
        fake_inv = {
            "vgs": [{"vg_name": "vg_raid0", "protected": False, "vg_active": True}],
            "lvs": [{"vg_name": "vg_raid0", "lv_name": "lv_media"}],
            "md_arrays": [
                {"name": "/dev/md0", "protected": False, "is_nested_member": True},
                {"name": "/dev/md2", "protected": False, "is_nested_member": False},
            ],
        }
        fake_clones = {
            "lv_game_pc1": cs.CloneServingStatus(
                clone_lv="lv_game_pc1",
                vg="vg_raid0",
                backend="lio",
                state="IDLE",
                targets=("iqn.2026-01.lan.nas:game-pc1/tpg1",),
                lv_exists=True,
                lv_active=True,
            )
        }
        fake_master_iscsi = {"exposed": True, "active_sessions": [], "targets": ["iqn.2026-01.lan.nas:master/tpg1"]}

        with (
            patch.object(api.ApiPaths, "from_env", return_value=custom_paths),
            patch.object(api, "query_systemd_units", return_value=units_active),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(api.mm, "managed_targets", side_effect=[["lv_game_pc1"], ["lv_game_pc1"]]),
            patch.object(api.mm, "_load_state", return_value={"lv": "lv_game_pc1", "mount_dir": "/mnt/lv_game_pc1"}),
            patch.object(api.mm, "_teardown_state") as mock_teardown,
            patch.object(cs, "get_master_iscsi_status", return_value=fake_master_iscsi),
            patch.object(cs, "unexpose_master_lio", return_value={"changed": True}) as mock_unexpose_master,
            patch.object(cs, "get_clone_serving_statuses", return_value=fake_clones),
            patch.object(cs, "deprovision_clone_target", return_value={"removed_targets": ["t1"], "removed_backstores": ["b1"]}) as mock_deprov_clone,
            patch.object(api.sm, "parse_proc_mounts", return_value=fake_proc_mounts),
            patch.object(api.sm, "collect_storage_inventory", return_value=fake_inv),
            patch.object(api.uag, "detach_kpartx_maps"),
            patch.object(nc, "udev_settle"),
            patch.object(nc, "run_capture", side_effect=fake_setup_run),
        ):
            # Dry-run preview first
            rc_sm_dry, p_sm_dry = self._run_cli(["storage-setup-mode", "--action", "enter", "--release-arrays", "--dry-run"])
            self.assertEqual(rc_sm_dry, 0)
            self.assertTrue(p_sm_dry["dry_run"])
            self.assertEqual(len(p_sm_dry["timers_to_stop"]), 3)
            self.assertTrue(p_sm_dry["watcher_to_stop"])
            self.assertEqual(p_sm_dry["md_arrays_to_stop"], ["/dev/md2", "/dev/md0"])
            self.assertIn("/var/lib/incus/storage-pools/hdd-pool", p_sm_dry["mounts_to_unmount"])
            self.assertNotIn("/", p_sm_dry["mounts_to_unmount"])
            self.assertNotIn("/boot/efi", p_sm_dry["mounts_to_unmount"])
            self.assertFalse(setup_state_file.exists())

            # Execute Enter Setup Mode
            rc_sm_go, p_sm_go = self._run_cli(["storage-setup-mode", "--action", "enter", "--release-arrays"])

        self.assertEqual(rc_sm_go, 0)
        self.assertTrue(p_sm_go["ok"])
        self.assertTrue(setup_state_file.is_file())
        self.assertTrue(p_sm_go["setup_mode"]["active"])
        mock_teardown.assert_called_once()
        self.assertFalse(mock_teardown.call_args.kwargs["restore_exports"])
        mock_unexpose_master.assert_called_once()
        mock_deprov_clone.assert_called_once()
        self.assertIn(["systemctl", "disable", "--now", "nas-game-updater-vm.timer"], setup_cmds)
        self.assertIn(["systemctl", "disable", "--now", "nas-game-updater-steam.timer"], setup_cmds)
        self.assertIn(["systemctl", "disable", "--now", "nas-game-updater-hoyo.timer"], setup_cmds)
        self.assertIn(["systemctl", "disable", "--now", "nas-clone-watcher.service"], setup_cmds)
        self.assertIn(["umount", "/var/lib/incus/storage-pools/hdd-pool"], setup_cmds)
        self.assertIn(["umount", "/mnt/media/hdd"], setup_cmds)
        self.assertNotIn(["umount", "/"], setup_cmds)
        self.assertIn(["vgchange", "-an", "vg_raid0"], setup_cmds)
        self.assertIn(["mdadm", "--stop", "/dev/md2"], setup_cmds)
        self.assertIn(["mdadm", "--stop", "/dev/md0"], setup_cmds)

        # Idempotent re-enter preserves saved enabled timers even when units are now stopped
        setup_cmds.clear()
        with (
            patch.object(api.ApiPaths, "from_env", return_value=custom_paths),
            patch.object(api, "query_systemd_units", return_value=units_after_enter),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(api.mm, "managed_targets", return_value=[]),
            patch.object(cs, "get_master_iscsi_status", return_value={"exposed": False, "active_sessions": []}),
            patch.object(cs, "get_clone_serving_statuses", return_value={}),
            patch.object(api.sm, "parse_proc_mounts", return_value=[]),
            patch.object(api.uag, "detach_kpartx_maps"),
            patch.object(nc, "udev_settle"),
        ):
            rc_re, p_re = self._run_cli(["storage-setup-mode", "--action", "enter"])
        self.assertEqual(rc_re, 0)
        self.assertTrue(p_re["setup_mode"]["saved_units"]["nas-game-updater-vm.timer"]["was_enabled"])

        # Verify cmd_storage_status includes setup_mode & md_arrays
        with (
            patch.object(api.ApiPaths, "from_env", return_value=custom_paths),
            patch.object(api.sm, "collect_storage_inventory", return_value={"disks": [], "md_arrays": [], "pvs": [], "vgs": [], "lvs": [], "host_mounts": [], "paths": {}, "tools": {}, "supported_raid_types": []}),
            patch.object(cs, "get_clone_serving_statuses", return_value={}),
            patch.object(cs, "get_master_iscsi_status", return_value={"exposed": False, "targets": [], "saved_targets": []}),
        ):
            rc_ss, p_ss = self._run_cli(["storage-status"])
        self.assertEqual(rc_ss, 0)
        self.assertTrue(p_ss["setup_mode"]["active"])

        # Exit Setup Mode restores previously enabled timers + watcher and deletes state file
        exit_cmds: list[list[str]] = []
        with (
            patch.object(api.ApiPaths, "from_env", return_value=custom_paths),
            patch.object(api, "query_systemd_units", return_value=units_after_enter),
            patch.object(nc, "run_capture", side_effect=lambda cmd, env=None, timeout=None: exit_cmds.append(list(cmd)) or _cp(0, "")),
        ):
            rc_ex, p_ex = self._run_cli(["storage-setup-mode", "--action", "exit"])
        self.assertEqual(rc_ex, 0)
        self.assertTrue(p_ex["ok"])
        self.assertFalse(setup_state_file.exists())
        self.assertFalse(p_ex["setup_mode"]["active"])
        for u in (
            "nas-game-updater-vm.timer",
            "nas-game-updater-steam.timer",
            "nas-game-updater-hoyo.timer",
            "nas-clone-watcher.service",
        ):
            self.assertIn(["systemctl", "enable", "--now", u], exit_cmds)

    def test_batch_game_install_uninstall_endpoints(self) -> None:
        recorded: list[list[str]] = []

        def fake_run(cmd: list[str], env=None, timeout=None):
            recorded.append(list(cmd))
            if cmd[:2] == ["systemctl", "show"]:
                return _cp(0, stdout="LoadState=not-found\nActiveState=inactive\nSubState=dead\nMainPID=0\n")
            if cmd[:2] == ["systemctl", "reset-failed"]:
                return _cp(0)
            if cmd[0] == "systemd-run":
                return _cp(0)
            return _cp(0)

        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_run),
            patch.object(nc, "is_lock_busy", return_value=False),
        ):
            rc_us, p_us = self._run_cli(["uninstall-steam", "--appid", "570,730,570", "--no-refresh-clones"])
            rc_ih, p_ih = self._run_cli(["install-hoyo", "--biz", "nap_global,hkrpg_global,NAP_GLOBAL", "--audio", "ja-jp,en-us", "--no-refresh-clones"])
            rc_uh, p_uh = self._run_cli(["uninstall-hoyo", "--biz", "nap_global,hkrpg_global", "--refresh-clones"])
            rc_bg, p_bg = self._run_cli([
                "batch-games",
                "--uninstall-steam", "570",
                "--uninstall-hoyo", "nap_global",
                "--install-steam", "730,440",
                "--install-hoyo", "hkrpg_global",
                "--audio", "ja-jp",
                "--validate",
                "--refresh-clones",
            ])

        self.assertEqual((rc_us, rc_ih, rc_uh, rc_bg), (0, 0, 0, 0))
        self.assertEqual(p_us["appids"], ["570", "730"])
        self.assertEqual(p_ih["biz_list"], ["nap_global", "hkrpg_global"])
        self.assertEqual(p_uh["biz_list"], ["nap_global", "hkrpg_global"])
        self.assertEqual(p_bg["action"], "batch-manage")

        run_cmds = [c for c in recorded if c[0] == "systemd-run"]
        self.assertEqual(len(run_cmds), 4)
        self.assertIn("--uninstall-steam", run_cmds[0])
        self.assertIn("570,730", run_cmds[0])
        self.assertIn("--install-hoyo", run_cmds[1])
        self.assertIn("nap_global,hkrpg_global", run_cmds[1])
        self.assertIn("--uninstall-hoyo", run_cmds[2])
        self.assertIn("nap_global,hkrpg_global", run_cmds[2])
        for tok in ("--uninstall-steam", "570", "--uninstall-hoyo", "nap_global", "--install-steam", "730,440", "--install-hoyo", "hkrpg_global", "--validate", "--refresh-clones"):
            self.assertIn(tok, run_cmds[3])

        # Reject 228980 inside batch uninstall and reject empty batch-games
        rc_bad1, p_bad1 = self._run_cli(["--cockpit", "uninstall-steam", "--appid", "570,228980"])
        self.assertEqual(rc_bad1, 0)
        self.assertEqual(p_bad1["code"], "VALIDATION_ERROR")

        rc_bad2, p_bad2 = self._run_cli(["--cockpit", "batch-games"])
        self.assertEqual(rc_bad2, 0)
        self.assertEqual(p_bad2["code"], "VALIDATION_ERROR")

    def test_install_queue_endpoints_nonblocking_dedup_secrets_and_status(self) -> None:
        recorded: list[list[str]] = []
        active_state_map: dict[str, str] = {}

        def fake_run(cmd: list[str], env=None, timeout=None):
            recorded.append(list(cmd))
            if cmd[:2] == ["systemctl", "show"]:
                lines = []
                for unit in cmd[2:]:
                    if unit.startswith("--"):
                        continue
                    act = active_state_map.get(unit, "inactive")
                    lines.append(
                        f"Id={unit}\nLoadState=loaded\nActiveState={act}\nSubState={'running' if act != 'inactive' else 'dead'}\nMainPID={'4242' if act != 'inactive' else '0'}\n"
                    )
                return _cp(0, stdout="\n".join(lines))
            return _cp(0, stdout="")

        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_run),
            patch.object(nc, "is_lock_busy", return_value=False),
        ):
            # 1) First game queued while idle -> starts immediately with --process-queue
            rc1, p1 = self._run_cli(
                [
                    "queue-add",
                    "--kind",
                    "install-steam",
                    "--appid",
                    "570",
                    "--branch",
                    "beta",
                    "--name",
                    "Dota 2",
                    "--refresh-clones",
                ]
            )
            self.assertEqual(rc1, 0)
            self.assertTrue(p1["ok"])
            self.assertTrue(p1["queued"])
            self.assertTrue(p1["started"])
            self.assertFalse(p1["deduplicated"])
            self.assertEqual(p1["unit"], "nas-game-manager-manual.service")
            self.assertTrue(p1["queue"]["worker_active"])
            self.assertEqual(p1["queue"]["pending_count"], 1)

            # 2) While manager queue worker is active, queueing a second game must NOT block or re-launch systemd-run
            active_state_map["nas-game-manager-manual.service"] = "active"
            rc2, p2 = self._run_cli(
                [
                    "queue-add",
                    "--kind",
                    "install-hoyo",
                    "--biz",
                    "nap_global",
                    "--audio",
                    "ja-jp,en-us",
                    "--name",
                    "Zenless Zone Zero",
                    "--refresh-clones",
                ]
            )
            self.assertEqual(rc2, 0)
            self.assertTrue(p2["ok"])
            self.assertTrue(p2["queued"])
            self.assertFalse(p2["started"])
            self.assertIsNone(p2["waiting_for_unit"])
            self.assertEqual(p2["item"]["position"], 2)
            self.assertEqual(p2["queue"]["pending_count"], 2)

            # 3) Exact duplicate pending item deduplicates cleanly
            rc_dup, p_dup = self._run_cli(
                [
                    "queue-add",
                    "--kind",
                    "install-hoyo",
                    "--biz",
                    "nap_global",
                    "--audio",
                    "ja-jp,en-us",
                    "--name",
                    "Zenless Zone Zero",
                    "--refresh-clones",
                ]
            )
            self.assertEqual(rc_dup, 0)
            self.assertTrue(p_dup["deduplicated"])
            self.assertEqual(p_dup["queue"]["pending_count"], 2)

            # 4) Beta password via stdin is stored in a 0600 secret file and never written to queue JSON or argv
            with patch.object(api.sys, "stdin", io.StringIO("my-secret-beta-pw\n")):
                rc_pw, p_pw = self._run_cli(
                    [
                        "queue-add",
                        "--kind",
                        "install-steam",
                        "--appid",
                        "730",
                        "--branch",
                        "privbeta",
                        "--beta-password-stdin",
                        "--name",
                        "CS2",
                    ]
                )
            self.assertEqual(rc_pw, 0)
            pw_item_id = p_pw["item"]["id"]
            self.assertTrue(p_pw["item"]["params"]["has_beta_password"])
            q_path = nc.install_queue_file_for_lock(self.paths.lock_file)
            self.assertNotIn("my-secret-beta-pw", q_path.read_text(encoding="utf-8"))
            secret_path = nc.install_queue_secrets_dir_for_path(q_path) / pw_item_id
            self.assertTrue(secret_path.is_file())
            self.assertEqual(secret_path.stat().st_mode & 0o777, 0o600)

            # 5) queue-remove deletes pending item and its secret file
            rc_rm, p_rm = self._run_cli(["queue-remove", "--id", pw_item_id])
            self.assertEqual(rc_rm, 0)
            self.assertFalse(secret_path.exists())
            self.assertEqual(p_rm["queue"]["pending_count"], 2)

            # Only the first game launched systemd-run
            run_cmds = [c for c in recorded if c[0] == "systemd-run"]
            self.assertEqual(len(run_cmds), 1)
            self.assertIn("--process-queue", run_cmds[0])
            self.assertFalse(any("my-secret-beta-pw" in tok for tok in run_cmds[0]))

            # 6) status includes install_queue
            with (
                patch.object(nc, "get_lv_info", return_value=None),
                patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
                patch.object(nc, "is_mountpoint", return_value=False),
                patch.object(nc, "find_mounted_children", return_value=[]),
                patch.object(cs, "verify_master_quiescent"),
                patch.object(cs, "get_clone_serving_statuses", return_value={}),
            ):
                rc_st, st_payload = self._run_cli(["status"])
            self.assertEqual(rc_st, 0)
            self.assertTrue(st_payload["install_queue"]["worker_active"])
            self.assertEqual(st_payload["install_queue"]["pending_count"], 2)

            # 7) When a non-queue updater holds the lock, queue-add still succeeds with waiting_for_unit
            active_state_map.clear()
            active_state_map["nas-game-updater-steam.service"] = "active"
            def _reset_idle(data: dict) -> None:
                data["worker_state"] = "idle"
                data["worker_active"] = False
                data["worker_starting_at"] = None
            nc.update_install_queue(q_path, _reset_idle)
            rc_wait, p_wait = self._run_cli(
                ["queue-add", "--kind", "install-steam", "--appid", "440", "--name", "TF2"]
            )
            self.assertEqual(rc_wait, 0)
            self.assertTrue(p_wait["queued"])
            self.assertFalse(p_wait["started"])
            self.assertEqual(p_wait["waiting_for_unit"], "nas-game-updater-steam.service")

            # 8) queue-start launches pending queue once updater goes idle
            active_state_map.clear()
            rc_start, p_start = self._run_cli(["queue-start"])
            self.assertEqual(rc_start, 0)
            self.assertTrue(p_start["started"])
            self.assertEqual(len([c for c in recorded if c[0] == "systemd-run"]), 2)

            # 9) queue-clear removes pending items cleanly
            rc_clr, p_clr = self._run_cli(["queue-clear", "--scope", "pending"])
            self.assertEqual(rc_clr, 0)
            self.assertEqual(p_clr["removed_count"], 3)
            self.assertEqual(p_clr["queue"]["pending_count"], 0)

    def test_storage_targeted_locking_allows_non_conflicting_ops_while_game_job_runs(self) -> None:
        dotenv_path = self.tmp_path / ".env"
        dotenv_path.write_text(
            "NAS_VG=vg_raid0\n"
            "NAS_MASTER_LV=lv_game_master\n"
            "NAS_THINPOOL_LV=thinpool_game\n"
            "NAS_CLONES=lv_game_pc1\n"
            f"NAS_MOUNT_DIR={self.paths.mount_dir}\n"
            "STEAM_DOWNLOAD_STAGING=/mnt/media/hdd/steam-staging\n",
            encoding="utf-8",
        )
        custom_paths = api.ApiPaths(
            repo_dir=self.paths.repo_dir,
            schedule_config=self.sched_cfg,
            watcher_config=self.watch_cfg,
            systemd_dir=self.systemd_dir,
            lock_file=self.lock_file,
            log_dir=self.log_dir,
            vg="vg_raid0",
            master_lv="lv_game_master",
            thinpool_lv="thinpool_game",
            vm_name="tiny10",
            mount_dir=self.paths.mount_dir,
            run_as_user="nasuser",
            python_bin=sys.executable,
            clone_state_dir=self.paths.clone_state_dir,
            maintenance_state_dir=self.paths.maintenance_state_dir,
            master_lio_backup=self.tmp_path / "master_lio_backup.json",
            vm_status_log=self.paths.vm_status_log,
            env_file=dotenv_path,
            setup_mode_state_file=self.tmp_path / "setup_mode_state.json",
        )

        def fake_clone_ids(vg: str, lv: str) -> set[str]:
            return {f"/dev/{vg}/{lv}", f"/dev/mapper/{vg}-{lv}"}

        def fake_canon_ids(dev: str) -> set[str]:
            return {dev}

        fake_mounts = [
            {"device": "/dev/vg_raid0/media", "mountpoint": "/mnt/media", "fstype": "ext4"},
            {"device": "/dev/vg_other/archive", "mountpoint": "/mnt/archive", "fstype": "ext4"},
        ]

        updater_lock = nc.ExclusiveLock(self.lock_file)
        self.assertTrue(updater_lock.acquire())
        try:
            with (
                patch.object(api.ApiPaths, "from_env", return_value=custom_paths),
                patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
                patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
                patch.object(nc, "clone_dev_identities", side_effect=fake_clone_ids),
                patch.object(nc, "canonical_dev_identities", side_effect=fake_canon_ids),
                patch.object(api.sm, "parse_proc_mounts", return_value=fake_mounts),
                patch.object(api.sm, "query_lvs", return_value=[]),
                patch.object(api.sm, "query_pvs", return_value=[]),
                patch.object(api.sm, "create_lvm_volume", return_value={"dry_run": False, "vg": "vg_raid0", "lv": "media", "commands": ["lvcreate ..."]}) as mock_lv_create,
                patch.object(api.sm, "manage_volume_group", return_value={"dry_run": False, "vg": "vg_raid0", "commands": ["vgextend ..."]}) as mock_vg,
                patch.object(api.sm, "add_disk_partition", return_value={"dry_run": False, "device": "/dev/sda", "commands": ["sfdisk ..."]}) as mock_part_add,
                patch.object(api.sm, "partition_and_format_device", return_value={"dry_run": False, "device": "/dev/vg_raid0/media", "commands": ["mkfs.ext4 ..."]}) as mock_fmt,
                patch.object(api.sm, "mount_host_filesystem", return_value={"dry_run": False, "mount_point": "/mnt/data", "commands": ["mount ..."]}) as mock_mnt,
                patch.object(api.sm, "unmount_host_filesystem", return_value={"dry_run": False, "mount_point": "/mnt/archive", "commands": ["umount ..."]}) as mock_umnt,
                patch.object(api.sm, "remove_lvm_volume", return_value={"dry_run": False, "vg": "vg_raid0", "lv": "media_scratch", "commands": ["lvremove ..."]}) as mock_lv_rm,
                patch.object(api.sm, "remove_volume_group", return_value={"dry_run": False, "vg": "vg_other", "commands": ["vgremove ..."]}) as mock_vg_rm,
                patch.object(api.sm, "attach_lvm_cache", return_value={"dry_run": False, "vg": "vg_raid0", "target_lv": "media_scratch", "commands": ["lvconvert ..."]}) as mock_cache,
                patch.object(api.sm, "setup_raid_lvm_stack", return_value={"dry_run": False, "vg": "vg_raid0", "layout": "direct_lv", "pool_name": "", "lv_name": "media", "commands": ["lvcreate ..."]}) as mock_raid,
            ):
                # 1. Allowed non-conflicting operations succeed while updater lock is held
                for argv in (
                    ["storage-lv-create", "--vg", "vg_raid0", "--lv", "media", "--kind", "thick", "--size", "200G"],
                    ["storage-lv-create", "--vg", "vg_raid0", "--lv", "media_thin", "--kind", "thin", "--thinpool", "thinpool_game", "--size", "200G"],
                    ["storage-vg", "--action", "extend", "--vg", "vg_raid0", "--devices", "/dev/sdz"],
                    ["storage-part-add", "--device", "/dev/sda", "--role", "lvm", "--size", "20G"],
                    ["storage-partition-format", "--device", "/dev/vg_raid0/media_scratch", "--scheme", "raw-ext4"],
                    ["storage-mount", "--device", "/dev/vg_raid0/media_scratch", "--mount-point", "/mnt/data"],
                    ["storage-unmount", "--target", "/mnt/archive"],
                    ["storage-lv-remove", "--vg", "vg_raid0", "--lv", "media_scratch"],
                    ["storage-vg-remove", "--vg", "vg_other", "--force-remove-lvs"],
                    ["storage-cache-attach", "--vg", "vg_raid0", "--target-lv", "media_scratch", "--fast-device", "/dev/nvme0n1p2"],
                    ["storage-raid-setup", "--vg", "vg_raid0", "--use-existing-vg", "--layout", "direct_lv", "--lv-name", "media", "--lv-size", "200G"],
                ):
                    rc, payload = self._run_cli(["--cockpit", *argv])
                    self.assertEqual(rc, 0, msg=f"Failed for {argv}: {payload}")
                    self.assertTrue(payload["ok"], msg=f"Expected ok=True for {argv}: {payload}")

                self.assertEqual(mock_lv_create.call_count, 2)
                mock_vg.assert_called_once()
                mock_part_add.assert_called_once()
                mock_fmt.assert_called_once()
                mock_mnt.assert_called_once()
                mock_umnt.assert_called_once()
                mock_lv_rm.assert_called_once()
                mock_vg_rm.assert_called_once()
                mock_cache.assert_called_once()
                mock_raid.assert_called_once()

                # 2. Conflicting operations touching game/staging/config resources still return LOCK_BUSY
                for argv in (
                    ["storage-lv-create", "--vg", "vg_raid0", "--lv", "lv_game_master", "--kind", "thick", "--size", "200G"],
                    ["storage-lv-remove", "--vg", "vg_raid0", "--lv", "lv_game_master"],
                    ["storage-vg-remove", "--vg", "vg_raid0"],
                    ["storage-partition-format", "--device", "/dev/vg_raid0/lv_game_master", "--scheme", "gpt-ntfs"],
                    ["storage-mount", "--device", "/dev/vg_raid0/media_scratch", "--mount-point", "/mnt/data", "--set-steam-staging"],
                    ["storage-unmount", "--target", "/mnt/media"],
                    ["storage-cache-attach", "--vg", "vg_raid0", "--target-lv", "thinpool_game", "--fast-device", "/dev/nvme0n1p2"],
                    ["storage-raid-setup", "--vg", "vg_other", "--devices", "/dev/sdx,/dev/sdy", "--update-env-paths"],
                    ["save-storage-paths", "--vg", "vg_raid0"],
                    ["storage-setup-staging", "--source-kind", "existing_mount", "--existing-path", "/mnt/data"],
                    ["storage-setup-mode", "--action", "enter"],
                ):
                    rc_busy, p_busy = self._run_cli(["--cockpit", *argv])
                    self.assertEqual(rc_busy, 0, msg=f"CLI error for {argv}: {p_busy}")
                    self.assertEqual(p_busy.get("code"), "LOCK_BUSY", msg=f"Expected LOCK_BUSY for {argv}: {p_busy}")

                # 3. Concurrent storage lock returns STORAGE_LOCK_BUSY even for non-game LV create
                storage_lock = nc.ExclusiveLock(nc.storage_lock_file_for_lock(self.lock_file))
                self.assertTrue(storage_lock.acquire())
                try:
                    rc_slk, p_slk = self._run_cli(
                        ["--cockpit", "storage-lv-create", "--vg", "vg_raid0", "--lv", "media", "--kind", "thick", "--size", "200G"]
                    )
                finally:
                    storage_lock.release()
                self.assertEqual(rc_slk, 0)
                self.assertEqual(p_slk.get("code"), "STORAGE_LOCK_BUSY")

                # 4. Online dm-cache tuning works even while updater lock is held, and forwards args cleanly
                with patch.object(
                    api.sm,
                    "tune_lvm_cache",
                    return_value={
                        "dry_run": False,
                        "vg": "vg_raid0",
                        "target_lv": "thinpool_game",
                        "lvchange_target": "vg_raid0/thinpool_game_tdata",
                        "cache_mode": "passthrough",
                        "migration_threshold": "512",
                        "commands": [
                            "lvchange --cachemode passthrough vg_raid0/thinpool_game_tdata",
                            "lvchange --cachesettings migration_threshold=512 vg_raid0/thinpool_game_tdata",
                        ],
                        "detail": "Updated dm-cache settings on vg_raid0/thinpool_game_tdata.",
                    },
                ) as mock_tune:
                    rc_tune, p_tune = self._run_cli(
                        [
                            "--cockpit",
                            "storage-cache-tune",
                            "--vg",
                            "vg_raid0",
                            "--target-lv",
                            "thinpool_game",
                            "--cache-mode",
                            "passthrough",
                            "--migration-threshold",
                            "512",
                        ]
                    )
                self.assertEqual(rc_tune, 0)
                self.assertTrue(p_tune["ok"])
                mock_tune.assert_called_once_with(
                    "vg_raid0",
                    "thinpool_game",
                    cache_mode="passthrough",
                    migration_threshold="512",
                    dry_run=False,
                )
        finally:
            updater_lock.release()

    def test_storage_health_and_disk_activity_endpoints(self) -> None:
        fake_inv = {
            "disks": [
                {"name": "/dev/sda", "kname": "sda", "media": "hdd", "model": "WD Red", "serial": "SN1", "size_bytes": 4_000_000_000_000, "partitions": []},
                {"name": "/dev/sdb", "kname": "sdb", "media": "hdd", "model": "WD Red", "serial": "SN2", "size_bytes": 4_000_000_000_000, "partitions": []},
            ],
            "md_arrays": [
                {
                    "name": "/dev/md0",
                    "kname": "md0",
                    "raid_level": "raid1",
                    "state": "clean, degraded",
                    "vg_name": "vg_raid0",
                    "raid_devices": 2,
                    "active_devices": 1,
                    "failed_devices": 1,
                    "spare_devices": 0,
                    "members": [
                        {"device": "/dev/sda", "state": "active", "is_faulty": False, "errors": 0},
                        {"device": "/dev/sdb", "state": "faulty", "is_faulty": True, "errors": 3},
                    ],
                }
            ],
            "pvs": [{"pv_name": "/dev/md0", "vg_name": "vg_raid0"}],
            "vgs": [{"vg_name": "vg_raid0"}],
            "lvs": [],
        }

        smart_calls: list[str] = []

        def fake_smart(dev: str) -> dict[str, Any]:
            smart_calls.append(dev)
            return {
                "device": dev,
                "model": "WD Red",
                "serial": "SN1" if dev.endswith("a") else "SN2",
                "protocol": "ata",
                "smart_supported": True,
                "smart_passed": True,
                "temperature_c": 36,
                "power_on_hours": 1000,
                "health_status": "healthy",
                "health_label": "Healthy",
                "warnings": [],
                "indicators": {"current_pending_sectors": 0},
                "error": "",
            }

        cache_path = self.tmp_path / "smart_health_cache.json"
        stats_seq = [
            {"sda": {"reads_completed": 10, "sectors_read": 100, "writes_completed": 5, "sectors_written": 50, "io_in_progress": 0, "io_ms": 10},
             "sdb": {"reads_completed": 20, "sectors_read": 200, "writes_completed": 10, "sectors_written": 100, "io_in_progress": 1, "io_ms": 20}},
            {"sda": {"reads_completed": 110, "sectors_read": 2148, "writes_completed": 55, "sectors_written": 1074, "io_in_progress": 2, "io_ms": 210},
             "sdb": {"reads_completed": 70, "sectors_read": 1224, "writes_completed": 35, "sectors_written": 612, "io_in_progress": 0, "io_ms": 120}},
        ]

        with (
            patch.dict(os.environ, {"NAS_SMART_CACHE_FILE": str(cache_path)}),
            patch.object(api.sm, "collect_storage_inventory", return_value=fake_inv),
            patch.object(api.sm, "query_disk_smart", side_effect=fake_smart),
            patch.object(api.sm.shutil, "which", return_value="/usr/sbin/smartctl"),
            patch.object(api.sm, "parse_proc_diskstats", side_effect=stats_seq),
            patch.object(api.time, "sleep"),
            patch.object(api.time, "monotonic", side_effect=[100.0, 101.0]),
        ):
            # 1. First storage-health call polls SMART and detects degraded RAID + faulty /dev/sdb
            rc1, p1 = self._run_cli(["--cockpit", "storage-health"])
            self.assertEqual(rc1, 0)
            self.assertTrue(p1["ok"])
            self.assertEqual(p1["overall_raid_status"], "degraded")
            self.assertIn("/dev/sdb", p1["failing_disks"])
            self.assertFalse(p1["smart_cache"]["cached"])
            self.assertEqual(len(smart_calls), 2)

            # 2. Second storage-health call hits 30-min cache (no extra smartctl calls)
            rc2, p2 = self._run_cli(["--cockpit", "storage-health"])
            self.assertEqual(rc2, 0)
            self.assertTrue(p2["smart_cache"]["cached"])
            self.assertEqual(len(smart_calls), 2)

            # 3. Single-shot storage-disk-activity returns per-disk Read, Write, and IOPS
            rc3, p3 = self._run_cli(["--cockpit", "storage-disk-activity", "--vg", "vg_raid0", "--interval", "1.0"])
            self.assertEqual(rc3, 0)
            self.assertTrue(p3["ok"])
            self.assertEqual(len(p3["disks"]), 2)
            sda = next(d for d in p3["disks"] if d["stat_kname"] == "sda")
            self.assertAlmostEqual(sda["read_iops"], 100.0)
            self.assertAlmostEqual(sda["write_iops"], 50.0)
            self.assertAlmostEqual(sda["total_iops"], 150.0)
            self.assertGreater(sda["read_bytes_per_sec"], 0)
            self.assertGreater(p3["totals"]["total_iops"], 0)

    def test_clone_activity_endpoint_uses_read_only_monitor(self) -> None:
        sample = {
            "ok": True,
            "interval_sec": 1.0,
            "clones": [
                {
                    "clone_lv": "lv_game_pc1",
                    "available": True,
                    "read_bytes_per_sec": 1024.0,
                    "write_bytes_per_sec": 512.0,
                    "total_iops": 12.0,
                    "avg_total_latency_ms": 3.5,
                }
            ],
            "all_clients": {"total_iops": 12.0, "avg_total_latency_ms": 3.5},
            "cache": {"backend": "zfs-arc", "available": True, "read_hit_percent": 95.0},
            "suggestions": [],
        }
        calls: list[dict[str, Any]] = []

        class FakeMonitor:
            def __init__(self, **kwargs: Any) -> None:
                calls.append(kwargs)

            def sample(self) -> dict[str, Any]:
                return sample

        with (
            patch.object(api.iotel, "CloneActivityMonitor", FakeMonitor),
            patch.object(api.time, "sleep") as sleep_mock,
        ):
            rc, payload = self._run_cli(
                ["--cockpit", "clone-activity", "--interval", "0.25"]
            )
        self.assertEqual(rc, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["clones"][0]["clone_lv"], "lv_game_pc1")
        self.assertEqual(calls[0]["vg"], "vg_raid0")
        self.assertEqual(calls[0]["backend"], "lvm")
        self.assertEqual(calls[0]["cache_interval_sec"], 5.0)
        sleep_mock.assert_called_once_with(0.25)

    def test_fco_wine_backend_status_setup_live_frame_and_recordings(self) -> None:
        fake_repo = self.tmp_path / "repo_wine"
        wine_dir = fake_repo / "wine"
        rec_dir = wine_dir / "recordings"
        rec_dir.mkdir(parents=True)
        (wine_dir / "fco_update_wine.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        (wine_dir / "wine_host_session.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        (wine_dir / "fco-wine-20261229-040000.log").write_text("[*] Archived wine log\n", encoding="utf-8")
        (fake_repo / "install_schedule.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")

        rec_file = rec_dir / "fco-20261229-040000-update.mp4"
        rec_file.write_bytes(b"FAKE_MP4_PAYLOAD_123456")
        outside_mp4 = self.tmp_path / "outside.mp4"
        outside_mp4.write_bytes(b"SECRET_MP4")
        (rec_dir / "escape.mp4").symlink_to(outside_mp4)

        wine_log = self.tmp_path / "fco_wine_status.log"
        wine_log.write_text("[*] UI detector ready: tesseract OCR\nSTATUS=NO_UPDATE\n", encoding="utf-8")
        live_jpg = self.tmp_path / "fco_live.jpg"
        live_jpg.write_bytes(b"\xff\xd8\xff\xe0FAKEJPEG")
        sess_json = self.tmp_path / "fco_wine_session.json"
        sess_json.write_text(
            json.dumps({"active": True, "mode": "setup", "pid": os.getpid(), "display": ":99", "vnc_port": 5999}),
            encoding="utf-8",
        )
        dotenv_path = self.tmp_path / ".env"
        dotenv_path.write_text("NAS_RUN_AS_USER=nasuser\nFCO_BACKEND=wine\n", encoding="utf-8")
        prefix_dir = self.tmp_path / "fco_pfx"
        (prefix_dir / "drive_c" / "Program Files (x86)" / "Garena" / "Garena" / "2.0.1909.2618").mkdir(parents=True)
        (prefix_dir / "drive_c" / "Program Files (x86)" / "Garena" / "Garena" / "Garena.exe").write_bytes(b"MZ")
        (prefix_dir / "drive_c" / "Program Files (x86)" / "Garena" / "Garena" / "2.0.1909.2618" / "gxxupdate.exe").write_bytes(b"MZ")

        custom_paths = api.ApiPaths(
            repo_dir=fake_repo,
            schedule_config=self.sched_cfg,
            watcher_config=self.watch_cfg,
            systemd_dir=self.systemd_dir,
            lock_file=self.lock_file,
            log_dir=self.log_dir,
            vg="vg_raid0",
            master_lv="lv_game_master",
            thinpool_lv="thinpool_game",
            vm_name="tiny10",
            mount_dir=self.tmp_path / "mnt",
            run_as_user="nasuser",
            python_bin=sys.executable,
            clone_state_dir=self.tmp_path / "clone-state",
            maintenance_state_dir=self.tmp_path / "maintenance-state",
            env_file=dotenv_path,
            fco_wine_status_log=wine_log,
            fco_wine_session_file=sess_json,
            fco_wine_live_frame=live_jpg,
        )

        with (
            patch.object(api.ApiPaths, "from_env", return_value=custom_paths),
            patch.dict(os.environ, {"NAS_ENV_FILE": str(dotenv_path), "FCO_WINE_PREFIX": str(prefix_dir)}, clear=False),
            patch.object(api.shutil, "which", side_effect=lambda cmd, path=None: f"/usr/bin/{cmd}" if cmd in {"Xvfb", "xdotool", "tesseract", "x11vnc", "ffmpeg", "umu-run", "systemd-run"} else None),
            patch.object(nc, "get_lv_info", return_value=None),
            patch.object(nc, "get_incus_vm_state", return_value="NOT_INSTALLED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(cs, "verify_master_quiescent"),
            patch.object(cs, "get_clone_serving_statuses", return_value={}),
            patch.object(cs, "get_master_iscsi_status", return_value={"exposed": False, "state": "UNEXPOSED", "backstores": [], "targets": [], "active_sessions": [], "has_saved_backup": False, "saved_backstores": [], "saved_targets": [], "backup_file": "", "can_expose": False, "can_unexpose": False}),
        ):
            rc_st, st = self._run_cli(["status"])
            self.assertEqual(rc_st, 0)
            self.assertEqual(st["fco"]["backend"], "wine")
            self.assertTrue(st["fco"]["wine"]["deps_ready"])
            self.assertTrue(st["fco"]["wine"]["garena_installed"])
            self.assertTrue(st["fco"]["wine"]["gxxupdate_found"])
            self.assertTrue(st["fco"]["wine"]["session"]["active"])
            self.assertEqual([r["name"] for r in st["fco"]["wine"]["recordings"]], [rec_file.name])
            self.assertEqual([f["name"] for f in st["vm"]["logs"]], ["fco-wine-20261229-040000.log"])
            self.assertEqual(st["vm"]["games"][0]["backend"], "wine")

            # Live frame, wine log, archived wine log, chunked MP4 read & symlink guards
            rc_lf, lf = self._run_cli(["fco-wine-live-frame"])
            self.assertEqual(rc_lf, 0)
            self.assertTrue(lf["exists"])
            self.assertTrue(lf["data_base64"])

            rc_wl, wl = self._run_cli(["read-vm-log", "--source", "wine"])
            self.assertEqual(rc_wl, 0)
            self.assertIn("STATUS=NO_UPDATE", wl["content"])

            rc_af, af = self._run_cli(["read-vm-log", "--source", "file", "--name", "fco-wine-20261229-040000.log"])
            self.assertEqual(rc_af, 0)
            self.assertIn("Archived wine log", af["content"])

            rc_rd, rd = self._run_cli(["fco-wine-read-recording", "--name", rec_file.name, "--offset", "0", "--length", "10"])
            self.assertEqual(rc_rd, 0)
            self.assertEqual(rd["bytes_read"], 10)
            self.assertFalse(rd["eof"])

            rc_sym, sym_err = self._run_cli(["--cockpit", "fco-wine-read-recording", "--name", "escape.mp4"])
            self.assertEqual(rc_sym, 0)
            self.assertEqual(sym_err["code"], "VALIDATION_ERROR")

            # fco-set-backend updates .env and refreshes vm service unit if installed
            (self.systemd_dir / "nas-game-updater-vm.service").write_text("[Service]\n", encoding="utf-8")
            with patch.object(nc, "run_capture", return_value=_cp(0, "ok")) as mock_cap:
                rc_be, be = self._run_cli(["fco-set-backend", "--backend", "vm", "--region", "TH", "--record-video", "false"])
            self.assertEqual(rc_be, 0)
            self.assertEqual(be["backend"], "vm")
            self.assertTrue(be["service_updated"])
            self.assertIn("FCO_BACKEND=vm", dotenv_path.read_text(encoding="utf-8"))
            self.assertTrue(any("install_schedule.sh" in " ".join(c.args[0]) for c in mock_cap.call_args_list))

            # fco-wine-setup launches systemd-run on wine_host_session.py
            with patch.object(nc, "run_capture", return_value=_cp(0, "ok")) as mock_cap2:
                rc_su, su = self._run_cli(["fco-wine-setup"])
            self.assertEqual(rc_su, 0)
            self.assertEqual(su["mode"], "setup")
            self.assertTrue(any("wine_host_session.py" in " ".join(c.args[0]) and "--mode" in c.args[0] for c in mock_cap2.call_args_list))

            # fco-wine-delete-recording removes file safely
            rc_del, dl = self._run_cli(["fco-wine-delete-recording", "--name", rec_file.name])
            self.assertEqual(rc_del, 0)
            self.assertEqual(dl["recordings"], [])
            self.assertFalse(rec_file.exists())

    def test_set_master_initiator_and_flush_l2arc_endpoints(self) -> None:
        from unittest.mock import MagicMock

        # 1. set-master-initiator validation (static without initiators)
        rc_bad, err_bad = self._run_cli(["--cockpit", "set-master-initiator", "--acl-mode", "static"])
        self.assertEqual(rc_bad, 0)
        self.assertFalse(err_bad["ok"])
        self.assertEqual(err_bad["code"], "VALIDATION_ERROR")

        # 2. set-master-initiator happy path
        fake_res = {
            "changed": True,
            "backend": "lio-backup",
            "exposed": False,
            "vg": self.paths.vg,
            "lv": self.paths.master_lv,
            "target_iqn": "iqn.2026-01.lan.nas:game-master",
            "acl_mode": "static",
            "initiator_iqns": ["iqn.1991-05.com.microsoft:admin-pc2"],
            "detail": "Updated saved master iSCSI initiator ACLs.",
        }
        with (
            patch.object(api, "require_privileged"),
            patch.object(api, "query_systemd_units", return_value={}),
            patch.object(api, "_check_busy_or_raise"),
            patch.object(api.mm, "is_managed", return_value=False),
            patch.object(api, "_acquire_exclusive_lock_or_raise", return_value=MagicMock()),
            patch.object(cs, "set_master_initiator_acls", return_value=fake_res) as mock_set_init,
        ):
            rc_ok, out_ok = self._run_cli(
                [
                    "set-master-initiator",
                    "--acl-mode",
                    "static",
                    "--initiators",
                    "iqn.1991-05.com.microsoft:admin-pc2",
                ]
            )
        self.assertEqual(rc_ok, 0)
        self.assertTrue(out_ok["ok"])
        self.assertEqual(out_ok["initiator_iqns"], ["iqn.1991-05.com.microsoft:admin-pc2"])
        mock_set_init.assert_called_once()

        # 3. storage-zfs-pool-manage --action flush_l2arc
        fake_flush = {
            "dry_run": True,
            "pool": "zpool_games",
            "action": "flush_l2arc",
            "flushed_devices": ["/dev/nvme0n1p2"],
            "commands": [
                "zpool remove zpool_games /dev/nvme0n1p2",
                "zpool labelclear -f /dev/nvme0n1p2",
                "zpool add -f zpool_games cache /dev/nvme0n1p2",
            ],
            "detail": "Dry-run: would flush L2ARC cache (/dev/nvme0n1p2) on ZFS pool 'zpool_games'.",
        }
        with patch.object(api.zb, "manage_zpool", return_value=fake_flush) as mock_zm:
            rc_fl, out_fl = self._run_cli(
                ["storage-zfs-pool-manage", "--pool", "zpool_games", "--action", "flush_l2arc", "--dry-run"]
            )
        self.assertEqual(rc_fl, 0)
        self.assertTrue(out_fl["ok"])
        self.assertEqual(out_fl["flushed_devices"], ["/dev/nvme0n1p2"])
        mock_zm.assert_called_once()

    def test_set_clone_initiator_endpoint(self) -> None:
        from unittest.mock import MagicMock

        # Invalid initiator IQN must be rejected (static with no initiators now defaults)
        rc_bad, err_bad = self._run_cli(
            [
                "--cockpit",
                "set-clone-initiator",
                "--clone",
                "lv_game_pc1",
                "--acl-mode",
                "static",
                "--initiators",
                "not-an-iqn",
            ]
        )
        self.assertEqual(rc_bad, 0)
        self.assertFalse(err_bad["ok"])
        self.assertEqual(err_bad["code"], "VALIDATION_ERROR")

        fake_res = {
            "changed": True,
            "backend": "lio",
            "vg": self.paths.vg,
            "lv": "lv_game_pc1",
            "target_iqn": "iqn.2026-01.lan.nas:game-pc1",
            "acl_mode": "static",
            "initiator_iqns": ["iqn.1991-05.com.microsoft:pc1"],
            "detail": "Updated iSCSI initiator ACLs for lv_game_pc1.",
        }
        with (
            patch.object(api, "require_privileged"),
            patch.object(api, "query_systemd_units", return_value={}),
            patch.object(api, "_check_busy_or_raise"),
            patch.object(api.mm, "is_managed", return_value=False),
            patch.object(api, "_acquire_exclusive_lock_or_raise", return_value=MagicMock()),
            patch.object(cs, "set_clone_initiator_acls", return_value=fake_res) as mock_set_init,
        ):
            rc_ok, out_ok = self._run_cli(
                [
                    "set-clone-initiator",
                    "--clone",
                    "lv_game_pc1",
                    "--acl-mode",
                    "static",
                    "--initiators",
                    "iqn.1991-05.com.microsoft:pc1",
                ]
            )
        self.assertEqual(rc_ok, 0)
        self.assertTrue(out_ok["ok"])
        self.assertEqual(out_ok["initiator_iqns"], ["iqn.1991-05.com.microsoft:pc1"])
        mock_set_init.assert_called_once()
        self.assertEqual(mock_set_init.call_args.args[1], "lv_game_pc1")

    def test_garena_endpoints_and_schedule(self) -> None:
        # 1. save-schedule --target garena (custom interval X=45 and daily times)
        recorded: list[list[str]] = []

        def fake_run(cmd: list[str], env=None, timeout=None):
            recorded.append(list(cmd))
            return _cp(0, stdout="ok")

        with patch.object(nc, "run_capture", side_effect=fake_run):
            rc_int, out_int = self._run_cli(
                ["save-schedule", "--target", "garena", "--mode", "interval", "--interval", "45"]
            )
            rc_day, out_day = self._run_cli(
                ["save-schedule", "--target", "garena", "--mode", "daily", "--times", "04:00,16:30"]
            )
        self.assertEqual(rc_int, 0)
        self.assertTrue(out_int["ok"])
        self.assertEqual(out_int["interval_min"], 45)
        self.assertEqual(out_int["mode"], "interval")
        self.assertIn("--garena-interval", recorded[0])
        self.assertIn("45", recorded[0])

        self.assertEqual(rc_day, 0)
        self.assertTrue(out_day["ok"])
        self.assertEqual(out_day["mode"], "daily")
        self.assertEqual(out_day["times"], ["04:00", "16:30"])
        self.assertIn("--garena-times", recorded[1])
        self.assertIn("04:00,16:30", recorded[1])

        # 2. garena-set-path validates and writes NAS_GARENA_SUBDIR to .env
        dot_env = self.tmp_path / "test.env"
        dot_env.write_text("NAS_RUN_AS_USER=nasuser\n", encoding="utf-8")

        def _run_with_env(argv: list[str]) -> tuple[int, dict]:
            buf = io.StringIO()
            env_patch = {
                "NAS_SCHEDULE_CONFIG": str(self.sched_cfg),
                "NAS_WATCHER_CONFIG": str(self.watch_cfg),
                "NAS_SYSTEMD_DIR": str(self.systemd_dir),
                "NAS_LOCK_FILE": str(self.lock_file),
                "NAS_LOG_DIR": str(self.log_dir),
                "NAS_MOUNT_DIR": str(self.paths.mount_dir),
                "NAS_CLONE_STATE_DIR": str(self.paths.clone_state_dir),
                "NAS_MAINTENANCE_STATE_DIR": str(self.paths.maintenance_state_dir),
                "NAS_RUN_AS_USER": "nasuser",
                "NAS_ENV_FILE": str(dot_env),
                "NAS_ALLOW_NONROOT_TEST": "1",
            }
            with patch.dict(os.environ, env_patch, clear=False):
                with redirect_stdout(buf):
                    rc_val = api.main(argv)
            return rc_val, json.loads(buf.getvalue())

        rc_bad, err_bad = _run_with_env(["--cockpit", "garena-set-path", "--subdir", "../escape"])
        self.assertEqual(rc_bad, 0)
        self.assertFalse(err_bad["ok"])
        self.assertEqual(err_bad["code"], "VALIDATION_ERROR")

        rc_set, out_set = _run_with_env(["garena-set-path", "--subdir", "Garena/32837"])
        self.assertEqual(rc_set, 0)
        self.assertTrue(out_set["ok"])
        self.assertEqual(out_set["subdir"], "Garena/32837")
        self.assertIn("NAS_GARENA_SUBDIR=Garena/32837", dot_env.read_text(encoding="utf-8"))

        # 3. garena-status merges live remote build info with cached state
        from fco import gpipe_client as gp

        fake_remote = gp.RemoteBuildInfo(
            app_id=32837,
            branch_id=179,
            country="VN",
            language="en",
            app_status=1,
            build_id=6156,
            build_name="FCOVN Live",
            description="",
            create_time=0,
            update_time=0,
            index_torrent_hash="a" * 40,
            object_torrent_hash="b" * 40,
            patch_torrent_hash="",
            depots=(gp.DepotInfo(depot_id=70, index_hash="C" * 40, unit_id=122, size=1024000, priority=1),),
            cdn_endpoints=(gp.CdnEndpoint(base_url="http://cdn.test/c0=", concurrency=4),),
            p2p_seeds=(),
        )
        gp.write_state_file(
            self.paths.clone_state_dir / gp.GARENA_STATE_FILENAME,
            {
                "subdir": "Garena/32837",
                "installed": True,
                "local_build_id": 6150,
                "local_build_name": "Old Build",
                "remote_build_id": 6150,
                "remote_build_name": "Old Build",
                "status_label": "UP TO DATE",
                "download_bytes": 0,
            },
        )
        with patch.object(gp.GPipeClient, "fetch_latest_build", return_value=fake_remote):
            rc_st, out_st = _run_with_env(["garena-status"])
        self.assertEqual(rc_st, 0)
        self.assertTrue(out_st["ok"])
        self.assertEqual(out_st["remote"]["build_id"], 6156)
        self.assertEqual(out_st["state"]["status_label"], "UPDATE AVAILABLE")
        self.assertTrue(out_st["state"]["download_size_stale"])

        # 4. garena-action launches manage_games.py asynchronously with progress seed
        recorded.clear()
        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(nc, "run_capture", side_effect=fake_run),
        ):
            rc_act, out_act = _run_with_env(
                ["garena-action", "--action", "repair", "--subdir", "32837", "--refresh-clones"]
            )
        self.assertEqual(rc_act, 0)
        self.assertTrue(out_act["ok"])
        self.assertEqual(out_act["action"], "garena-repair")
        self.assertEqual(out_act["subdir"], "32837")
        run_cmd = next(c for c in recorded if c[0] == "systemd-run")
        self.assertIn("--garena-action", run_cmd)
        self.assertIn("repair", run_cmd)
        self.assertIn("--garena-subdir", run_cmd)
        self.assertIn("32837", run_cmd)
        self.assertIn("--refresh-clones", run_cmd)

        # 5. garena-scan mounts master RO, detects installs, and writes state file
        fake_mnt = self.tmp_path / "fake_garena_mnt"
        (fake_mnt / "32837" / ".gpipe").mkdir(parents=True)
        fake_plan = gp.DiffPlan(
            target_dir=fake_mnt / "32837",
            remote=fake_remote,
            local=gp.LocalInstallState(
                target_dir=fake_mnt / "32837",
                exists=True,
                has_gpipe_meta=True,
                local_build_id=6156,
                local_build_name="FCOVN Live",
            ),
            depot_entries=[],
            missing_files=[],
            modified_files=[],
            unchanged_files=[],
            obsolete_files=[],
        )

        class _FakeQuiesce:
            def __init__(self, *_a, **_kw):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *_a):
                return False

        class _FakeMount:
            def __init__(self, *_a, **_kw):
                pass
            def __enter__(self):
                return fake_mnt
            def __exit__(self, *_a):
                return False

        with (
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(cs, "MasterIscsiQuiesce", _FakeQuiesce),
            patch.object(api.uag, "MasterVolumeMount", _FakeMount),
            patch.object(gp.GPipeClient, "build_diff_plan", return_value=(fake_plan, {})),
            patch.object(gp.GPipeClient, "inspect_local_install", return_value=fake_plan.local),
        ):
            rc_scan, out_scan = _run_with_env(["garena-scan", "--subdir", "32837", "--save-path"])
        self.assertEqual(rc_scan, 0)
        self.assertTrue(out_scan["ok"])
        self.assertEqual(out_scan["subdir"], "32837")
        self.assertEqual(out_scan["state"]["status_label"], "UP TO DATE")
        self.assertEqual(len(out_scan["detected_installs"]), 1)
        self.assertEqual(out_scan["detected_installs"][0]["subdir"], "32837")

    def test_set_legacy_vm_update_and_force_update_fco_backend_override(self) -> None:
        env_file = self.tmp_path / "legacy_test.env"
        env_file.write_text("NAS_STORAGE_BACKEND=zfs\n", encoding="utf-8")

        def _run_with_env(argv: list[str]) -> tuple[int, dict]:
            buf = io.StringIO()
            env_patch = {
                "NAS_SCHEDULE_CONFIG": str(self.sched_cfg),
                "NAS_WATCHER_CONFIG": str(self.watch_cfg),
                "NAS_SYSTEMD_DIR": str(self.systemd_dir),
                "NAS_LOCK_FILE": str(self.lock_file),
                "NAS_LOG_DIR": str(self.log_dir),
                "NAS_MOUNT_DIR": str(self.paths.mount_dir),
                "NAS_CLONE_STATE_DIR": str(self.paths.clone_state_dir),
                "NAS_MAINTENANCE_STATE_DIR": str(self.paths.maintenance_state_dir),
                "NAS_RUN_AS_USER": "nasuser",
                "NAS_ENV_FILE": str(env_file),
                "NAS_ALLOW_NONROOT_TEST": "1",
            }
            with patch.dict(os.environ, env_patch, clear=False):
                with redirect_stdout(buf):
                    rc_val = api.main(argv)
            return rc_val, json.loads(buf.getvalue())

        rc_on, out_on = _run_with_env(["set-legacy-vm-update", "--enabled", "true"])
        self.assertEqual(rc_on, 0)
        self.assertTrue(out_on["ok"])
        self.assertTrue(out_on["allow_legacy_update"])
        self.assertIn("NAS_ALLOW_LEGACY_VM_UPDATE=true", env_file.read_text(encoding="utf-8"))

        rc_off, out_off = _run_with_env(["set-legacy-vm-update", "--enabled", "false"])
        self.assertEqual(rc_off, 0)
        self.assertTrue(out_off["ok"])
        self.assertFalse(out_off["allow_legacy_update"])
        self.assertIn("NAS_ALLOW_LEGACY_VM_UPDATE=false", env_file.read_text(encoding="utf-8"))

        captured: list[list[str]] = []

        def _fake_helper(cmd, **_kw):
            captured.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with (
            patch.object(api.shutil, "which", return_value="/usr/bin/systemd-run"),
            patch.object(api, "query_systemd_units", return_value={u: {"installed": False, "running": False, "active_state": "inactive"} for u in api.ALL_STATUS_UNITS}),
            patch.object(api, "_maintenance_guard", return_value=None),
            patch.object(api, "_run_helper_command", side_effect=_fake_helper),
            patch.object(api.nc, "run_capture", return_value=subprocess.CompletedProcess([], 0, "", "")),
        ):
            rc_u, out_u = _run_with_env(["force-update", "--only", "fco", "--fco-backend", "wine"])
        self.assertEqual(rc_u, 0)
        self.assertTrue(out_u["ok"])
        self.assertTrue(captured)
        self.assertIn("--fco-backend", captured[0])
        self.assertIn("wine", captured[0])

    def test_zfs_add_clone_replace_clones_and_remove_clone_uses_zfs_backend(self) -> None:
        env_file = self.tmp_path / "zfs_clones.env"
        env_file.write_text(
            "NAS_STORAGE_BACKEND=zfs\nNAS_ZFS_POOL=zpool_games\nNAS_MASTER_LV=lv_game_master\n",
            encoding="utf-8",
        )
        seen_backends: list[str | None] = []
        destroyed_cmds: list[list[str]] = []

        def _fake_get_lv_info(vg: str, lv: str, *, backend: str | None = None):
            seen_backends.append(backend)
            if lv == "lv_game_master":
                return nc.LvInfo(vg, lv, "Vwi-a-z---", "", vg)
            if lv == "pc_living" and len(seen_backends) >= 3:
                return nc.LvInfo(vg, lv, "Vwi-a-z---", "lv_game_master", vg)
            return None

        def _fake_run_capture(cmd: list[str], **_kw):
            destroyed_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def _run_zfs(argv: list[str]) -> tuple[int, dict]:
            buf = io.StringIO()
            env_patch = {
                "NAS_SCHEDULE_CONFIG": str(self.sched_cfg),
                "NAS_WATCHER_CONFIG": str(self.watch_cfg),
                "NAS_SYSTEMD_DIR": str(self.systemd_dir),
                "NAS_LOCK_FILE": str(self.lock_file),
                "NAS_LOG_DIR": str(self.log_dir),
                "NAS_MOUNT_DIR": str(self.paths.mount_dir),
                "NAS_CLONE_STATE_DIR": str(self.paths.clone_state_dir),
                "NAS_MAINTENANCE_STATE_DIR": str(self.paths.maintenance_state_dir),
                "NAS_RUN_AS_USER": "nasuser",
                "NAS_ENV_FILE": str(env_file),
                "NAS_ALLOW_NONROOT_TEST": "1",
            }
            with patch.dict(os.environ, env_patch, clear=False):
                with redirect_stdout(buf):
                    rc_val = api.main(argv)
            return rc_val, json.loads(buf.getvalue())

        with (
            patch.object(nc, "get_lv_info", side_effect=_fake_get_lv_info),
            patch.object(nc, "check_thinpool_headroom", return_value=None),
            patch.object(
                cs,
                "MasterIscsiQuiesce",
                return_value=unittest.mock.MagicMock(
                    __enter__=unittest.mock.MagicMock(),
                    __exit__=unittest.mock.MagicMock(return_value=False),
                ),
            ),
            patch.object(cs, "verify_master_quiescent", return_value=None),
            patch.object(cs, "get_clone_serving_statuses", return_value={}),
            patch.object(api.rc_mod, "recreate_thin_snapshot") as mock_recreate,
            patch.object(
                cs,
                "provision_lio_clone_target",
                return_value={"target_iqn": "iqn.2026-01.lan.nas:pc-living", "backend": "lio"},
            ),
            patch.object(
                cs,
                "deprovision_clone_target",
                return_value={"removed_backstores": ["block/pc_living"], "removed_targets": ["iqn.2026-01.lan.nas:pc-living"]},
            ),
            patch.object(nc, "run_capture", side_effect=_fake_run_capture),
            patch.object(nc, "udev_settle", return_value=None),
            patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
        ):
            rc_add, out_add = _run_zfs(["add-clone", "--clone", "pc_living", "--replace-clones"])
            self.assertEqual(rc_add, 0)
            self.assertTrue(out_add["ok"])
            self.assertEqual(out_add["clones"], ["pc_living"])
            self.assertIn("NAS_CLONES=pc_living", env_file.read_text(encoding="utf-8"))
            self.assertEqual(mock_recreate.call_args.kwargs.get("storage_backend"), "zfs")

            rc_rm, out_rm = _run_zfs(["remove-clone", "--clone", "pc_living"])
            self.assertEqual(rc_rm, 0)
            self.assertTrue(out_rm["ok"])
            self.assertTrue(out_rm["lv_removed"])
            self.assertIn("ZFS ZVOL deleted", out_rm["message"])
            self.assertTrue(
                any(cmd[:2] == ["zfs", "destroy"] for cmd in destroyed_cmds),
                f"Expected zfs destroy command, got {destroyed_cmds}",
            )
            self.assertTrue(all(b == "zfs" for b in seen_backends), f"Expected backend='zfs', got {seen_backends}")

    def test_remove_last_clone_writes_none_sentinel_and_clears_clones(self) -> None:
        env_file = self.tmp_path / "last_clone.env"
        env_file.write_text("NAS_CLONES=lv_game_pc1\nNAS_RUN_AS_USER=nasuser\n", encoding="utf-8")
        self.watch_cfg.write_text("WATCH_CLONES=lv_game_pc1\n", encoding="utf-8")

        fake_paths = api.ApiPaths(
            repo_dir=REPO_DIR,
            schedule_config=self.sched_cfg,
            watcher_config=self.watch_cfg,
            systemd_dir=self.systemd_dir,
            lock_file=self.lock_file,
            log_dir=self.log_dir,
            vg="vg_raid0",
            master_lv="lv_game_master",
            thinpool_lv="thinpool_game",
            vm_name="tiny10",
            mount_dir=self.paths.mount_dir,
            run_as_user="nasuser",
            python_bin=sys.executable,
            clone_state_dir=self.paths.clone_state_dir,
            maintenance_state_dir=self.paths.maintenance_state_dir,
            env_file=env_file,
        )

        helper_calls: list[list[str]] = []

        def fake_helper(cmd: list[str], env=None) -> str:
            helper_calls.append(list(cmd))
            if "--clones" in cmd:
                val = cmd[cmd.index("--clones") + 1]
                self.watch_cfg.write_text(f"WATCH_CLONES={val}\n", encoding="utf-8")
            return "Updated"

        closed_pc1 = nc.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-a-tz--", "lv_game_master", "thinpool_game")
        with (
            patch.object(api, "require_privileged", return_value=None),
            patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
            patch.object(cs, "deprovision_clone_target", return_value={"removed_backstores": [], "removed_targets": []}),
            patch.object(nc, "get_lv_info", return_value=closed_pc1),
            patch.object(nc, "run_capture", return_value=_cp(0)),
            patch.object(nc, "udev_settle", return_value=None),
            patch.object(api, "_run_helper_command", side_effect=fake_helper),
        ):
            res = api.cmd_remove_clone(
                fake_paths,
                argparse.Namespace(clone="lv_game_pc1", keep_lv=False, keep_state=False, disconnect_clients=False),
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["clones"], [])
        self.assertEqual(res["clones_csv"], "")
        self.assertIn("NAS_CLONES=none", env_file.read_text(encoding="utf-8"))
        self.assertIn("WATCH_CLONES=none", self.watch_cfg.read_text(encoding="utf-8"))
        self.assertTrue(
            any("--clones" in c and c[c.index("--clones") + 1] == "none" for c in helper_calls),
            f"Expected install_watcher.sh --clones none, got {helper_calls}",
        )
        self.assertEqual(api._configured_clones(fake_paths), ())

        # Removing watcher_config falls back to .env NAS_CLONES=none -> still ()
        self.watch_cfg.unlink()
        self.assertEqual(api._configured_clones(fake_paths), ())

    def test_ai_revert_and_redirect_sync_use_orchestrator_config_and_custom_subdirs(self) -> None:
        env_file = self.tmp_path / "ai_custom.env"
        env_file.write_text(
            "NAS_STORAGE_BACKEND=zfs\n"
            "NAS_ZFS_POOL=zpool_games\n"
            "NAS_HOYO_SUBDIR=HoYoCustom\n"
            "NAS_STEAM_SUBDIR=SteamCustom\n"
            "NAS_GARENA_SUBDIR=GarenaCustom\n",
            encoding="utf-8",
        )
        fake_paths = api.ApiPaths(
            repo_dir=REPO_DIR,
            schedule_config=self.sched_cfg,
            watcher_config=self.watch_cfg,
            systemd_dir=self.systemd_dir,
            lock_file=self.lock_file,
            log_dir=self.log_dir,
            vg="zpool_games",
            master_lv="lv_game_master",
            thinpool_lv="thinpool_game",
            vm_name="tiny10",
            mount_dir=self.tmp_path / "mnt_ai",
            run_as_user="nasuser",
            python_bin=sys.executable,
            clone_state_dir=self.paths.clone_state_dir,
            maintenance_state_dir=self.paths.maintenance_state_dir,
            env_file=env_file,
            storage_backend="zfs",
        )
        fake_paths.mount_dir.mkdir(parents=True)
        (fake_paths.mount_dir / "SteamCustom" / "steamapps").mkdir(parents=True)
        (fake_paths.mount_dir / "HoYoCustom").mkdir(parents=True)

        seen_cfgs: list[api.uag.OrchestratorConfig] = []

        class _FakeMount:
            def __init__(self, cfg, _logger, *, read_only: bool = False) -> None:
                seen_cfgs.append(cfg)

            def __enter__(self) -> Path:
                return fake_paths.mount_dir

            def __exit__(self, *_args) -> None:
                pass

        fake_quiesce = unittest.mock.MagicMock(
            __enter__=unittest.mock.MagicMock(),
            __exit__=unittest.mock.MagicMock(return_value=False),
        )

        # 1) cmd_ai_decision_action revert with has_merged_files=True
        fake_dec = {"id": "dec-1", "target_path": "SteamCustom/steamapps/common/Game/Save"}
        with (
            patch.object(api, "require_privileged", return_value=None),
            patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
            patch.object(api.aia, "get_decisions", return_value=[fake_dec]),
            patch.object(api.aia, "decision_has_merged_files", return_value=True),
            patch.object(api.aia, "revert_decision_by_id", return_value={**fake_dec, "status": "reverted", "applied_summary": "Reverted files"}) as mock_rev,
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(cs, "MasterIscsiQuiesce", return_value=fake_quiesce),
            patch.object(api.uag, "MasterVolumeMount", _FakeMount),
            patch.object(mcc, "bump_master_generation") as mock_bump,
        ):
            res_rev = api.cmd_ai_decision_action(
                fake_paths,
                argparse.Namespace(id="dec-1", action="revert", force_files=False),
            )
        self.assertTrue(res_rev["ok"])
        mock_rev.assert_called_once()
        mock_bump.assert_called_once()
        self.assertEqual(seen_cfgs[-1].storage_backend, "zfs")
        self.assertEqual(seen_cfgs[-1].hoyo_subdir, "HoYoCustom")
        self.assertEqual(seen_cfgs[-1].steam_subdir, "SteamCustom")
        self.assertEqual(seen_cfgs[-1].garena_subdir, "GarenaCustom")

        # 2) _sync_master_redirects_best_effort
        with (
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(cs, "MasterIscsiQuiesce", return_value=fake_quiesce),
            patch.object(api.uag, "MasterVolumeMount", _FakeMount),
            patch.object(api.wr, "get_redirects", return_value={"entries": []}),
            patch.object(api.wr, "sync_master_manifest") as mock_sync,
        ):
            synced = api._sync_master_redirects_best_effort(fake_paths)
        self.assertTrue(synced)
        mock_sync.assert_called_once()
        self.assertEqual(seen_cfgs[-1].storage_backend, "zfs")
        self.assertEqual(seen_cfgs[-1].steam_subdir, "SteamCustom")

        # 3) cmd_scan_games & cmd_ai_analyze_games pass custom subdirs and storage_backend
        with (
            patch.object(api, "require_privileged", return_value=None),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(api.HoyoApiClient, "fetch_catalog", return_value=[]),
            patch.object(cs, "MasterIscsiQuiesce", return_value=fake_quiesce),
            patch.object(api.uag, "MasterVolumeMount", _FakeMount),
        ):
            res_scan = api.cmd_scan_games(fake_paths, "OSREL")
        self.assertTrue(res_scan["ok"])
        self.assertEqual(seen_cfgs[-1].storage_backend, "zfs")
        self.assertEqual(seen_cfgs[-1].hoyo_subdir, "HoYoCustom")
        self.assertEqual(seen_cfgs[-1].steam_subdir, "SteamCustom")

        with (
            patch.object(api, "require_privileged", return_value=None),
            patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
            patch.object(api.aia, "get_config", return_value={"mode": "advisory"}),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(cs, "MasterIscsiQuiesce", return_value=fake_quiesce),
            patch.object(api.uag, "MasterVolumeMount", _FakeMount),
            patch.object(api.aia, "detect_new_games_on_mount", return_value={"mode": "advisory", "new_games": [], "decisions": []}) as mock_detect,
        ):
            res_an = api.cmd_ai_analyze_games(fake_paths, argparse.Namespace(force_all=False))
        self.assertTrue(res_an["ok"])
        self.assertEqual(seen_cfgs[-1].storage_backend, "zfs")
        self.assertEqual(seen_cfgs[-1].hoyo_subdir, "HoYoCustom")
        self.assertEqual(seen_cfgs[-1].steam_subdir, "SteamCustom")
        self.assertEqual(mock_detect.call_args.kwargs.get("steam_subdir"), "SteamCustom")
        self.assertEqual(mock_detect.call_args.kwargs.get("hoyo_subdir"), "HoYoCustom")

    def test_queue_add_respects_live_worker_pid_even_if_systemd_poll_stale(self) -> None:
        q_path = self.paths.resolved_queue_file()

        def _seed_running(data: dict) -> None:
            data["worker_state"] = "running"
            data["worker_active"] = True
            data["worker_pid"] = os.getpid()

        nc.update_install_queue(q_path, _seed_running)
        with (
            patch.object(api, "require_privileged", return_value=None),
            patch.object(api, "_query_active_job", return_value={"running": False, "unit": None, "kind": None, "active_state": "inactive", "sub_state": "dead"}),
            patch.object(api, "_launch_queue_worker_unit") as mock_launch,
        ):
            out = api.cmd_queue_add(
                self.paths,
                argparse.Namespace(
                    kind="install-steam",
                    appid="570",
                    branch="public",
                    language="",
                    validate=False,
                    beta_password_stdin=False,
                    name="Dota 2",
                    refresh_clones=False,
                ),
            )
        self.assertTrue(out["ok"])
        self.assertTrue(out["queued"])
        self.assertFalse(out["started"])
        self.assertIsNone(out["waiting_for_unit"])
        mock_launch.assert_not_called()

    def test_steam_branch_and_beta_password_validation_l12(self) -> None:
        with self.assertRaises(api.ApiError) as ctx_b:
            api.validate_steam_branch("foo+bar")
        self.assertEqual(ctx_b.exception.code, "VALIDATION_ERROR")

        for bad_pw in ("pass\\word", "pass\tword"):
            with self.assertRaises(api.ApiError) as ctx_p:
                api.validate_steam_beta_password(bad_pw)
            self.assertEqual(ctx_p.exception.code, "VALIDATION_ERROR")

    def test_scan_hoyo_games_mounted_tolerates_unreadable_config_ini_m26(self) -> None:
        mnt = self.tmp_path / "mnt_m26"
        g1 = mnt / "hoyo" / "Genshin Impact game"
        g2 = mnt / "hoyo" / "ZenlessZoneZero Game"
        g1.mkdir(parents=True)
        g2.mkdir(parents=True)
        (g1 / "config.ini").write_text("[General]\ngame_version=5.0.0\n", encoding="utf-8")
        (g2 / "config.ini").write_text("[General]\ngame_version=1.5.0\n", encoding="utf-8")

        orig_parse = api.hoyo_scanner.parse_ini_simple

        def _flaky_parse(path: Path) -> dict:
            if path.parent.name == "Genshin Impact game":
                raise PermissionError("unreadable config.ini")
            return orig_parse(path)

        with patch.object(api.hoyo_scanner, "parse_ini_simple", side_effect=_flaky_parse):
            rows = api._scan_hoyo_games_mounted(mnt, "hoyo", ("OSREL",), None)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["install_folder"], "ZenlessZoneZero Game")

    def test_clone_boot_autostart_api_status_and_install_sh_dry_run(self) -> None:
        # 1. set-clone-boot-autostart --enabled true|false and cmd_status payload
        (self.systemd_dir / "rtslib-fb-targetctl.service").write_text("[Unit]\n", encoding="utf-8")
        savecfg = self.tmp_path / "saveconfig.json"
        cfgfs = self.tmp_path / "configfs"
        (cfgfs / "iscsi" / "iqn.2026-01.lan.nas:game-pc1" / "tpgt_1").mkdir(parents=True)

        class FakeRoot:
            def save_to_file(self) -> None:
                savecfg.write_text(
                    json.dumps(
                        {
                            "storage_objects": [{"name": "game_pc1"}],
                            "targets": [{"wwn": "iqn.2026-01.lan.nas:game-pc1"}],
                        }
                    ),
                    encoding="utf-8",
                )

        fake_rtslib = type("FakeRTS", (), {"root": type("R", (), {"default_save_file": str(savecfg)})(), "RTSRoot": FakeRoot})()
        self.watch_cfg.write_text("WATCH_CLONES=lv_game_pc1\n", encoding="utf-8")
        pc1_lv = nc.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-a-tz--", "lv_game_master", "thinpool_game")
        pc1_st = cs.CloneServingStatus(
            clone_lv="lv_game_pc1",
            vg="vg_raid0",
            backend="lio",
            state="IDLE",
            targets=("iqn.2026-01.lan.nas:game-pc1/tpg1",),
            served=True,
            lv_exists=True,
            lv_active=True,
            serving_known=True,
        )

        orig_get_status = cs.get_iscsi_boot_persistence_status
        orig_ensure = cs.ensure_iscsi_boot_persistence
        orig_disable = cs.disable_iscsi_boot_persistence

        with (
            patch.object(cs, "_import_rtslib", return_value=fake_rtslib),
            patch.object(cs, "DEFAULT_CONFIGFS_ROOT", cfgfs),
            patch.object(nc, "get_lvs_info", return_value={"lv_game_pc1": pc1_lv}),
            patch.object(cs, "get_clone_serving_statuses", return_value={"lv_game_pc1": pc1_st}),
            patch.object(
                cs,
                "ensure_iscsi_boot_persistence",
                side_effect=lambda *a, **kw: orig_ensure(
                    *a, **{**kw, "saveconfig_path": savecfg, "configfs_root": cfgfs, "rtslib_mod": fake_rtslib, "use_systemctl": False}
                ),
            ),
            patch.object(
                cs,
                "disable_iscsi_boot_persistence",
                side_effect=lambda *a, **kw: orig_disable(
                    *a, **{**kw, "saveconfig_path": savecfg, "configfs_root": cfgfs, "rtslib_mod": fake_rtslib, "use_systemctl": False}
                ),
            ),
        ):
            rc_on, p_on = self._run_cli(["set-clone-boot-autostart", "--enabled", "true"])
            self.assertEqual(rc_on, 0)
            self.assertTrue(p_on["ok"])
            self.assertTrue(p_on["enabled"])
            self.assertTrue(p_on["boot_autostart"]["ready"])

            rc_off, p_off = self._run_cli(["set-clone-boot-autostart", "--enabled", "false"])
            self.assertEqual(rc_off, 0)
            self.assertTrue(p_off["ok"])
            self.assertFalse(p_off["enabled"])
            self.assertFalse(p_off["boot_autostart"]["ready"])
            self.assertTrue(p_off["boot_autostart"]["user_disabled"])

            rc_dry, p_dry = self._run_cli(["set-clone-boot-autostart", "--enabled", "true", "--dry-run"])
            self.assertEqual(rc_dry, 0)
            self.assertTrue(p_dry["boot_autostart"]["dry_run"])

        # 1b. cmd_add_clone auto-enables boot persistence when user has not disabled it, and respects user_disabled=True
        pool_lv = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 20.0, 10.0)
        master_lv = nc.LvInfo("vg_raid0", "lv_game_master", "Vwi-a-tz--", "", "thinpool_game")

        def _fake_lv(vg: str, lv: str):
            if lv == "thinpool_game":
                return pool_lv
            if lv == "lv_game_master":
                return master_lv
            return None

        with (
            patch.object(nc, "get_lv_info", side_effect=_fake_lv),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(nc, "is_mountpoint", return_value=False),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(api.rc_mod, "recreate_thin_snapshot"),
            patch.object(
                cs,
                "provision_lio_clone_target",
                return_value={"backend": "lio", "backstore": "block/game_pc2", "target_iqn": "iqn.2026-01.lan.nas:game-pc2", "target": "iqn.2026-01.lan.nas:game-pc2/tpg1"},
            ),
            patch.object(api, "query_systemd_units", return_value={u: api._default_unit_dict(u) for u in api.ALL_STATUS_UNITS}),
            patch.object(cs, "ensure_iscsi_boot_persistence", return_value={"ok": True, "ready": True}) as mock_auto_boot,
        ):
            # Currently user_disabled=True from p_off above -> add-clone must respect opt-out
            rc_optout, p_optout = self._run_cli(["add-clone", "--clone", "lv_game_pc2", "--iqn", "iqn.2026-01.lan.nas:game-pc2"])
            self.assertEqual(rc_optout, 0)
            self.assertIsNone(p_optout["boot_autostart"])
            mock_auto_boot.assert_not_called()

            # Clear user_disabled -> add-clone auto-configures reboot persistence
            cs._write_boot_autostart_state(self.paths.clone_state_dir, user_disabled=False)
            rc_autoon, p_autoon = self._run_cli(["add-clone", "--clone", "lv_game_pc3", "--iqn", "iqn.2026-01.lan.nas:game-pc3"])
            self.assertEqual(rc_autoon, 0)
            self.assertTrue(p_autoon["boot_autostart"]["ready"])
            mock_auto_boot.assert_called_once()

        # 2. Strict CSP HTML check still passes on updated cockpit/index.html
        checker = _StrictCspHtmlChecker()
        checker.feed((COCKPIT_DIR / "index.html").read_text(encoding="utf-8"))
        self.assertEqual(checker.violations, [])

        # 3. install.sh syntax, default no-arg WebUI+tools dry-run (ZFS+LVM), and parameter-bound dispatch
        install_sh = REPO_DIR / "install.sh"
        self.assertTrue(install_sh.is_file())
        syn = subprocess.run(["bash", "-n", str(install_sh)], capture_output=True, text=True, check=False)
        self.assertEqual(syn.returncode, 0, syn.stderr)

        # Default (no action parameter): installs WebUI + both LVM & ZFS tools + boot persistence; skips timers/watcher
        res_default = subprocess.run(
            ["bash", str(install_sh), "--dry-run"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_default.returncode, 0, res_default.stderr)
        self.assertIn("Installing & Enabling Cockpit WebUI", res_default.stdout)
        self.assertIn("lvm=true, zfs=true", res_default.stdout)
        self.assertIn("backend=lvm", res_default.stdout)
        self.assertIn("backend=zfs", res_default.stdout)
        self.assertNotIn("Installing & Enabling Split Update Timers", res_default.stdout)
        self.assertNotIn("Installing & Enabling iSCSI Clone Disconnect Watcher", res_default.stdout)
        self.assertIn("Dry-Run Complete", res_default.stdout)

        # Single-parameter dispatch: only runs the command bound to that parameter
        res_cockpit = subprocess.run(
            ["bash", str(install_sh), "--cockpit", "--dry-run"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_cockpit.returncode, 0, res_cockpit.stderr)
        self.assertIn("cockpit/install_cockpit.sh", res_cockpit.stdout)
        self.assertNotIn("Installing OS Packages", res_cockpit.stdout)
        self.assertNotIn("Installing & Enabling Split Update Timers", res_cockpit.stdout)

        res_timers = subprocess.run(
            ["bash", str(install_sh), "--timers", "--dry-run"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_timers.returncode, 0, res_timers.stderr)
        self.assertIn("Installing & Enabling Split Update Timers", res_timers.stdout)
        self.assertIn("install_schedule.sh", res_timers.stdout)
        self.assertNotIn("cockpit/install_cockpit.sh", res_timers.stdout)

        res_boot_zfs = subprocess.run(
            ["bash", str(install_sh), "--boot-persistence", "--backend", "zfs", "--dry-run"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_boot_zfs.returncode, 0, res_boot_zfs.stderr)
        self.assertIn("ensure-boot-persistence --storage-backend zfs", res_boot_zfs.stdout)
        self.assertNotIn("cockpit/install_cockpit.sh", res_boot_zfs.stdout)

        res_all = subprocess.run(
            ["bash", str(install_sh), "--all", "--backend", "both", "--dry-run"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_all.returncode, 0, res_all.stderr)
        self.assertIn("cockpit/install_cockpit.sh", res_all.stdout)
        self.assertIn("install_schedule.sh", res_all.stdout)
        self.assertIn("install_watcher.sh", res_all.stdout)


if __name__ == "__main__":
    unittest.main()
