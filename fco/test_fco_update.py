#!/usr/bin/env python3
"""Unit and shell integration tests for fco_update.py and update-fco.sh."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch


def _load_fco_module():
    """Import fco_update.py with a stubbed pyautogui module (runs cleanly headless on Linux)."""
    fake_pyautogui = types.ModuleType("pyautogui")

    class ImageNotFoundException(Exception):
        pass

    fake_pyautogui.ImageNotFoundException = ImageNotFoundException  # type: ignore[attr-defined]
    fake_pyautogui.FAILSAFE = True  # type: ignore[attr-defined]
    fake_pyautogui.locateCenterOnScreen = MagicMock(return_value=None)  # type: ignore[attr-defined]
    fake_pyautogui.moveTo = MagicMock()  # type: ignore[attr-defined]
    fake_pyautogui.mouseDown = MagicMock()  # type: ignore[attr-defined]
    fake_pyautogui.mouseUp = MagicMock()  # type: ignore[attr-defined]
    fake_pyautogui.click = MagicMock()  # type: ignore[attr-defined]
    fake_pyautogui.screenshot = MagicMock()  # type: ignore[attr-defined]

    script_path = Path(__file__).resolve().parent / "fco_update.py"
    spec = importlib.util.spec_from_file_location("fco_update", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"pyautogui": fake_pyautogui}):
        spec.loader.exec_module(mod)
    return mod, fake_pyautogui


class TestFcoUpdater(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.fco, self.pyautogui = _load_fco_module()
        self.fco.BASE_DIR = str(self.tmp_path)
        self.fco.AUTO_SHUTDOWN = False
        self.status_file = self.tmp_path / "com1.log"
        self.fco.COM_PORT = str(self.status_file)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _seed_templates(self) -> None:
        for tpl in self.fco.REQUIRED_TEMPLATES:
            (self.tmp_path / tpl).write_bytes(b"PNG")

    def test_missing_templates_fail_fast(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            self.fco.main()
        self.assertEqual(ctx.exception.code, 1)
        com_lines = self.status_file.read_text(encoding="utf-8").splitlines()
        self.assertIn("[*] Template 'no_update.png': MISSING", com_lines)
        self.assertIn("STATUS=ERROR_MISSING_TEMPLATES", com_lines)
        self.assertEqual(com_lines[-1], "STATUS=ERROR_MISSING_TEMPLATES")

    def test_timeout_takes_screenshot_before_terminating_updater(self) -> None:
        self._seed_templates()
        events: list[str] = []

        def fake_find_center(name: str, confidence: float = 0.8):
            if name == "btn_update.png":
                return (100, 200)
            return None

        def fake_screenshot(filename: str) -> None:
            events.append(f"screenshot:{filename}")

        def fake_terminate(proc) -> None:
            events.append("terminate")

        with (
            patch.object(self.fco, "wait_for_internet", return_value=True),
            patch.object(self.fco, "launch_gxxupdate", return_value=MagicMock()),
            patch.object(self.fco, "find_center", side_effect=fake_find_center),
            patch.object(self.fco, "_snapshot", side_effect=[b"before", b"after"]),
            patch.object(self.fco, "save_debug_screenshot", side_effect=fake_screenshot),
            patch.object(self.fco, "terminate_updater", side_effect=fake_terminate),
            patch.object(self.fco, "UPDATE_TIMEOUT", 0),
            patch.object(self.fco.time, "sleep", return_value=None),
        ):
            self.fco.main()

        self.assertIn("screenshot:last_error.png", events)
        self.assertIn("terminate", events)
        self.assertLess(events.index("screenshot:last_error.png"), events.index("terminate"))
        com_lines = self.status_file.read_text(encoding="utf-8").splitlines()
        self.assertTrue(any("Clicked 'Update app selected'" in line for line in com_lines))
        self.assertEqual(com_lines[-1], "STATUS=ERROR_TIMEOUT")

    def test_update_click_is_verified_before_reporting_success(self) -> None:
        self._seed_templates()
        signatures = iter([b"before", b"after"])

        with (
            patch.object(self.fco, "wait_for_internet", return_value=True),
            patch.object(self.fco, "launch_gxxupdate", return_value=MagicMock()),
            patch.object(
                self.fco,
                "find_center",
                side_effect=lambda name, confidence=0.8, region=None: (100, 200) if name == "btn_update.png" else None,
            ),
            patch.object(self.fco, "_snapshot", side_effect=lambda center: next(signatures)),
            patch.object(self.fco, "focus_updater_window", return_value=True),
            patch.object(self.fco, "terminate_updater"),
            patch.object(self.fco, "sync_garena_metadata"),
            patch.object(self.fco, "UPDATE_TIMEOUT", 0),
            patch.object(self.fco.time, "sleep", return_value=None),
        ):
            self.fco.main()

        self.assertEqual(self.pyautogui.mouseDown.call_count, 1)
        self.assertEqual(self.pyautogui.mouseUp.call_count, 1)
        com_lines = self.status_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            sum("Clicked 'Update app selected'" in line for line in com_lines),
            1,
            msg=f"A verified click must be logged exactly once: {com_lines}",
        )

    def test_click_retries_and_warns_when_button_never_reacts(self) -> None:
        self._seed_templates()

        with (
            patch.object(self.fco, "wait_for_internet", return_value=True),
            patch.object(self.fco, "launch_gxxupdate", return_value=MagicMock()),
            patch.object(
                self.fco,
                "find_center",
                side_effect=lambda name, confidence=0.8, region=None: (100, 200) if name == "btn_update.png" else None,
            ),
            # Static button pixels: the click never registered
            patch.object(self.fco, "_snapshot", return_value=b"unchanged"),
            patch.object(self.fco, "focus_updater_window", return_value=True),
            patch.object(self.fco, "terminate_updater"),
            patch.object(self.fco, "UPDATE_TIMEOUT", 0),
            patch.object(self.fco.time, "sleep", return_value=None),
        ):
            self.fco.main()

        self.assertEqual(self.pyautogui.mouseDown.call_count, self.fco.CLICK_ATTEMPTS)
        self.assertEqual(self.pyautogui.mouseUp.call_count, self.fco.CLICK_ATTEMPTS)
        com_lines = self.status_file.read_text(encoding="utf-8").splitlines()
        self.assertFalse(
            any("Clicked 'Update app selected'" in line for line in com_lines),
            msg="An unverified click must NOT be reported as a successful click",
        )
        self.assertTrue(any("did not react to click" in line for line in com_lines))
        self.assertEqual(com_lines[-1], "STATUS=ERROR_CLICK_FAILED")

    def test_click_is_retried_while_waiting_for_the_patch(self) -> None:
        self._seed_templates()
        click_results = iter([False, True])

        with (
            patch.object(self.fco, "wait_for_internet", return_value=True),
            patch.object(self.fco, "launch_gxxupdate", return_value=MagicMock()),
            patch.object(
                self.fco,
                "find_center",
                side_effect=lambda name, confidence=0.8, region=None: (100, 200) if name == "btn_update.png" else None,
            ),
            patch.object(self.fco, "click_update_button", side_effect=lambda *a, **k: next(click_results)),
            patch.object(self.fco, "focus_updater_window", return_value=True),
            patch.object(self.fco, "terminate_updater"),
            patch.object(self.fco, "CLICK_RETRY_INTERVAL", 0),
            patch.object(self.fco, "UPDATE_TIMEOUT", 0.5),
            patch.object(self.fco.time, "sleep", return_value=None),
        ):
            self.fco.main()

        com_lines = self.status_file.read_text(encoding="utf-8").splitlines()
        self.assertTrue(
            any("Clicked 'Update app selected' on retry" in line for line in com_lines),
            msg=f"Expected a re-click recovery line: {com_lines}",
        )

    def test_click_converts_template_point_to_pointer_space(self) -> None:
        Point = __import__("collections").namedtuple("Point", "x y")
        self.assertEqual(self.fco._to_click_point((100, 200), (1.0, 1.0)), (100, 200))
        self.assertEqual(self.fco._to_click_point(Point(100, 200), (1.5, 2.0)), (150, 400))

    def test_window_message_click_is_used_as_fallback(self) -> None:
        self._seed_templates()

        with (
            patch.object(self.fco, "wait_for_internet", return_value=True),
            patch.object(self.fco, "launch_gxxupdate", return_value=MagicMock()),
            patch.object(
                self.fco,
                "find_center",
                side_effect=lambda name, confidence=0.8, region=None: (100, 200) if name == "btn_update.png" else None,
            ),
            # Normal click does nothing, posted click does: the first reaction is the fallback
            patch.object(self.fco, "_button_reacted", side_effect=[False, True]),
            patch.object(self.fco, "_snapshot", return_value=b"pixels"),
            patch.object(self.fco, "_post_button_click", return_value=True),
            patch.object(self.fco, "_activate_updater", return_value=True),
            patch.object(self.fco, "focus_updater_window", return_value=True),
            patch.object(self.fco, "terminate_updater"),
            patch.object(self.fco, "UPDATE_TIMEOUT", 0),
            patch.object(self.fco.time, "sleep", return_value=None),
        ):
            self.fco.main()

        com_lines = self.status_file.read_text(encoding="utf-8").splitlines()
        self.assertTrue(any("window-message click" in line for line in com_lines), msg=str(com_lines))

    def test_button_click_is_preceded_by_window_activation(self) -> None:
        events: list[str] = []

        with (
            patch.object(self.fco, "_find_updater_hwnd", return_value=1234),
            patch.object(self.fco, "_activate_updater", side_effect=lambda *a: events.append("activate") or True),
            patch.object(
                self.fco,
                "find_center",
                side_effect=lambda name, confidence=0.8, region=None: (100, 200) if name == "btn_update.png" else None,
            ),
            patch.object(self.fco, "_snapshot", side_effect=[b"before", b"after"]),
            patch.object(self.fco, "_post_button_click", return_value=False),
            patch.object(self.fco.time, "sleep", return_value=None),
        ):
            self.pyautogui.mouseDown.side_effect = lambda *a, **k: events.append("mouse-down")
            self.pyautogui.moveTo.side_effect = lambda *a, **k: events.append("move")
            self.pyautogui.mouseUp.side_effect = lambda *a, **k: events.append("mouse-up")
            result = self.fco.click_update_button()

        self.assertTrue(result)
        self.assertIn("activate", events)
        self.assertLess(events.index("activate"), events.index("mouse-down"))
        self.assertLess(events.index("mouse-down"), events.index("mouse-up"))

    def test_post_button_click_is_noop_off_windows(self) -> None:
        if sys.platform == "win32":
            self.skipTest("Windows host cannot exercise the non-Win32 guard")
        self.assertFalse(self.fco._post_button_click(1234, (10, 20)))

    def test_button_resolution_stays_inside_bottom_action_bar(self) -> None:
        # Window rect (100,200)-(700,600): 600x400 => 54 px action bar at the bottom
        with (
            patch.object(self.fco, "_window_rect", return_value=(100, 200, 700, 600)),
            patch.object(
                self.fco,
                "find_center",
                side_effect=lambda name, confidence=0.8, region=None: (400, 518),
            ),
        ):
            point = self.fco.resolve_update_button(1234, (1.0, 1.0))

        # A match above the bar is a false positive: use the bar centre instead
        self.assertEqual(point, (400, 572))

    def test_button_resolution_uses_match_inside_action_bar(self) -> None:
        with (
            patch.object(self.fco, "_window_rect", return_value=(100, 200, 700, 600)),
            patch.object(
                self.fco,
                "find_center",
                side_effect=lambda name, confidence=0.8, region=None: (420, 570),
            ),
        ):
            point = self.fco.resolve_update_button(1234, (1.0, 1.0))

        self.assertEqual(point, (420, 570))

    def test_oversized_template_does_not_move_the_click_target(self) -> None:
        # Regression: btn_update.png was a full-window crop (602x302), which previously grew
        # the "action bar" to the whole window and made the click land at its centre.
        with (
            patch.object(self.fco, "_window_rect", return_value=(650, 370, 1252, 670)),
            patch.object(self.fco, "_template_size", return_value=(602, 302)),
            patch.object(
                self.fco,
                "find_center",
                side_effect=lambda name, confidence=0.8, region=None: (960, 518),
            ),
        ):
            point = self.fco.resolve_update_button(1234, (1.0, 1.0))

        # 42 px action bar at the bottom of the 300 px tall window: centre is (951, 649)
        self.assertEqual(point, (951, 649))

    def test_no_update_does_not_click_the_button(self) -> None:
        self._seed_templates()

        with (
            patch.object(self.fco, "wait_for_internet", return_value=True),
            patch.object(self.fco, "launch_gxxupdate", return_value=MagicMock()),
            patch.object(
                self.fco,
                "find_center",
                side_effect=lambda name, confidence=0.8, region=None: (10, 10) if name == "no_update.png" else None,
            ),
            patch.object(self.fco, "focus_updater_window", return_value=True),
            patch.object(self.fco, "terminate_updater"),
            patch.object(self.fco.time, "sleep", return_value=None),
        ):
            self.fco.main()

        self.pyautogui.mouseDown.assert_not_called()
        self.pyautogui.mouseUp.assert_not_called()
        self.pyautogui.click.assert_not_called()
        com_lines = self.status_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(com_lines[-1], "STATUS=NO_UPDATE")

    def test_serial_tee_streams_logs_and_skips_cr_countdown(self) -> None:
        self._seed_templates()
        self.fco.AUTO_SHUTDOWN = True
        self.fco.SHUTDOWN_COUNTDOWN = 2

        with (
            patch.object(self.fco, "wait_for_internet", return_value=True),
            patch.object(self.fco, "launch_gxxupdate", return_value=MagicMock()),
            patch.object(
                self.fco,
                "find_center",
                side_effect=lambda name, confidence=0.8, region=None: (10, 10) if name == "no_update.png" else None,
            ),
            patch.object(self.fco, "terminate_updater"),
            patch.object(self.fco.subprocess, "run"),
            patch.object(self.fco.time, "sleep", return_value=None),
        ):
            self.fco.main()

        com_text = self.status_file.read_text(encoding="utf-8")
        self.assertIn("[+] FC Online is already up to date.", com_text)
        self.assertIn("\nSTATUS=NO_UPDATE\n", com_text)
        self.assertNotIn("Shutting down in", com_text)
        self.assertIn("Initiating clean Windows shutdown", com_text)

    def test_version_sort_key_orders_numeric_builds(self) -> None:
        paths = [
            r"C:\Garena\2.0.1909.900\gxxupdate.exe",
            r"C:\Garena\2.0.1909.2618\gxxupdate.exe",
            r"C:\Garena\backup\gxxupdate.exe",
        ]
        # Test with POSIX-like dirs on Linux
        unix_paths = [p.replace("\\", "/") for p in paths]
        ordered = sorted(unix_paths, key=self.fco._version_sort_key)
        self.assertTrue(ordered[-1].endswith("/2.0.1909.2618/gxxupdate.exe"))

    def test_update_fco_shell_com_logging_timestamped_file_and_mount_guard(self) -> None:
        script_src = Path(__file__).resolve().parent / "update-fco.sh"
        run_dir = self.tmp_path / "run_updated"
        run_dir.mkdir()
        patched_script = run_dir / "update-fco.sh"
        status_log = self.tmp_path / "fco_status.log"
        lock_file = self.tmp_path / "fco.lock"
        fake_bin = self.tmp_path / "bin"
        fake_bin.mkdir()
        state_counter = self.tmp_path / "domstate_count"
        vm_started_flag = self.tmp_path / "vm_started"
        unused_mount_dir = self.tmp_path / "mnt_game_master"
        unused_mount_dir.mkdir()

        # Patch paths & MAX_WAIT_ITERATIONS for isolated test run
        body = script_src.read_text(encoding="utf-8")
        body = body.replace('STATUS_FILE="/tmp/fco_vm_status.log"', f'STATUS_FILE="{status_log}"')
        body = body.replace('LOCK_FILE="/tmp/update-fco.lock"', f'LOCK_FILE="{lock_file}"')
        body = body.replace("MAX_WAIT_ITERATIONS=600", "MAX_WAIT_ITERATIONS=5")
        body = body.replace("sleep 10", "sleep 0")
        patched_script.write_text(body, encoding="utf-8")
        patched_script.chmod(patched_script.stat().st_mode | stat.S_IXUSR)

        def write_tool(name: str, code: str) -> None:
            p = fake_bin / name
            p.write_text(f"#!/usr/bin/env bash\n{code}\n", encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IXUSR)

        # Fake host tools: neither mountpoint nor block partitions are mounted initially
        write_tool("mountpoint", "exit 1")
        write_tool("lsblk", 'echo "/dev/vg_nas/lv-game-master"')
        write_tool("findmnt", "exit 1")

        # Fake incus:
        #   config show tiny10 --expanded: reports /dev/vg_nas/lv-game-master attached
        #   call 1 (initial check): STOPPED
        #   start: writes initial NUL-prefixed Python log + partial line
        #   call 2 (poll 1): RUNNING, appends rest of line + final STATUS=UPDATED
        #   call 3 (poll 2): STOPPED
        write_tool(
            "incus",
            f"""
