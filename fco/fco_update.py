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
import re
import socket
import struct
import subprocess
import sys
import tempfile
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

# Garena 2.0.1909.2618's libs\FSFileSytem.dll hardcodes libtorrent's
# session_settings.max_metadata_size to 100 MiB (0x06400000), causing HTTP
# metadata downloads >100 MiB (e.g. FC Online VN's >132 MiB patch pool) to fail
# with EFBIG ("File too large"). Raise the signed int32 cap to 512 MiB.
GARENA_METADATA_LIMIT_BYTES = 512 * 1024 * 1024
_FSFILESYSTEM_PATCH_PREFIX = (
    b"\xc7\x84\x24\x18\x01\x00\x00\x10\x27\x00\x00"
    b"\xc7\x84\x24\x1c\x01\x00\x00"
)
_FSFILESYSTEM_PATCH_SUFFIX = b"\x83\xfe\x02\x75\x14"

# Timeouts and thresholds
INTERNET_TIMEOUT = 60       # Seconds to wait for network connectivity after boot
UI_DETECT_TIMEOUT = 45      # Seconds to wait for initial Garena Update UI state
UPDATE_TIMEOUT = 5400       # Seconds (90 minutes) to wait for patch download & installation
IMAGE_CONFIDENCE = 0.80     # OpenCV template matching confidence threshold

# Window title of the gxxupdate UI; it must be focused or Windows swallows the first click
UPDATER_WINDOW_TITLE = "Garena Update"

# Click reliability tuning: the "Update app selected" button is only pressed when the
# updater window already owns the foreground. A single blind click on a background
# window merely activates it, so activate with a real title-bar click first, then press
# the button, verify the UI reacted, and retry (with a direct window-message click).
CLICK_ATTEMPTS = 3
CLICK_SETTLE_SECONDS = 2.0      # Seconds to wait after a click before verifying the UI
CLICK_RETRY_INTERVAL = 60.0     # Seconds between re-click attempts while waiting for the patch
CLICK_VERIFY_SIZE = (420, 80)   # Pixel area around the button compared before/after a click
TITLE_BAR_CLICK_OFFSET = 12     # Pixels below the window top used for the activation click
MOUSE_PRESS_SECONDS = 0.08      # Hold time between mouse-down and mouse-up (zero-length clicks get dropped)

# The "Update app selected" bar is the bottom ~13% of the updater window (measured at
# several window sizes). It is derived from the window geometry, never from the template,
# because a mis-cropped template must not be able to drag the click target upwards.
BUTTON_BAR_HEIGHT_RATIO = 0.14
BUTTON_BAR_MIN_HEIGHT = 28
BUTTON_BAR_MAX_HEIGHT = 96

# Reaction check area: the status column and the action bar, excluding the animated logo
VERIFY_REGION_LEFT_RATIO = 0.40
VERIFY_REGION_TOP_RATIO = 0.35

# WM_* mouse messages posted straight to the updater window (input-queue bypass)
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
MK_LBUTTON = 0x0001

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
        parts = data.split("\n")
        for idx, segment in enumerate(parts):
            if "\r" in segment:
                segment = segment.rsplit("\r", 1)[-1]
                self._buf = ""
            if idx < len(parts) - 1:
                self._send_line(self._buf + segment + "\n")
                self._buf = ""
            else:
                self._buf += segment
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


_TEMPLATE_CACHE: dict[str, tuple[int, int, object]] = {}


