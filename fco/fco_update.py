"""Automated Garena FC Online Updater for Windows Updater VM.

Launches Garena's standalone updater utility (gxxupdate.exe) without requiring
user login, detects whether an update is pending via screen template matching,
applies the patch if available, mirrors Garena ProgramData metadata onto the
shared game volume, reports the result to the Linux NAS host over COM1, and
cleanly shuts down the VM so the NTFS master volume is flushed safely.

Required packages:
    pip install pyautogui opencv-python pillow

Required template images in the same folder as this script:
    - no_update.png    : Cropped "No app needs to update!" text
    - btn_update.png   : Cropped "Update app selected" button
    - msg_congrats.png : Cropped "Congratulations! 1 app updated" message
"""

import ctypes
import glob
import os
import socket
import subprocess
import sys
import time

import pyautogui

# Ensure 1:1 pixel coordinates with Windows Snipping Tool regardless of DPI scaling
if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

pyautogui.FAILSAFE = False

# ==============================================================================
# Configuration
# ==============================================================================

# Directory containing this script and the PNG template images (e.g., C:\Updater)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Garena installation and metadata paths
GARENA_ROOT = r"C:\Program Files (x86)\Garena\Garena"
GARENA_PDATA_SRC = r"C:\ProgramData\Garena"

# Shared metadata folder on the FC Online master game drive (update drive letter to match your setup)
GAME_PDATA_SYNC_DIR = r"E:\_garena_pdata"

# Serial port mapped to /tmp/fco_vm_status.log on the Linux NAS host
COM_PORT = r"\\.\COM1"

# Garena regional update API parameters
GARENA_REGION = "VN"
GAME_API_URL = "https://game.garena.com/api/"

# Timeouts and thresholds
INTERNET_TIMEOUT = 60       # Seconds to wait for network connectivity after boot
UI_DETECT_TIMEOUT = 45      # Seconds to wait for initial Garena Update UI state
UPDATE_TIMEOUT = 5400       # Seconds (90 minutes) to wait for patch download & installation
IMAGE_CONFIDENCE = 0.80     # OpenCV template matching confidence threshold

# Set to True for unattended VM operation; set to False when testing manually
AUTO_SHUTDOWN = True
SHUTDOWN_COUNTDOWN = 15     # Seconds before VM power-off (press Ctrl+C to abort for maintenance)

REQUIRED_TEMPLATES = (
    "no_update.png",
    "btn_update.png",
    "msg_congrats.png",
)


# ==============================================================================
# COM1 Serial Port Log Streaming
# ==============================================================================

class _SerialPortWriter:
    """Unbuffered COM1 writer opened once per process (Windows COM ports are exclusive)."""

    def __init__(self, port: str) -> None:
        self.port = port
        self._fd: int | None = None
        self._file = None

    def open(self) -> None:
        if self._fd is not None or self._file is not None:
            return
        if sys.platform == "win32" and self.port.startswith("\\\\.\\"):
            # Windows serial device paths require OPEN_EXISTING (O_WRONLY without O_CREAT/O_TRUNC)
            self._fd = os.open(self.port, os.O_WRONLY | getattr(os, "O_BINARY", 0))
        else:
            self._file = open(self.port, "wb", buffering=0)

    def write_text(self, text: str) -> None:
        if not text:
            return
        payload = text.encode("utf-8", errors="replace")
        if self._fd is not None:
            view = memoryview(payload)
            while view:
                written = os.write(self._fd, view)
                if written <= 0:
                    break
                view = view[written:]
        elif self._file is not None:
            self._file.write(payload)

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        if self._file is not None:
            try:
                self._file.close()
            except OSError:
                pass
            self._file = None


class _SerialTeeStream:
    """Tee stdout/stderr lines to both the VM console and COM1, skipping \\r-only progress lines."""

    def __init__(self, wrapped, serial_writer: _SerialPortWriter) -> None:
        self._wrapped = wrapped
        self._serial = serial_writer
        self._buf = ""

    def write(self, data: str) -> int:
        res = self._wrapped.write(data)
        if not data:
            return res
        for ch in data:
            if ch == "\n":
                self._send_line(self._buf + "\n")
                self._buf = ""
            elif ch == "\r":
                # Drop carriage-return in-place console overwrites (e.g. shutdown countdown)
                self._buf = ""
            else:
                self._buf += ch
        return res

    def _send_line(self, line: str) -> None:
        try:
            self._serial.write_text(line)
        except Exception:
            pass

    def flush(self) -> None:
        self._wrapped.flush()

    def flush_pending(self) -> None:
        if self._buf:
            self._send_line(self._buf + "\n")
            self._buf = ""

    def __getattr__(self, name: str):
        return getattr(self._wrapped, name)