if [[ "$1" == "list" ]]; then
  c=0
  [[ -f "{state_counter}" ]] && c=$(cat "{state_counter}")
  c=$((c + 1))
  echo "$c" > "{state_counter}"
  if (( c == 1 )); then
    echo "STOPPED"
  elif (( c == 2 )); then
    printf 'ing patch...\\r\\n[+] FC Online update completed successfully!\\r\\nSTATUS=UPDATED\\r\\n' >> "{status_log}"
    echo "RUNNING"
  else
    echo "STOPPED"
  fi
elif [[ "$1" == "config" && "$2" == "show" ]]; then
  cat <<'YAML'
name: tiny10
devices:
  root:
    path: /
    pool: default
    type: disk
  gamemaster:
    source: /dev/vg_nas/lv-game-master
    type: disk
YAML
elif [[ "$1" == "start" ]]; then
  touch "{vm_started_flag}"
  printf '\\000\\000[*] Template ok\\r\\n[*] Download' > "{status_log}"
fi
""",
        )

        env = os.environ.copy()
        env["PATH"] = f"{fake_bin}:{env['PATH']}"
        env["MOUNT_DIR"] = str(unused_mount_dir)

        res = subprocess.run(["bash", str(patched_script)], env=env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

        # Verify dd-mm-yy-hhmmss.log created in the same folder as update-fco.sh
        logs = [p for p in run_dir.iterdir() if p.suffix == ".log"]
        self.assertEqual(len(logs), 1, msg=f"Expected 1 timestamped log file, found {logs}")
        self.assertRegex(logs[0].name, r"^\d{2}-\d{2}-\d{2}-\d{6}\.log$")
        saved_log = logs[0].read_text(encoding="utf-8")

        # Verify VM COM1 logs (including joined partial line!) and host logs were saved & printed
        self.assertIn("Starting Windows Updater VM 'tiny10'...", saved_log)
        self.assertIn("[VM] [*] Template ok", saved_log)
        self.assertIn("[VM] [*] Downloading patch...", saved_log)
        self.assertIn("[VM] [+] FC Online update completed successfully!", saved_log)
        self.assertIn("[VM] STATUS=UPDATED", saved_log)
        self.assertEqual(saved_log.count("[VM] [*] Template ok"), 1)
        self.assertIn("New FC Online update applied successfully!", saved_log)
        self.assertIn("[VM] [*] Downloading patch...", res.stdout)

        # Test Guard A: Abort BEFORE incus start when MOUNT_DIR is mounted
        vm_started_flag.unlink(missing_ok=True)
        write_tool("mountpoint", "exit 0")
        res_mnt = subprocess.run(["bash", str(patched_script)], env=env, capture_output=True, text=True)
        self.assertEqual(res_mnt.returncode, 1)
        self.assertFalse(vm_started_flag.exists(), "incus start must NOT run when MOUNT_DIR is mounted")
        self.assertIn("currently mounted on Linux host", res_mnt.stdout)

        # Test Guard B: Abort BEFORE incus start when an attached partition (via incus config show -> lsblk) is mounted
        write_tool("mountpoint", "exit 1")
        write_tool(
            "lsblk",
            'echo "/dev/mapper/vg_nas-lv--game--master"\n'
            'echo "/dev/mapper/vg_nas-lv--game--masterp1 /mnt/other_mount"',
        )
        res_part = subprocess.run(["bash", str(patched_script)], env=env, capture_output=True, text=True)
        self.assertEqual(res_part.returncode, 1)
        self.assertFalse(vm_started_flag.exists(), "incus start must NOT run when attached LV partition is mounted")
        self.assertIn("is mounted on Linux host at '/mnt/other_mount'", res_part.stdout)

        # Restore unmounted mocks and test Guard C (already RUNNING) + STATUS=ERROR_TIMEOUT
        write_tool("lsblk", 'echo "/dev/vg_nas/lv-game-master"')
        write_tool("incus", '[[ "$1" == "list" ]] && echo "RUNNING"')
        res_running = subprocess.run(["bash", str(patched_script)], env=env, capture_output=True, text=True)
        self.assertEqual(res_running.returncode, 1)
        self.assertFalse(vm_started_flag.exists())
        self.assertIn("currently in state 'RUNNING'", res_running.stdout)

        err_dir = self.tmp_path / "run_error"
        err_dir.mkdir()
        err_script = err_dir / "update-fco.sh"
        err_script.write_text(body, encoding="utf-8")
        err_script.chmod(err_script.stat().st_mode | stat.S_IXUSR)
        write_tool(
            "incus",
            f"""