def _load_template(path: str):
    """Cache small template PNGs in memory so polling avoids disk I/O + PNG re-decode every 2-5s."""
    try:
        st = os.stat(path)
        sig = (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return path
    cached = _TEMPLATE_CACHE.get(path)
    if cached is not None and cached[0] == sig[0] and cached[1] == sig[1]:
        return cached[2]
    try:
        from PIL import Image

        with Image.open(path) as im:
            im.load()
            copy = im.copy()
        _TEMPLATE_CACHE[path] = (sig[0], sig[1], copy)
        return copy
    except Exception:
        return path


def _updater_search_region() -> tuple[int, int, int, int] | None:
    """Return the visible Garena Update window region (left, top, w, h) to shrink OpenCV buffers."""
    try:
        hwnd = _find_updater_hwnd()
        if not hwnd:
            return None
        rect = _window_rect(hwnd)
        if not rect:
            return None
        left, top, right, bottom = rect
        w, h = right - left, bottom - top
        if w < 160 or h < 120:
            return None
        scale = _click_scale()
        return (
            max(0, int(left / scale[0])),
            max(0, int(top / scale[1])),
            max(1, int(w / scale[0])),
            max(1, int(h / scale[1])),
        )
    except Exception:
        return None


def find_center(img_name: str, confidence: float = IMAGE_CONFIDENCE, region=None):
    """Return the (x, y) center of a template image on screen, or None if not visible."""
    path = os.path.join(BASE_DIR, img_name)
    if not os.path.exists(path):
        return None
    tpl = _load_template(path)
    img_not_found = getattr(pyautogui, "ImageNotFoundException", ())

    if region is None:
        win_region = _updater_search_region()
        if win_region is not None:
            try:
                hit = pyautogui.locateCenterOnScreen(tpl, confidence=confidence, region=win_region)
                if hit is not None:
                    return hit
            except Exception:
                pass

    try:
        return pyautogui.locateCenterOnScreen(tpl, confidence=confidence, region=region)
    except img_not_found:
        return None
    except Exception as exc:
        if region is not None:
            # Region searches (e.g. the button bar) are best-effort: a region smaller than
            # the template makes OpenCV raise, and the caller falls back to the bar centre.
            return None
        if "ImageNotFoundException" in type(exc).__name__:
            return None
        raise


def _template_size(img_name: str) -> tuple[int, int] | None:
    """Pixel size of a template image, used to keep search regions large enough."""
    try:
        from PIL import Image

        with Image.open(os.path.join(BASE_DIR, img_name)) as img:
            return img.size
    except Exception:
        return None


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


_USER32 = None
_BAR_FALLBACK_WARNED = False
_TEMPLATE_SIZE_WARNED = False


def _user32():
    """Return user32 with 64-bit-safe prototypes (ctypes otherwise truncates HWNDs to int)."""
    global _USER32
    if _USER32 is not None:
        return _USER32
    u = ctypes.windll.user32
    u.FindWindowW.restype = ctypes.c_void_p
    u.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    u.GetForegroundWindow.restype = ctypes.c_void_p
    u.GetForegroundWindow.argtypes = []
    u.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
    u.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    u.IsWindowVisible.argtypes = [ctypes.c_void_p]
    u.IsWindow.argtypes = [ctypes.c_void_p]
    u.IsIconic.argtypes = [ctypes.c_void_p]
    u.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    u.BringWindowToTop.argtypes = [ctypes.c_void_p]
    u.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    u.AllowSetForegroundWindow.argtypes = [ctypes.c_uint]
    u.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RECT)]
    u.ScreenToClient.argtypes = [ctypes.c_void_p, ctypes.POINTER(_POINT)]
    u.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
    _USER32 = u
    return u


def _window_rect(hwnd) -> tuple[int, int, int, int] | None:
    """Return the window screen rectangle (left, top, right, bottom)."""
    if sys.platform != "win32" or not hwnd:
        return None
    try:
        rect = _RECT()
        if not _user32().GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        return None


def _is_elevated():
    """True when this Python process runs elevated (needed to inject input into elevated windows)."""
    if sys.platform != "win32":
        return None
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return None


def _cursor_position():
    """Current absolute pointer position, or None when it cannot be read."""
    try:
        pos = pyautogui.position()
        return (int(pos[0]), int(pos[1]))
    except Exception:
        return None


def _click_scale() -> tuple[float, float]:
    """Map template-match (screenshot) pixels into the coordinate space pyautogui.click uses.

    They are identical with per-monitor DPI awareness; without it (or when the virtual
    desktop is larger than the primary screen) a blindly reused match point lands offset.
    """
    image = None
    try:
        screen_w, screen_h = pyautogui.size()
        image = pyautogui.screenshot()
        img_w, img_h = image.size
        if img_w > 0 and img_h > 0:
            return (screen_w / img_w, screen_h / img_h)
    except Exception:
        pass
    finally:
        if image is not None and hasattr(image, "close"):
            try:
                image.close()
            except Exception:
                pass
    return (1.0, 1.0)


def _to_click_point(center, scale: tuple[float, float]) -> tuple[int, int]:
    """Convert a template-match point into the coordinates used for the actual click."""
    try:
        x, y = int(center[0]), int(center[1])
    except (TypeError, IndexError, ValueError):
        x, y = int(center.x), int(center.y)
    return (int(round(x * scale[0])), int(round(y * scale[1])))