_ACTIVE_SERIAL: _SerialPortWriter | None = None


def _start_serial_logging() -> tuple[_SerialPortWriter | None, object, object]:
    """Open COM_PORT once and tee sys.stdout/sys.stderr to it so the NAS host gets full VM logs."""
    global _ACTIVE_SERIAL
    orig_stdout, orig_stderr = sys.stdout, sys.stderr
    writer = _SerialPortWriter(COM_PORT)
    try:
        writer.open()
    except Exception as exc:
        print(f"[*] Serial port streaming skipped ({COM_PORT}): {exc}")
        return None, orig_stdout, orig_stderr

    _ACTIVE_SERIAL = writer
    sys.stdout = _SerialTeeStream(orig_stdout, writer)  # type: ignore[assignment]
    sys.stderr = _SerialTeeStream(orig_stderr, writer)  # type: ignore[assignment]
    return writer, orig_stdout, orig_stderr


def _stop_serial_logging(
    writer: _SerialPortWriter | None,
    orig_stdout: object,
    orig_stderr: object,
) -> None:
    """Flush any pending buffered log text, restore stdio, and close the COM port handle."""
    global _ACTIVE_SERIAL
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, _SerialTeeStream):
            stream.flush_pending()
    sys.stdout = orig_stdout  # type: ignore[assignment]
    sys.stderr = orig_stderr  # type: ignore[assignment]
    if writer is not None:
        writer.close()
    if _ACTIVE_SERIAL is writer:
        _ACTIVE_SERIAL = None


# ==============================================================================
# Helper Functions
# ==============================================================================

def check_templates() -> list[str]:
    """Log the presence of required template images at startup and return any missing names."""
    missing: list[str] = []
    for tpl in REQUIRED_TEMPLATES:
        exists = os.path.exists(os.path.join(BASE_DIR, tpl))
        status = "FOUND" if exists else "MISSING"
        print(f"[*] Template '{tpl}': {status}")
        if not exists:
            missing.append(tpl)
    return missing


def wait_for_internet(host: str = "game.garena.com", port: int = 443, timeout: int = INTERNET_TIMEOUT) -> bool:
    """Wait until outbound HTTPS connectivity to Garena's API host is available."""
    print(f"[*] Waiting for Internet connection ({host}:{port})...")
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            with socket.create_connection((host, port), timeout=min(3.0, remaining)):
                print("[+] Internet connection is ready.")
                return True
        except OSError:
            sleep_for = min(2.0, max(0.0, deadline - time.monotonic()))
            if sleep_for <= 0:
                return False
            time.sleep(sleep_for)


def find_center(img_name: str, confidence: float = IMAGE_CONFIDENCE):
    """Return the (x, y) center of a template image on screen, or None if not visible."""
    path = os.path.join(BASE_DIR, img_name)
    if not os.path.exists(path):
        return None
    img_not_found = getattr(pyautogui, "ImageNotFoundException", ())
    try:
        return pyautogui.locateCenterOnScreen(path, confidence=confidence)
    except img_not_found:
        return None
    except Exception as exc:
        if "ImageNotFoundException" in type(exc).__name__:
            return None
        raise


def save_debug_screenshot(filename: str) -> None:
    """Save a full-screen diagnostic screenshot into BASE_DIR."""
    out_path = os.path.join(BASE_DIR, filename)
    try:
        pyautogui.screenshot(out_path)
        print(f"[*] Diagnostic screenshot saved to: {out_path}")
    except Exception as exc:
        print(f"[!] Failed to save diagnostic screenshot: {exc}")