if [[ "$1" == "list" ]]; then
  echo "STOPPED"
elif [[ "$1" == "config" && "$2" == "show" ]]; then
  echo "name: tiny10"
elif [[ "$1" == "start" ]]; then
  printf '[*] Checking...\\n[-] Error: Update timed out\\nSTATUS=ERROR_TIMEOUT\\n' > "{status_log}"
fi
""",
        )
        res_err = subprocess.run(["bash", str(err_script)], env=env, capture_output=True, text=True)
        self.assertEqual(res_err.returncode, 1)
        err_logs = [p for p in err_dir.iterdir() if p.suffix == ".log"]
        self.assertEqual(len(err_logs), 1)
        self.assertRegex(err_logs[0].name, r"^\d{2}-\d{2}-\d{2}-\d{6}\.log$")
        err_saved = err_logs[0].read_text(encoding="utf-8")
        self.assertIn("[VM] [-] Error: Update timed out", err_saved)
        self.assertIn("VM reported: 'STATUS=ERROR_TIMEOUT'", err_saved)

    def test_update_fco_handles_unwritable_sticky_status_and_lock_files(self) -> None:
        script_src = Path(__file__).resolve().parent / "update-fco.sh"
        run_dir = self.tmp_path / "run_sticky"
        run_dir.mkdir()
        sticky_dir = self.tmp_path / "sticky_tmp"
        sticky_dir.mkdir()
        status_log = sticky_dir / "fco_vm_status.log"
        lock_file = sticky_dir / "update-fco.lock"

        # Seed existing files and make both the files (0444) and parent dir (0555) non-writable
        # to simulate root-owned files in sticky /tmp when update-fco.sh runs as non-root.
        status_log.write_text("STALE_BOOT\nSTATUS=UPDATED\n", encoding="utf-8")
        lock_file.write_text("99999\n", encoding="utf-8")
        status_log.chmod(0o444)
        lock_file.chmod(0o444)
        sticky_dir.chmod(0o555)

        patched_script = run_dir / "update-fco.sh"
        body = script_src.read_text(encoding="utf-8")
        body = body.replace('STATUS_FILE="/tmp/fco_vm_status.log"', f'STATUS_FILE="{status_log}"')
        body = body.replace('LOCK_FILE="/tmp/update-fco.lock"', f'LOCK_FILE="{lock_file}"')
        body = body.replace("MAX_WAIT_ITERATIONS=600", "MAX_WAIT_ITERATIONS=3")
        body = body.replace("sleep 10", "sleep 0")
        patched_script.write_text(body, encoding="utf-8")
        patched_script.chmod(patched_script.stat().st_mode | stat.S_IXUSR)

        fake_bin = self.tmp_path / "bin_sticky"
        fake_bin.mkdir()
        for name, code in (
            ("mountpoint", "exit 1"),
            ("lsblk", "exit 0"),
            ("findmnt", "exit 1"),
        ):
            p = fake_bin / name
            p.write_text(f"#!/usr/bin/env bash\n{code}\n", encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IXUSR)

        env = os.environ.copy()
        env["PATH"] = f"{fake_bin}:{env['PATH']}"
        env["MOUNT_DIR"] = str(self.tmp_path / "unused_mnt")

        try:
            # 1) If QEMU never overwrites the stale file, stale STATUS=UPDATED must NOT be trusted
            incus_stale = fake_bin / "incus"
            incus_stale.write_text(
                '#!/usr/bin/env bash\n'
                '[[ "$1" == "list" ]] && echo "STOPPED"\n'
                'exit 0\n',
                encoding="utf-8",
            )
            incus_stale.chmod(0o755)
            res_stale = subprocess.run(
                ["bash", str(patched_script)], env=env, capture_output=True, text=True
            )
            self.assertEqual(res_stale.returncode, 1)
            self.assertIn("VM reported: 'NONE'", res_stale.stdout)

            # 2) When root QEMU overwrites its own file on VM start, new STATUS=NO_UPDATE succeeds
            incus_ok = fake_bin / "incus"
            incus_ok.write_text(
                f'#!/usr/bin/env bash\n'
                f'if [[ "$1" == "list" ]]; then\n'
                f'  echo "STOPPED"\n'
                f'elif [[ "$1" == "start" ]]; then\n'
                f'  chmod 0644 "{status_log}"\n'
                f'  printf "[+] Up to date\\nSTATUS=NO_UPDATE\\n" > "{status_log}"\n'
                f'  chmod 0444 "{status_log}"\n'
                f'fi\n',
                encoding="utf-8",
            )
            incus_ok.chmod(0o755)
            res_ok = subprocess.run(
                ["bash", str(patched_script)], env=env, capture_output=True, text=True
            )
            self.assertEqual(res_ok.returncode, 0, msg=res_ok.stdout + res_ok.stderr)
            self.assertIn("No new FC Online patch available", res_ok.stdout)

            # 3) If QEMU creates an unreadable file (simulating root:root 0600), emit a single clean
            #    diagnostic instead of spamming bash `< ...: Permission denied` every iteration
            if os.geteuid() != 0:
                cnt_file = sticky_dir.parent / "unreadable_count"
                incus_0600 = fake_bin / "incus"
                incus_0600.write_text(
                    f'#!/usr/bin/env bash\n'
                    f'if [[ "$1" == "list" ]]; then\n'
                    f'  c=0; [[ -f "{cnt_file}" ]] && c=$(cat "{cnt_file}")\n'
                    f'  c=$((c + 1)); echo "$c" > "{cnt_file}"\n'
                    f'  if (( c == 2 )); then echo "RUNNING"; else echo "STOPPED"; fi\n'
                    f'elif [[ "$1" == "start" ]]; then\n'
                    f'  chmod 0644 "{status_log}"\n'
                    f'  printf "STATUS=NO_UPDATE\\n" > "{status_log}"\n'
                    f'  chmod 0000 "{status_log}"\n'
                    f'fi\n',
                    encoding="utf-8",
                )
                incus_0600.chmod(0o755)
                res_unreadable = subprocess.run(
                    ["bash", str(patched_script)], env=env, capture_output=True, text=True
                )
                self.assertEqual(res_unreadable.returncode, 1)
                self.assertNotIn("Permission denied", res_unreadable.stderr + res_unreadable.stdout)
                self.assertEqual(res_unreadable.stdout.count("WARN: Serial log"), 1)
                self.assertIn("is unreadable by", res_unreadable.stdout)
                self.assertEqual(res_unreadable.stdout.count("0600 root:root"), 2)
        finally:
            sticky_dir.chmod(0o755)
            status_log.chmod(0o644)
            lock_file.chmod(0o644)

    def test_ensure_fsfilesystem_metadata_limit_and_log_error_fast_fail(self) -> None:
        ver_dir = self.tmp_path / "2.0.1909.2618"
        libs_dir = ver_dir / "libs"
        libs_dir.mkdir(parents=True)
        dll_path = libs_dir / "FSFileSytem.dll"
        raw = (
            b"\x90" * 16
            + self.fco._FSFILESYSTEM_PATCH_PREFIX
            + struct.pack("<I", 100 * 1024 * 1024)
            + self.fco._FSFILESYSTEM_PATCH_SUFFIX
            + b"\x90" * 16
        )
        dll_path.write_bytes(raw)
        self.assertEqual(self.fco.ensure_fsfilesystem_metadata_limit(str(ver_dir)), "patched")
        self.assertEqual(self.fco.ensure_fsfilesystem_metadata_limit(str(ver_dir)), "already_ok")
        self.assertTrue((libs_dir / "FSFileSytem.dll.orig").is_file())

        # Log error fast-fail during update loop
        self._seed_templates()
        log_dir = self.tmp_path / "pdata" / "gxx" / "log"
        log_dir.mkdir(parents=True)
        upd_log = log_dir / "gxxupdate.exe.log"
        upd_log.write_text("", encoding="utf-8")

        def fake_find_center(name: str, confidence: float = 0.8):
            if name == "btn_update.png":
                return (100, 200)
            if name == "msg_congrats.png":
                upd_log.write_text(
                    "2026-12-29 4:57:03 ERROR GxxAppUpdate install_failed|app=32837, err=5\n",
                    encoding="utf-8",
                )
            return None

        with (
            patch.object(self.fco, "GARENA_PDATA_SRC", str(self.tmp_path / "pdata")),
            patch.object(self.fco, "wait_for_internet", return_value=True),
            patch.object(self.fco, "launch_gxxupdate", return_value=MagicMock()),
            patch.object(self.fco, "find_center", side_effect=fake_find_center),
            patch.object(self.fco, "_snapshot", side_effect=[b"before", b"after"]),
            patch.object(self.fco, "save_debug_screenshot"),
            patch.object(self.fco, "terminate_updater"),
            patch.object(self.fco.time, "sleep", return_value=None),
        ):
            self.fco.main()

        com_lines = self.status_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(com_lines[-1], "STATUS=ERROR_UPDATER_FAILED")

    def test_sync_garena_metadata_excludes_wine_reg_and_app_backups(self) -> None:
        src_pdata = self.tmp_path / "src_pdata"
        src_pdata.mkdir()
        (src_pdata / "gxx.db").write_text("db", encoding="utf-8")

        fake_proc = MagicMock(returncode=0, stdout="", stderr="")
        with (
            patch.object(self.fco, "GARENA_PDATA_SRC", str(src_pdata)),
            patch.object(self.fco, "GAME_PDATA_SYNC_DIR", str(self.tmp_path / "_garena_pdata")),
            patch.object(self.fco.subprocess, "run", return_value=fake_proc) as mock_run,
        ):
            self.fco.sync_garena_metadata()

        mock_run.assert_called_once()
        cmd = mock_run.call_args.args[0]
        self.assertEqual(cmd[0], "robocopy")
        self.assertIn("/MIR", cmd)
        xf_idx = cmd.index("/XF")
        self.assertEqual(cmd[xf_idx + 1], "_garena_reg.reg")
        xd_idx = cmd.index("/XD")
        self.assertEqual(cmd[xd_idx + 1], "_garena_app")

    def test_update_fco_changed_exit_code_and_sigterm_during_incus_start(self) -> None:
        import time

        script_src = Path(__file__).resolve().parent / "update-fco.sh"
        run_dir = self.tmp_path / "run_h30_h7"
        run_dir.mkdir()
        patched_script = run_dir / "update-fco.sh"
        status_log = self.tmp_path / "fco_h7_status.log"
        lock_file = self.tmp_path / "fco_h7.lock"
        fake_bin = self.tmp_path / "bin_h7"
        fake_bin.mkdir()
        incus_log = self.tmp_path / "incus_calls.log"
        start_started_flag = self.tmp_path / "start_started"
        state_file = self.tmp_path / "vm_state"

        body = script_src.read_text(encoding="utf-8")
        body = body.replace('STATUS_FILE="/tmp/fco_vm_status.log"', f'STATUS_FILE="{status_log}"')
        body = body.replace('LOCK_FILE="/tmp/update-fco.lock"', f'LOCK_FILE="{lock_file}"')
        body = body.replace("MAX_WAIT_ITERATIONS=600", "MAX_WAIT_ITERATIONS=3")
        body = body.replace("sleep 10", "sleep 0")
        patched_script.write_text(body, encoding="utf-8")
        patched_script.chmod(patched_script.stat().st_mode | stat.S_IXUSR)

        def write_tool(name: str, code: str) -> None:
            p = fake_bin / name
            p.write_text(f"#!/usr/bin/env bash\n{code}\n", encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IXUSR)

        write_tool("mountpoint", "exit 1")
        write_tool("lsblk", "exit 0")
        write_tool("findmnt", "exit 1")

        # 1) CHANGED_EXIT_CODE=20 (env & CLI) returns 20 on STATUS=UPDATED and 0 on STATUS=NO_UPDATE
        write_tool(
            "incus",
            f"""