def _find_updater_hwnd(title: str = UPDATER_WINDOW_TITLE):
    """Return the HWND of the Garena Update window, matching the title exactly or partially."""
    if sys.platform != "win32":
        return None
    user32 = _user32()
    hwnd = user32.FindWindowW(None, title)
    if hwnd:
        return hwnd

    target = title.strip().lower()
    matches: list[int] = []
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
    user32.EnumWindows.argtypes = [enum_proc, ctypes.c_void_p]

    def _collect(candidate, _lparam):
        if not user32.IsWindowVisible(candidate):
            return True
        length = user32.GetWindowTextLengthW(candidate)
        if length:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(candidate, buf, length + 1)
            if target in buf.value.strip().lower():
                matches.append(candidate)
        return True

    user32.EnumWindows(enum_proc(_collect), 0)
    best, best_area = None, 0
    for candidate in matches:
        rect = _window_rect(candidate)
        if not rect:
            continue
        area = (rect[2] - rect[0]) * (rect[3] - rect[1])
        if area > best_area:
            best, best_area = candidate, area
    return best


def focus_updater_window(title: str = UPDATER_WINDOW_TITLE) -> bool:
    """Bring the updater window to the foreground so clicks land on its buttons."""
    if sys.platform != "win32":
        return False
    hwnd = _find_updater_hwnd(title)
    if not hwnd:
        return False
    user32 = _user32()
    try:
        # Without ASFW_ANY, Windows ignores SetForegroundWindow from a background process
        user32.AllowSetForegroundWindow(ctypes.c_uint(-1).value)
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)   # SW_RESTORE
        else:
            user32.ShowWindow(hwnd, 5)   # SW_SHOW
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        if user32.GetForegroundWindow() != hwnd:
            # Simulating an ALT press unlocks SetForegroundWindow on locked desktops
            user32.keybd_event(0x12, 0, 0, 0)
            user32.SetForegroundWindow(hwnd)
            user32.keybd_event(0x12, 0, 2, 0)
        time.sleep(0.5)
        return user32.GetForegroundWindow() == hwnd
    except Exception:
        return False


def _click_title_bar(hwnd, scale: tuple[float, float]) -> None:
    """Click the updater's title bar: a genuine input gesture that activates the window.

    This is what a human does with a background window, and unlike SetForegroundWindow
    it cannot be silently ignored by the foreground lock.
    """
    rect = _window_rect(hwnd)
    if not rect:
        return
    left, top, right, _bottom = rect
    if right - left < 80:
        return
    x = left + (right - left) // 3   # away from the minimize/maximize/close buttons
    y = top + TITLE_BAR_CLICK_OFFSET
    # GetWindowRect() coordinates are already in click/pointer space; never double-scale.
    pyautogui.click(int(x), int(y))
    time.sleep(0.5)


def _activate_updater(hwnd, scale: tuple[float, float]) -> bool:
    """Make the updater window the active window using the API and/or a title-bar click."""
    focused = focus_updater_window()
    if hwnd:
        _click_title_bar(hwnd, scale)
    if sys.platform == "win32" and hwnd:
        try:
            focused = _user32().GetForegroundWindow() == hwnd
        except Exception:
            pass
    return focused


def _post_button_click(hwnd, point: tuple[int, int]) -> bool:
    """Deliver WM_LBUTTON* straight to the updater window, bypassing the input queue.

    Used when a normal click is ignored (focus lock, injected input filtered, etc.).
    """
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        user32 = _user32()
        client = _POINT(int(point[0]), int(point[1]))
        if not user32.ScreenToClient(hwnd, ctypes.byref(client)):
            return False
        lparam = ((client.y & 0xFFFF) << 16) | (client.x & 0xFFFF)
        user32.PostMessageW(hwnd, WM_MOUSEMOVE, 0, lparam)
        user32.PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lparam)
        user32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lparam)
        return True
    except Exception:
        return False