def report_to_nas(status_text: str) -> None:
    """Report execution status to the console and to the NAS host via COM1 serial port."""
    print(f"[RESULT] {status_text}")
    line = status_text + "\n"
    try:
        if _ACTIVE_SERIAL is not None:
            _ACTIVE_SERIAL.write_text(line)
        else:
            writer = _SerialPortWriter(COM_PORT)
            writer.open()
            try:
                writer.write_text(line)
            finally:
                writer.close()
    except Exception as exc:
        print(f"[*] Serial port notification skipped ({COM_PORT}): {exc}")


def _version_sort_key(exe_path: str) -> tuple:
    """Parse numeric version segments (e.g., 2.0.1909.2618) so newer builds sort last."""
    ver_str = os.path.basename(os.path.dirname(exe_path))
    parts = [int(p) if p.isdigit() else -1 for p in ver_str.split(".")]
    return (parts, ver_str)


def launch_gxxupdate() -> subprocess.Popen:
    """Locate the latest gxxupdate.exe build, configure DLL paths, and launch it."""
    # Terminate any lingering instance (gxxupdate enforces single-instance execution)
    try:
        subprocess.run(["taskkill", "/F", "/IM", "gxxupdate.exe"], capture_output=True, shell=False)
    except OSError:
        pass
    time.sleep(1)

    exes = sorted(
        glob.glob(os.path.join(glob.escape(GARENA_ROOT), "*", "gxxupdate.exe")),
        key=_version_sort_key,
    )
    if not exes:
        raise FileNotFoundError(f"Could not find gxxupdate.exe under '{GARENA_ROOT}'.")

    exe_path = exes[-1]
    ver_dir = os.path.dirname(exe_path)

    # Collect all subdirectories containing DLLs (libs\, libs\platforms\, etc.)
    dll_dirs = sorted({
        os.path.dirname(p)
        for p in glob.glob(os.path.join(glob.escape(ver_dir), "**", "*.dll"), recursive=True)
    })

    env = os.environ.copy()
    path_entries = list(dict.fromkeys([*dll_dirs, ver_dir]))
    existing_path = env.get("PATH", "")
    if existing_path:
        path_entries.append(existing_path)
    env["PATH"] = ";".join(path_entries)

    print(f"[*] Launching Garena Update from: {exe_path}")
    return subprocess.Popen(
        [
            exe_path,
            "-updateapp",
            "-lang", "en",
            "-region", GARENA_REGION,
            "-gameapiurl", GAME_API_URL,
        ],
        cwd=ver_dir,
        env=env,
    )


def terminate_updater(proc: subprocess.Popen | None) -> None:
    """Cleanly stop the gxxupdate.exe process."""
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        except OSError:
            pass
    try:
        subprocess.run(["taskkill", "/F", "/IM", "gxxupdate.exe"], capture_output=True, shell=False)
    except OSError:
        pass


def sync_garena_metadata() -> None:
    """Mirror C:\\ProgramData\\Garena to the shared game drive so client PCs see the new version."""
    drive = os.path.splitdrive(GAME_PDATA_SYNC_DIR)[0]
    if drive and not os.path.exists(drive + "\\"):
        print(f"[!] Warning: Game drive '{drive}\\' does not exist. Skipping ProgramData sync.")
        return
    if not os.path.exists(GARENA_PDATA_SRC):
        print(f"[!] Warning: Source metadata folder '{GARENA_PDATA_SRC}' does not exist. Skipping ProgramData sync.")
        return

    print(f"[*] Syncing Garena metadata '{GARENA_PDATA_SRC}' -> '{GAME_PDATA_SYNC_DIR}'...")
    # /R:2 /W:2 prevents Robocopy from hanging if gxxsvc.exe holds a lock on a log file
    result = subprocess.run(
        [
            "robocopy",
            GARENA_PDATA_SRC,
            GAME_PDATA_SYNC_DIR,
            "/MIR",
            "/R:2",
            "/W:2",
            "/NFL",
            "/NDL",
            "/NJH",
            "/NJS",
        ],
        capture_output=True,
        text=True,
        errors="replace",
        shell=False,
    )
    for out_stream in (result.stdout, result.stderr):
        if out_stream:
            for line in out_stream.splitlines():
                if line.strip():
                    print(f"[robocopy] {line.strip()}")
    # Robocopy exit codes 0-7 indicate success; 8 or higher indicates an error
    if result.returncode >= 8:
        print(f"[!] Warning: Robocopy completed with error code {result.returncode}.")
    else:
        print("[+] Garena metadata synchronized successfully.")