if [[ "$1" == "list" ]]; then
  echo "STOPPED"
elif [[ "$1" == "config" && "$2" == "show" ]]; then
  echo "name: tiny10"
elif [[ "$1" == "start" ]]; then
  printf "STATUS=UPDATED\\n" > "{status_log}"
fi
""",
        )
        env = os.environ.copy()
        env["PATH"] = f"{fake_bin}:{env['PATH']}"
        env["MOUNT_DIR"] = str(self.tmp_path / "unused_mnt_h7")

        res_env_20 = subprocess.run(
            ["bash", str(patched_script)],
            env={**env, "CHANGED_EXIT_CODE": "20"},
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_env_20.returncode, 20, msg=res_env_20.stdout + res_env_20.stderr)

        res_cli_20 = subprocess.run(
            ["bash", str(patched_script), "--changed-exit-code", "20"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_cli_20.returncode, 20, msg=res_cli_20.stdout + res_cli_20.stderr)

        write_tool(
            "incus",
            f"""
if [[ "$1" == "list" ]]; then
  echo "STOPPED"
elif [[ "$1" == "config" && "$2" == "show" ]]; then
  echo "name: tiny10"
elif [[ "$1" == "start" ]]; then
  printf "STATUS=NO_UPDATE\\n" > "{status_log}"