def _button_region(center) -> tuple[int, int, int, int]:
    """Build a screenshot region (left, top, width, height) centered on the detected button."""
    try:
        cx, cy = int(center[0]), int(center[1])
    except (TypeError, IndexError, ValueError):
        cx, cy = int(center.x), int(center.y)
    width, height = CLICK_VERIFY_SIZE
    return (cx - width // 2, cy - height // 2, width, height)


def _verify_region(hwnd, scale: tuple[float, float]) -> tuple[int, int, int, int] | None:
    """Region used to detect a reaction: the status column + action bar of the window.

    The animated logo on the left is deliberately excluded so a spinner cannot pass for a
    successful click, while the game status text ('Pending' -> 'Downloading') is included.
    """
    rect = _window_rect(hwnd)
    if not rect:
        return None
    left, top, right, bottom = rect
    width, height = right - left, bottom - top
    if width < 160 or height < 120:
        return None
    region_left = left + int(width * VERIFY_REGION_LEFT_RATIO)
    region_top = top + int(height * VERIFY_REGION_TOP_RATIO)
    return (
        max(0, int(region_left / scale[0])),
        max(0, int(region_top / scale[1])),
        max(1, int((right - region_left) / scale[0])),
        max(1, int((bottom - region_top) / scale[1])),
    )


def _snapshot(region) -> bytes | None:
    """Raw pixels of a screenshot region (None when it cannot be captured)."""
    if not region:
        return None
    image = None
    try:
        image = pyautogui.screenshot(region=tuple(region))
        return image.tobytes()
    except Exception:
        return None
    finally:
        if image is not None and hasattr(image, "close"):
            try:
                image.close()
            except Exception:
                pass


def _region_signature(center) -> bytes | None:
    """Snapshot the button area so before/after screenshots can prove the click was handled."""
    return _snapshot(_button_region(center))


def _reaction_region(hwnd, scale: tuple[float, float], btn):
    """Pick the area whose pixels must change when the update button is pressed."""
    region = _verify_region(hwnd, scale)
    return region if region else _button_region(btn)


def _button_reacted(region, before: bytes | None) -> bool:
    """True when the watched area changed (or the completion screen appeared) after a click."""
    if find_center("msg_congrats.png"):
        return True
    after = _snapshot(region)
    return before is not None and after is not None and after != before


def _point_in_region(point, region) -> bool:
    """True when a template-match point lies inside a (left, top, width, height) region."""
    try:
        px, py = float(point[0]), float(point[1])
    except (TypeError, IndexError, ValueError):
        px, py = float(point.x), float(point.y)
    x, y, width, height = region[:4]
    return x <= px <= x + width and y <= py <= y + height


def resolve_update_button(hwnd, scale: tuple[float, float]):
    """Return the screenshot-space point of the 'Update app selected' bar.

    A full-screen match of `btn_update.png` can land on a false positive, and whenever the
    template is bigger than the action bar (e.g. it is actually a crop of the whole window)
    its size must not influence the target. The bar is therefore derived from the updater
    window's rectangle; the template is only allowed to refine the X position inside it.
    """
    rect = _window_rect(hwnd)
    if not rect:
        return find_center("btn_update.png")

    left, top, right, bottom = rect
    width, height = right - left, bottom - top
    if width < 160 or height < 120:
        return find_center("btn_update.png")

    bar_height = max(
        BUTTON_BAR_MIN_HEIGHT,
        min(int(height * BUTTON_BAR_HEIGHT_RATIO), BUTTON_BAR_MAX_HEIGHT),
    )
    bar_center = (left + width // 2, bottom - bar_height // 2)

    # pyautogui template coordinates live in screenshot pixels; window rect lives in click pixels
    bar_width_shot = max(1, int(width / scale[0]))
    bar_height_shot = max(1, int(bar_height / scale[1]))
    template = _template_size("btn_update.png")
    if template and (template[0] > bar_width_shot or template[1] > bar_height_shot):
        global _TEMPLATE_SIZE_WARNED
        if not _TEMPLATE_SIZE_WARNED:
            _TEMPLATE_SIZE_WARNED = True
            print(
                f"[!] Template 'btn_update.png' is {template[0]}x{template[1]} px, larger than the "
                f"{bar_width_shot}x{bar_height_shot} px action bar - it is not a crop of the button. "
                "Using the bar centre; re-crop btn_update.png to just the button to enable matching."
            )
        return (int(round(bar_center[0] / scale[0])), int(round(bar_center[1] / scale[1])))

    bar_region = (
        max(0, int(left / scale[0])),
        max(0, int(bottom / scale[1]) - bar_height_shot),
        bar_width_shot,
        bar_height_shot,
    )
    match = find_center("btn_update.png", confidence=IMAGE_CONFIDENCE, region=bar_region)
    if match is not None and _point_in_region(match, bar_region):
        return (int(round(match[0])), int(round(match[1])))

    global _BAR_FALLBACK_WARNED
    if not _BAR_FALLBACK_WARNED:
        _BAR_FALLBACK_WARNED = True
        print(
            f"[*] 'btn_update.png' did not match inside the action bar (region {bar_region}); "
            "clicking the bar centre instead."
        )
    return (int(round(bar_center[0] / scale[0])), int(round(bar_center[1] / scale[1])))


def click_update_button(max_attempts: int = CLICK_ATTEMPTS) -> bool:
    """Click 'Update app selected' until the updater UI visibly reacts.

    A click sent while the updater window is in the background only focuses the window,
    which is why the old code logged a click that never started the patch. Each attempt
    activates the window (real title-bar click), presses the button, verifies the button
    area actually changed, and falls back to a direct window-message click.
    """
    scale = _click_scale()
    if abs(scale[0] - 1.0) > 0.01 or abs(scale[1] - 1.0) > 0.01:
        print(f"[*] Click scale {scale[0]:.3f}x{scale[1]:.3f} (screenshot vs pointer space).")

    for attempt in range(1, max_attempts + 1):
        hwnd = _find_updater_hwnd()
        focused = _activate_updater(hwnd, scale)

        btn = resolve_update_button(hwnd, scale)
        if not btn:
            # Button vanished: either the patch already runs or the UI moved on
            return find_center("msg_congrats.png") is not None

        # Hover the button first so the "before" snapshot already includes hover styling;
        # otherwise the mere mouse move would look like a successful press.
        point = _to_click_point(btn, scale)
        region = _reaction_region(hwnd, scale, btn)
        pyautogui.moveTo(point[0], point[1])
        time.sleep(0.3)
        before = _snapshot(region)
        # A real click holds the button down briefly; zero-length synthetic clicks are
        # dropped by some Chromium/Qt based updater UIs.
        pyautogui.mouseDown()
        time.sleep(MOUSE_PRESS_SECONDS)
        pyautogui.mouseUp()
        time.sleep(CLICK_SETTLE_SECONDS)

        if _button_reacted(region, before):
            return True

        # Fallback: post the click as window messages so it does not depend on focus/input queue
        if _post_button_click(hwnd, point):
            time.sleep(CLICK_SETTLE_SECONDS)
            if _button_reacted(region, before):
                print("[*] 'Update app selected' accepted a direct window-message click.")
                return True

        print(
            f"[!] 'Update app selected' did not react to click (attempt {attempt}/{max_attempts}): "
            f"target={point} cursor={_cursor_position()} focused={'yes' if focused else 'no'} "
            f"window='{UPDATER_WINDOW_TITLE if hwnd else 'not found'}' rect={_window_rect(hwnd)}."
        )
        if attempt < max_attempts:
            print("[!] Refocusing and retrying...")
            time.sleep(1)
        else:
            if sys.platform == "win32" and _is_elevated() is False:
                print(
                    "[!] Python is not elevated: Windows (UIPI) blocks synthetic input to "
                    "elevated windows. Run this script as Administrator."
                )
            save_debug_screenshot("last_click_failed.png")

    return False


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


def _update_pe_checksum(buf: bytearray) -> None:
    """Recompute PE OptionalHeader.CheckSum in-place when a valid PE has a non-zero checksum."""
    if len(buf) < 0x40 or buf[:2] != b"MZ":
        return
    pe_off = struct.unpack_from("<I", buf, 0x3C)[0]
    checksum_off = pe_off + 24 + 64
    if pe_off < 0x40 or checksum_off + 4 > len(buf):
        return
    if buf[pe_off : pe_off + 4] != b"PE\x00\x00":
        return
    if struct.unpack_from("<I", buf, checksum_off)[0] == 0:
        return

    acc = 0
    end_even = len(buf) & ~1
    for off in range(0, end_even, 2):
        if off == checksum_off or off == checksum_off + 2:
            continue
        acc += buf[off] | (buf[off + 1] << 8)
        acc = (acc & 0xFFFF) + (acc >> 16)
    if len(buf) & 1:
        acc += buf[-1]
        acc = (acc & 0xFFFF) + (acc >> 16)
    acc = (acc & 0xFFFF) + (acc >> 16)
    struct.pack_into("<I", buf, checksum_off, (acc + len(buf)) & 0xFFFFFFFF)


def ensure_fsfilesystem_metadata_limit(
    ver_dir: str,
    *,
    min_limit_bytes: int = GARENA_METADATA_LIMIT_BYTES,
) -> str:
    """Raise Garena's hardcoded 100 MiB libtorrent max_metadata_size in FSFileSytem.dll."""
    if min_limit_bytes <= 0 or min_limit_bytes >= 0x7FFFFFFF:
        raise ValueError(f"Invalid min_limit_bytes: {min_limit_bytes}")
    libs_dir = os.path.join(ver_dir, "libs")
    if not os.path.isdir(libs_dir):
        return "not_found"
    dll_path = None
    for name in ("FSFileSytem.dll", "FSFileSystem.dll"):
        cand = os.path.join(libs_dir, name)
        if os.path.isfile(cand):
            dll_path = cand
            break
    if dll_path is None:
        return "not_found"
    if os.path.islink(dll_path):
        return "skipped_symlink"
    try:
        with open(dll_path, "rb") as fp:
            raw = fp.read()
    except OSError as exc:
        print(f"[!] Could not read {os.path.basename(dll_path)}: {exc}")
        return "write_failed"

    prefix = _FSFILESYSTEM_PATCH_PREFIX
    suffix = _FSFILESYSTEM_PATCH_SUFFIX
    plen, slen = len(prefix), len(suffix)
    matches = []
    pos = 0
    while True:
        idx = raw.find(prefix, pos)
        if idx == -1:
            break
        imm_off = idx + plen
        suf_off = imm_off + 4
        if suf_off + slen <= len(raw) and raw[suf_off : suf_off + slen] == suffix:
            matches.append(imm_off)
        pos = idx + 1
    if len(matches) != 1:
        return "pattern_not_found"

    imm_off = matches[0]
    current = struct.unpack_from("<I", raw, imm_off)[0]
    if current >= min_limit_bytes:
        return "already_ok"

    # Stop gxxsvc.exe on Windows if running so FSFileSytem.dll is not locked during replacement
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/IM", "gxxsvc.exe"],
                capture_output=True,
                timeout=15,
                shell=False,
            )
            time.sleep(1)
        except (OSError, subprocess.SubprocessError):
            pass

    backup_path = dll_path + ".orig"
    if not os.path.exists(backup_path) and not os.path.islink(backup_path):
        backup_tmp = None
        try:
            fd, backup_tmp = tempfile.mkstemp(
                prefix=".FSFileSytem.orig.", suffix=".tmp", dir=libs_dir
            )
            with os.fdopen(fd, "wb") as bfp:
                bfp.write(raw)
            os.replace(backup_tmp, backup_path)
            backup_tmp = None
        except OSError as exc:
            print(f"[!] Could not write backup '{backup_path}': {exc}")
            return "write_failed"
        finally:
            if backup_tmp and os.path.exists(backup_tmp):
                try:
                    os.unlink(backup_tmp)
                except OSError:
                    pass

    buf = bytearray(raw)
    struct.pack_into("<I", buf, imm_off, min_limit_bytes)
    _update_pe_checksum(buf)
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".fsfile_", suffix=".tmp", dir=libs_dir)
        with os.fdopen(fd, "wb") as tfp:
            tfp.write(buf)
        os.replace(tmp_path, dll_path)
        tmp_path = None
    except OSError as exc:
        print(f"[!] Could not patch '{dll_path}': {exc}")
        return "write_failed"
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    print(
        f"[*] Patched {os.path.basename(dll_path)} max_metadata_size: "
        f"{current // (1024 * 1024)} MiB -> {min_limit_bytes // (1024 * 1024)} MiB "
        f"(backup: {os.path.basename(backup_path)})."
    )
    return "patched"