# ==============================================================================
# Main Execution Flow
# ==============================================================================

def main() -> None:
    proc = None
    serial_writer, orig_stdout, orig_stderr = _start_serial_logging()
    try:
        missing_templates = check_templates()
        if missing_templates:
            print(f"[-] Error: Missing required template image(s): {', '.join(missing_templates)}")
            report_to_nas("STATUS=ERROR_MISSING_TEMPLATES")
            sys.exit(1)

        if not wait_for_internet():
            print("[-] Error: Internet connection timed out.")
            report_to_nas("STATUS=ERROR_NO_INTERNET")
            sys.exit(1)

        proc = launch_gxxupdate()
        time.sleep(3)

        # Step 1: Poll for up to UI_DETECT_TIMEOUT seconds to detect initial updater state
        print(f"[*] Checking FC Online update status (timeout: {UI_DETECT_TIMEOUT}s)...")
        action = None
        start_check = time.monotonic()
        while time.monotonic() - start_check < UI_DETECT_TIMEOUT:
            if find_center("no_update.png"):
                action = "NO_UPDATE"
                break
            btn = find_center("btn_update.png")
            if btn:
                pyautogui.click(btn)
                action = "UPDATING"
                break
            time.sleep(2)

        # Step 2: Handle detected state
        if action == "NO_UPDATE":
            print("[+] FC Online is already up to date. Closing Garena Update.")
            terminate_updater(proc)
            report_to_nas("STATUS=NO_UPDATE")

        elif action == "UPDATING":
            print(
                f"[+] Clicked 'Update app selected'. "
                f"Downloading and applying patch (max wait: {UPDATE_TIMEOUT // 60} minutes)..."
            )
            deadline = time.monotonic() + UPDATE_TIMEOUT
            updated_ok = False
            while time.monotonic() < deadline:
                if find_center("msg_congrats.png"):
                    updated_ok = True
                    break
                time.sleep(5)

            if updated_ok:
                # Allow final metadata writes to settle before closing gxxupdate.exe
                time.sleep(5)
                terminate_updater(proc)
                time.sleep(3)
                print("[+] FC Online update completed successfully!")
                sync_garena_metadata()
                report_to_nas("STATUS=UPDATED")
            else:
                print("[-] Error: Update timed out before completion screen appeared.")
                # Capture screenshot BEFORE terminating gxxupdate.exe so the UI state is visible
                save_debug_screenshot("last_error.png")
                terminate_updater(proc)
                report_to_nas("STATUS=ERROR_TIMEOUT")

        else:
            print(
                f"[-] Error: Could not recognize Garena Update UI within {UI_DETECT_TIMEOUT}s."
            )
            save_debug_screenshot("last_unknown.png")
            terminate_updater(proc)
            report_to_nas("STATUS=ERROR_UI_NOT_FOUND")

    except Exception as exc:
        print(f"[!] Unexpected error: {exc}")
        save_debug_screenshot("last_crash.png")
        report_to_nas("STATUS=ERROR_CRASH")

    finally:
        try:
            terminate_updater(proc)

            if AUTO_SHUTDOWN:
                print("\n========================================================")
                print(f" VM WILL AUTOMATICALLY SHUT DOWN IN {SHUTDOWN_COUNTDOWN} SECONDS!")
                print(" (Press Ctrl+C or close this window to keep the VM on)")
                print("========================================================")
                try:
                    for remaining in range(SHUTDOWN_COUNTDOWN, 0, -1):
                        print(f"Shutting down in {remaining:2d}s...", end="\r", flush=True)
                        time.sleep(1)
                    print("\n[*] Initiating clean Windows shutdown to flush NTFS volumes...")
                    subprocess.run(["shutdown", "/s", "/t", "2", "/f"], shell=False)
                except KeyboardInterrupt:
                    print("\n[*] Auto-shutdown canceled for manual VM maintenance.")
        finally:
            _stop_serial_logging(serial_writer, orig_stdout, orig_stderr)


if __name__ == "__main__":
    main()