fi
""",
        )
        res_no_upd = subprocess.run(
            ["bash", str(patched_script)],
            env={**env, "CHANGED_EXIT_CODE": "20"},
            capture_output=True,
            text=True,
        )
        self.assertEqual(res_no_upd.returncode, 0, msg=res_no_upd.stdout + res_no_upd.stderr)

        # 2) SIGTERM arriving DURING `incus start` must still trigger `incus stop`
        state_file.write_text("STOPPED", encoding="utf-8")
        write_tool(
            "incus",
            f"""
echo "$*" >> "{incus_log}"
if [[ "$1" == "list" ]]; then
  cat "{state_file}"
elif [[ "$1" == "config" && "$2" == "show" ]]; then
  echo "name: tiny10"
elif [[ "$1" == "start" ]]; then
  echo "RUNNING" > "{state_file}"
  touch "{start_started_flag}"
  sleep 10
elif [[ "$1" == "stop" ]]; then
  echo "STOPPED" > "{state_file}"
fi
""",
        )
        proc = subprocess.Popen(
            ["bash", str(patched_script)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 5.0
        while not start_started_flag.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(start_started_flag.exists(), "incus start did not begin in time")
        proc.terminate()
        stdout_txt, stderr_txt = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 143, msg=stdout_txt + stderr_txt)
        calls = incus_log.read_text(encoding="utf-8").splitlines()
        self.assertTrue(any(c.startswith("stop tiny10") for c in calls), msg=calls)

    def test_flush_vm_com_log_caps_read_to_stat_size(self) -> None:
        """L-13: flush_vm_com_log must not read bytes appended between stat and tail."""
        status_log = self.tmp_path / "vm_status.log"
        status_log.write_text("line1\nline2\n", encoding="utf-8")
        script_path = Path(__file__).resolve().parent / "update-fco.sh"
        script_src = script_path.read_text(encoding="utf-8")
        self.assertIn('head -c "$byte_count"', script_src)

        bash_test = f"""