def _snapshot_garena_log_offsets() -> dict[str, int]:
    log_dir = os.path.join(GARENA_PDATA_SRC, "gxx", "log")
    offsets: dict[str, int] = {}
    for name in ("gxxupdate.exe.log", "gxxsvc.exe.log", "torrent_common.log"):
        path = os.path.join(log_dir, name)
        try:
            offsets[name] = os.path.getsize(path) if os.path.isfile(path) else 0
        except OSError:
            offsets[name] = 0
    return offsets


def _read_new_log_text(path: str, start_offset: int, *, max_bytes: int = 262144) -> str:
    if not os.path.isfile(path) or os.path.islink(path):
        return ""
    try:
        size = os.path.getsize(path)
        offset = start_offset if 0 <= start_offset <= size else 0
        if size - offset > max_bytes:
            offset = size - max_bytes
        if size <= offset:
            return ""
        with open(path, "rb") as fp:
            fp.seek(offset)
            data = fp.read(max_bytes)
        return data.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _detect_garena_log_error(log_offsets: dict[str, int]) -> str | None:
    log_dir = os.path.join(GARENA_PDATA_SRC, "gxx", "log")
    upd_text = _read_new_log_text(
        os.path.join(log_dir, "gxxupdate.exe.log"), log_offsets.get("gxxupdate.exe.log", 0)
    )
    if not upd_text:
        return None
    matches = re.findall(r"GxxAppUpdate\s+install_failed\|([^\r\n]+)", upd_text)
    if not matches:
        return None
    parts = [f"install_failed ({matches[-1].strip()})"]
    svc_text = _read_new_log_text(
        os.path.join(log_dir, "gxxsvc.exe.log"), log_offsets.get("gxxsvc.exe.log", 0)
    )
    if svc_text:
        job_matches = re.findall(r"GasPipeClient\s+job_error\|([^\r\n]+)", svc_text)
        if job_matches:
            parts.append(f"job_error ({job_matches[-1].strip()})")
    tor_text = _read_new_log_text(
        os.path.join(log_dir, "torrent_common.log"), log_offsets.get("torrent_common.log", 0)
    )
    if tor_text and "File too large" in tor_text:
        parts.append("HTTP metadata 'File too large' (>max_metadata_size)")
    return "; ".join(parts)


def launch_gxxupdate() -> subprocess.Popen:
    """Locate the latest gxxupdate.exe build, configure DLL paths, and launch it."""
    # Terminate any lingering instance (gxxupdate enforces single-instance execution)
    try:
        subprocess.run(
            ["taskkill", "/F", "/IM", "gxxupdate.exe"],
            capture_output=True,
            timeout=15,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError):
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
    ensure_fsfilesystem_metadata_limit(ver_dir)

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
        subprocess.run(
            ["taskkill", "/F", "/IM", "gxxupdate.exe"],
            capture_output=True,
            timeout=15,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def sync_garena_metadata() -> bool:
    """Mirror C:\\ProgramData\\Garena to the shared game drive so client PCs see the new version."""
    drive = os.path.splitdrive(GAME_PDATA_SYNC_DIR)[0]
    if drive and not os.path.exists(drive + "\\"):
        print(f"[!] Warning: Game drive '{drive}\\' does not exist. Skipping ProgramData sync.")
        return False
    if not os.path.isdir(GARENA_PDATA_SRC):
        print(f"[!] Warning: Source metadata folder '{GARENA_PDATA_SRC}' does not exist. Skipping ProgramData sync.")
        return False
    try:
        if not any(os.scandir(GARENA_PDATA_SRC)):
            print(
                f"[!] Warning: Source metadata folder '{GARENA_PDATA_SRC}' is empty. "
                "Skipping robocopy /MIR to avoid wiping master metadata."
            )
            return False
    except OSError as exc:
        print(f"[!] Warning: Cannot inspect '{GARENA_PDATA_SRC}' ({exc}). Skipping ProgramData sync.")
        return False

    print(f"[*] Syncing Garena metadata '{GARENA_PDATA_SRC}' -> '{GAME_PDATA_SYNC_DIR}'...")
    # /R:2 /W:2 prevents Robocopy from hanging if gxxsvc.exe holds a lock on a log file
    try:
        result = subprocess.run(
            [
                "robocopy",
                GARENA_PDATA_SRC,
                GAME_PDATA_SYNC_DIR,
                "/MIR",
                "/XF",
                "_garena_reg.reg",
                "/XD",
                "_garena_app",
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
            timeout=300,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[!] Warning: Robocopy metadata sync failed ({exc}).")
        return False
    for out_stream in (result.stdout, result.stderr):
        if out_stream:
            for line in out_stream.splitlines():
                if line.strip():
                    print(f"[robocopy] {line.strip()}")
    # Robocopy exit codes 0-7 indicate success; 8 or higher indicates an error
    if result.returncode >= 8:
        print(f"[!] Warning: Robocopy completed with error code {result.returncode}.")
        return False
    print("[+] Garena metadata synchronized successfully.")
    return True


# ==============================================================================
# Main Execution Flow
# ==============================================================================

def main() -> int:
    proc = None
    exit_code = 0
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

        log_offsets = _snapshot_garena_log_offsets()
        proc = launch_gxxupdate()
        time.sleep(3)
        # The updater starts behind the Python console; activate it so template checks see its UI
        focused = focus_updater_window()
        if sys.platform == "win32":
            scale = _click_scale()
            print(
                f"[*] Pointer mode: elevated={_is_elevated()} "
                f"scale={scale[0]:.3f}x{scale[1]:.3f} updater-focused={focused}"
            )

        # Step 1: Poll for up to UI_DETECT_TIMEOUT seconds to detect initial updater state
        print(f"[*] Checking FC Online update status (timeout: {UI_DETECT_TIMEOUT}s)...")
        action = None
        exited_early = False
        start_check = time.monotonic()
        while time.monotonic() - start_check < UI_DETECT_TIMEOUT:
            if find_center("no_update.png"):
                action = "NO_UPDATE"
                break
            if find_center("btn_update.png"):
                action = "UPDATING"
                break
            if proc is not None and isinstance(proc.poll(), int):
                exited_early = True
                break
            time.sleep(2)

        # Step 2: Handle detected state
        if action == "NO_UPDATE":
            print("[+] FC Online is already up to date. Closing Garena Update.")
            terminate_updater(proc)
            report_to_nas("STATUS=NO_UPDATE")

        elif action == "UPDATING":
            # Only claim the click once the updater UI actually reacted to it
            clicked = click_update_button()
            if clicked:
                print(
                    f"[+] Clicked 'Update app selected'. "
                    f"Downloading and applying patch (max wait: {UPDATE_TIMEOUT // 60} minutes)..."
                )
            else:
                print(
                    "[!] Update button clicked but the updater UI did not change yet. "
                    "Keeping the patch window open and retrying while waiting..."
                )

            deadline = time.monotonic() + UPDATE_TIMEOUT
            next_reclick = time.monotonic() + CLICK_RETRY_INTERVAL
            updated_ok = False
            updater_exited = False
            updater_error_detail = None
            while time.monotonic() < deadline:
                if find_center("msg_congrats.png"):
                    updated_ok = True
                    break
                log_err = _detect_garena_log_error(log_offsets)
                if log_err:
                    updater_error_detail = log_err
                    break
                if proc is not None and isinstance(proc.poll(), int):
                    # Re-check congrats once in case the window closed just after finishing
                    if find_center("msg_congrats.png"):
                        updated_ok = True
                    else:
                        updater_exited = True
                    break
                if not clicked and time.monotonic() >= next_reclick:
                    next_reclick = time.monotonic() + CLICK_RETRY_INTERVAL
                    if find_center("btn_update.png"):
                        clicked = click_update_button()
                        if clicked:
                            print(
                                "[+] Clicked 'Update app selected' on retry. "
                                "Downloading and applying patch..."
                            )
                time.sleep(5)

            if updated_ok:
                # Allow final metadata writes to settle before closing gxxupdate.exe
                time.sleep(5)
                terminate_updater(proc)
                time.sleep(3)
                print("[+] FC Online update completed successfully!")
                if sync_garena_metadata():
                    report_to_nas("STATUS=UPDATED")
                else:
                    exit_code = 1
                    report_to_nas("STATUS=ERROR_METADATA_SYNC")
            else:
                exit_code = 1
                if updater_error_detail:
                    print(f"[-] Error: Garena Update reported a failure ({updater_error_detail}).")
                elif updater_exited:
                    print(
                        f"[-] Error: gxxupdate.exe exited prematurely (code={proc.returncode}) "
                        "before completion screen appeared."
                    )
                else:
                    print("[-] Error: Update timed out before completion screen appeared.")
                if not clicked:
                    print("[!] The 'Update app selected' button never registered a click.")
                # Capture screenshot BEFORE terminating gxxupdate.exe so the UI state is visible
                save_debug_screenshot("last_error.png")
                terminate_updater(proc)
                if updater_error_detail:
                    report_to_nas("STATUS=ERROR_UPDATER_FAILED")
                elif not clicked:
                    report_to_nas("STATUS=ERROR_CLICK_FAILED")
                elif updater_exited:
                    report_to_nas("STATUS=ERROR_UPDATER_EXITED")
                else:
                    report_to_nas("STATUS=ERROR_TIMEOUT")

        else:
            exit_code = 1
            if exited_early and proc is not None:
                print(f"[-] Error: gxxupdate.exe exited prematurely (code={proc.returncode}) during UI detection.")
            else:
                print(
                    f"[-] Error: Could not recognize Garena Update UI within {UI_DETECT_TIMEOUT}s."
                )
            save_debug_screenshot("last_unknown.png")
            terminate_updater(proc)
            report_to_nas("STATUS=ERROR_UI_NOT_FOUND")

    except Exception as exc:
        exit_code = 1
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
                    try:
                        subprocess.run(
                            ["shutdown", "/s", "/t", "2", "/f"],
                            timeout=15,
                            shell=False,
                        )
                    except (OSError, subprocess.SubprocessError) as exc:
                        print(f"[!] Warning: Windows shutdown command failed ({exc}).")
                except KeyboardInterrupt:
                    print("\n[*] Auto-shutdown canceled for manual VM maintenance.")
        finally:
            _stop_serial_logging(serial_writer, orig_stdout, orig_stderr)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