set -euo pipefail
STATUS_FILE="{status_log}"
VM_LOG_OFFSET=0
VM_LOG_PARTIAL=""
WARNED_UNREADABLE=0
STALE_STATUS_SIG=""
log() {{ printf '%s\\n' "$*"; }}
stat() {{
  if [[ "$1" == "-c" && "$2" == "%s" ]]; then
    echo 6
  else
    command stat "$@"
  fi
}}
eval "$(sed -n '/^status_file_ready()/,/^stop_vm_safely()/{{/^stop_vm_safely()/d; p;}}' "{script_path}")"
flush_vm_com_log 0
printf 'OFF=%s\\n' "$VM_LOG_OFFSET"
"""
        res = subprocess.run(["bash", "-c", bash_test], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
        self.assertEqual(res.stdout.splitlines(), ["[VM] line1", "OFF=6"])

    def test_ensure_fsfilesystem_backup_is_atomic(self) -> None:
        """L-14: failed backup write must not leave a truncated FSFileSytem.dll.orig."""
        ver_dir = self.tmp_path / "ver_l14"
        libs_dir = ver_dir / "libs"
        libs_dir.mkdir(parents=True)
        dll_path = libs_dir / "FSFileSytem.dll"
        stub = (
            b"\x90" * 16
            + self.fco._FSFILESYSTEM_PATCH_PREFIX
            + struct.pack("<I", 100 * 1024 * 1024)
            + self.fco._FSFILESYSTEM_PATCH_SUFFIX
            + b"\x90" * 16
        )
        dll_path.write_bytes(stub)
        with patch.object(self.fco.os, "replace", side_effect=OSError("disk full")):
            res = self.fco.ensure_fsfilesystem_metadata_limit(str(ver_dir))
        self.assertEqual(res, "write_failed")
        self.assertFalse((libs_dir / "FSFileSytem.dll.orig").exists())
        self.assertEqual(list(libs_dir.glob(".FSFileSytem.orig.*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
