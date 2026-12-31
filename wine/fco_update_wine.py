#!/usr/bin/env python3
"""Automated & Interactive Garena FC Online Runner for Linux Wine / Proton.

Replaces the Windows VM (tiny10) dependency with a headless X11 (`Xvfb` +
`openbox`) + Wine/Proton (`umu-run` or system `wine`) runner that operates
directly on the mounted `lv_game_master` volume (`/mnt/game_master` -> `E:`).

Capabilities:
  - `--mode update` (default): Launches `gxxupdate.exe` unattended, detects UI
    state via `tesseract` OCR (with optional OpenCV PNG template fallback),
    clicks "Update app selected", verifies UI reaction, syncs
    `ProgramData/Garena` back to `<game-mount>/_garena_pdata` via `rsync`,
    shuts down `wineserver` cleanly so `/mnt/game_master` unmounts without
    `EBUSY`, and exits 0 (no update), 20 (updated), or 1 (error).
  - `--mode setup`: Starts an interactive virtual desktop (`x11vnc` + optional
    `noVNC`/`websockify`) so the user can connect from their PC to install
    Garena (if missing), log in, and select/install FC Online on `E:\\`.
  - `--mode import` / `--mode export`: Syncs `_garena_pdata` + registry keys
    between `<game-mount>/_garena_pdata` and the Wine prefix.
  - Observability: Streams status logs, updates a live JPEG frame preview for
    Cockpit, exposes loopback VNC/noVNC, and records fragmented `.mp4` video
    with `ffmpeg` (playable while recording or after interruption).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import glob
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

# Avoid writing root-owned __pycache__/*.pyc if invoked with elevated privileges
if os.geteuid() == 0:
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

try:
    import nas_common as nc
except ImportError:  # pragma: no cover - standalone copy fallback
    nc = None  # type: ignore[assignment]

# ==============================================================================
# Constants & Defaults
# ==============================================================================

GARENA_REL_DIR = Path("drive_c") / "Program Files (x86)" / "Garena" / "Garena"
GARENA_PDATA_REL = Path("drive_c") / "ProgramData" / "Garena"
GARENA_LOG_REL = GARENA_PDATA_REL / "gxx" / "log"
GAME_PDATA_DIR_NAME = "_garena_pdata"
REG_EXPORT_FILENAME = "_garena_reg.reg"
APP_BACKUP_DIR_NAME = "_garena_app"
INSTALLER_SUBDIR_NAME = "_garena_installer"

# Garena 2.0.1909.2618's libs\FSFileSytem.dll hardcodes libtorrent's
# session_settings.max_metadata_size to 100 MiB (0x06400000), while FC Online VN's
# live CDN patch-pool metadata exceeds 132 MiB and aborts with EFBIG ("File too large").
# Raising the signed int32 cap to 512 MiB fixes both HTTP /metadata=1 and ut_metadata.
GARENA_METADATA_LIMIT_BYTES = 512 * 1024 * 1024
_FSFILESYSTEM_PATCH_PREFIX = (
    b"\xc7\x84\x24\x18\x01\x00\x00\x10\x27\x00\x00"  # mov dword ptr [esp+0x118], 10000
    b"\xc7\x84\x24\x1c\x01\x00\x00"                  # mov dword ptr [esp+0x11c], <max_metadata_size>
)
_FSFILESYSTEM_PATCH_SUFFIX = b"\x83\xfe\x02\x75\x14"  # cmp esi, 2; jne +0x14

GARENA_REGION = "VN"
GAME_API_URL = "https://game.garena.com/api/"
UPDATER_WINDOW_TITLE = "Garena Update"
ERROR_UI_CONFIRM_POLLS = 2
CLOSE_EXIT_WAIT_SECONDS = 4.0

DEFAULT_DISPLAY_NUM = 99
SCREEN_WIDTH = 1280
SCREEN_HEIGHT = 720
SCREEN_DEPTH = 24

DEFAULT_VNC_PORT = 5999
DEFAULT_NOVNC_PORT = 6080
DEFAULT_VNC_BIND = "127.0.0.1"
DEFAULT_VIDEO_KEEP = 5
DEFAULT_VIDEO_FPS = 5

INTERNET_TIMEOUT = 60
UI_DETECT_TIMEOUT = 45
UPDATE_TIMEOUT = 5400
CHANGED_EXIT_CODE = 20
IMAGE_CONFIDENCE = 0.80

CLICK_ATTEMPTS = 3
CLICK_SETTLE_SECONDS = 2.0
CLICK_RETRY_INTERVAL = 60.0
HOVER_SETTLE_SECONDS = 0.6
TITLE_BAR_CLICK_OFFSET = 12
MOUSE_PRESS_SECONDS = 0.10

BUTTON_BAR_HEIGHT_RATIO = 0.14
BUTTON_BAR_MIN_HEIGHT = 28
BUTTON_BAR_MAX_HEIGHT = 96

VERIFY_REGION_LEFT_RATIO = 0.40
VERIFY_REGION_TOP_RATIO = 0.35
VERIFY_REGION_BORDER_INSET = 4
VERIFY_PIXEL_DIFF_THRESHOLD = 12
VERIFY_MIN_CHANGED_PIXELS = 24
WINDOW_MOVE_TOLERANCE_PX = 4

DEFAULT_RUNTIME_DIR = Path("/run/nas-game-updater")
DEFAULT_STATUS_LOG = DEFAULT_RUNTIME_DIR / "fco_wine_status.log"
FALLBACK_STATUS_LOG = Path("/tmp/fco_wine_status.log")
DEFAULT_LIVE_FRAME_PATH = DEFAULT_RUNTIME_DIR / "fco_live.jpg"
FALLBACK_LIVE_FRAME_PATH = Path("/tmp/fco_wine_live.jpg")
DEFAULT_SESSION_FILE = DEFAULT_RUNTIME_DIR / "fco_wine_session.json"
FALLBACK_SESSION_FILE = Path("/tmp/fco_wine_session.json")
NOVNC_WEB_DIRS = (
    Path("/usr/share/novnc"),
    Path("/usr/share/webapps/novnc"),
)

GARENA_REG_KEYS = (
    r"HKLM\Software\WOW6432Node\Garena",
    r"HKLM\Software\Garena",
    r"HKCU\Software\Garena",
)

REQUIRED_TEMPLATES = (
    "no_update.png",
    "btn_update.png",
    "msg_congrats.png",
)


def _env(key: str, default: str = "") -> str:
    if nc is not None:
        return nc.resolve_env_value(key, default)
    return os.environ.get(key, default).strip() or default


def _env_bool(key: str, default: bool) -> bool:
    raw = _env(key, "")
    if not raw:
        return default
    if nc is not None:
        try:
            return nc.parse_bool_flag(raw, default=default, name=key)
        except ValueError:
            return default
    return raw.lower() in {"1", "true", "yes", "on", "enable", "enabled"}


def _env_int(key: str, default: int) -> int:
    raw = _env(key, "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def default_wine_prefix() -> Path:
    raw = _env("FCO_WINE_PREFIX", "")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".local" / "share" / "nas-game-updater" / "fco-wine"


def default_recordings_dir() -> Path:
    raw = _env("FCO_WINE_VIDEO_DIR", "")
    if raw:
        return Path(raw).expanduser()
    return SCRIPT_DIR / "recordings"


def _resolve_writable_runtime_path(primary: Path, fallback: Path) -> Path:
    for candidate in (primary, fallback):
        if candidate.is_symlink():
            continue
        parent = candidate.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
            if os.access(parent, os.W_OK):
                return candidate
        except OSError:
            continue
    return fallback


# ==============================================================================
# Logging (stdout + optional live status file for Cockpit)
# ==============================================================================


class _StatusLogger:
    """Line-buffered logger writing to stdout, optional live status file, and optional archived log."""

    def __init__(
        self,
        status_path: Path | None = None,
        archive_dir: Path | None = None,
        archive_prefix: str = "fco-wine",
        archive_keep: int = 30,
    ) -> None:
        self.status_path = status_path
        self.archive_dir = archive_dir
        self.archive_prefix = archive_prefix or "fco-wine"
        self.archive_keep = archive_keep
        self._fp = None
        self._archive_fp = None
        self._lock = threading.Lock()

    def open(self) -> None:
        if self.status_path is not None and not self.status_path.is_symlink():
            try:
                self.status_path.parent.mkdir(parents=True, exist_ok=True)
                flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_TRUNC
                    | getattr(os, "O_NOFOLLOW", 0)
                )
                fd = os.open(str(self.status_path), flags, 0o644)
                os.fchmod(fd, 0o644)
                self._fp = os.fdopen(fd, "w", encoding="utf-8", buffering=1)
            except OSError:
                self._fp = None
        if self.archive_dir is not None and not self.archive_dir.is_symlink():
            try:
                self.archive_dir.mkdir(parents=True, exist_ok=True)
                stamp = time.strftime("%Y-%m-%d-%H%M%S")
                arch_path = self.archive_dir / f"{self.archive_prefix}-{stamp}.log"
                if not arch_path.is_symlink():
                    flags = (
                        os.O_WRONLY
                        | os.O_CREAT
                        | os.O_APPEND
                        | getattr(os, "O_NOFOLLOW", 0)
                    )
                    afd = os.open(str(arch_path), flags, 0o644)
                    os.fchmod(afd, 0o644)
                    self._archive_fp = os.fdopen(afd, "a", encoding="utf-8", buffering=1)
                    if self.archive_keep > 0:
                        logs = sorted(self.archive_dir.glob(f"{self.archive_prefix}-*.log"))
                        for old in logs[: max(0, len(logs) - self.archive_keep)]:
                            if not old.is_symlink():
                                old.unlink(missing_ok=True)
            except OSError:
                self._archive_fp = None

    def log(self, text: str) -> None:
        with self._lock:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            for line in str(text).splitlines() or [""]:
                print(line, flush=True)
                for fp in (self._fp, self._archive_fp):
                    if fp is not None:
                        try:
                            fp.write(f"[{stamp}] {line}\n")
                            fp.flush()
                        except OSError:
                            pass

    def close(self) -> None:
        with self._lock:
            for attr in ("_fp", "_archive_fp"):
                fp = getattr(self, attr)
                if fp is not None:
                    try:
                        fp.close()
                    except OSError:
                        pass
                    setattr(self, attr, None)


# ==============================================================================
# Atomic File Helpers (Session Metadata & Live Preview JPEG)
# ==============================================================================


def _atomic_write_bytes(path: Path, data: bytes, mode: int = 0o644) -> bool:
    if path.is_symlink():
        return False
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as fp:
            os.fchmod(fp.fileno(), mode)
            fp.write(data)
            fp.flush()
        os.replace(tmp_path, path)
        tmp_path = None
        return True
    except OSError:
        return False
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> bool:
    raw = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    return _atomic_write_bytes(path, raw, mode=0o644)


# ==============================================================================
# Wine / Proton Runtime & Prefix Helpers
# ==============================================================================


@dataclass
class WineRuntime:
    kind: str  # "umu" | "wine"
    executable: str
    proton_path: str = ""
    wineserver_bin: str = ""

    def build_env(self, prefix_root: Path, winepath: str = "", display: str = "") -> dict[str, str]:
        env = os.environ.copy()
        env["WINEPREFIX"] = str(prefix_root)
        env.setdefault("WINEDEBUG", "fixme-all,err+all")
        if display:
            env["DISPLAY"] = display
            # Headless Xvfb uses unauthenticated TCP-disabled X11 sockets; strip inherited host display auth/Wayland.
            env.pop("WAYLAND_DISPLAY", None)
            env.pop("XAUTHORITY", None)
        if winepath:
            env["WINEPATH"] = winepath
        if self.kind == "umu":
            # UMU-Proton 11 protonfixes crashes with IndexError if GAMEID lacks '-' (e.g. "0").
            gid = (env.get("GAMEID") or "").strip()
            if not gid or gid == "0" or "-" not in gid:
                env["GAMEID"] = "umu-0"
            else:
                env["GAMEID"] = gid
            env.setdefault("PROTONFIXES_DISABLE", "1")
            if display:
                # Xvfb has no GPU Vulkan DRI3 device; use WineD3D (Mesa/OpenGL) by default.
                env.setdefault("PROTON_USE_WINED3D", "1")
            if self.proton_path:
                env["PROTONPATH"] = self.proton_path
        return env

    def build_command(self, exe_or_tool: str, *args: str) -> list[str]:
        return [self.executable, exe_or_tool, *args]

    def build_tool_command(
        self,
        tool_name: str,
        *args: str,
        prefix_root: Path | None = None,
    ) -> list[str]:
        """Build command for a built-in Wine utility (`reg`, `regedit`, `wineboot`, `winefile`)."""
        if self.kind != "umu":
            return [self.executable, tool_name, *args]
        exe_name = tool_name if tool_name.lower().endswith(".exe") else f"{tool_name}.exe"
        candidates: list[Path] = []
        if prefix_root is not None:
            candidates.extend(
                [
                    prefix_root / "drive_c" / "windows" / "system32" / exe_name,
                    prefix_root / "drive_c" / "windows" / exe_name,
                ]
            )
        pdir = Path(self.proton_path) if self.proton_path and Path(self.proton_path).is_dir() else None
        if pdir is not None:
            candidates.extend(
                [
                    pdir / "files" / "share" / "default_pfx" / "drive_c" / "windows" / "system32" / exe_name,
                    pdir / "files" / "share" / "default_pfx" / "drive_c" / "windows" / exe_name,
                    pdir / "files" / "lib" / "wine" / "x86_64-windows" / exe_name,
                    pdir / "files" / "lib" / "wine" / "i386-windows" / exe_name,
                ]
            )
        for cand in candidates:
            if cand.is_file():
                return [self.executable, str(cand), *args]
        return [self.executable, exe_name, *args]


def resolve_prefix_root(prefix_base: Path) -> Path:
    """Resolve `WINEPREFIX` root (supports Heroic/Proton `pfx/drive_c` and flat `drive_c`)."""
    pfx_dir = prefix_base / "pfx"
    if (pfx_dir / "drive_c").is_dir() and not (prefix_base / "drive_c").is_dir():
        return pfx_dir
    return prefix_base


def ensure_drive_e(prefix_root: Path, game_mount: Path) -> Path:
    """Ensure `dosdevices/e:` inside `prefix_root` symlinks safely to `game_mount`."""
    if not game_mount.is_dir():
        raise FileNotFoundError(
            f"Game master mount directory does not exist: '{game_mount}'. "
            "Mount lv_game_master first (or pass --game-mount)."
        )
    dosdevices = prefix_root / "dosdevices"
    dosdevices.mkdir(parents=True, exist_ok=True)

    c_link = dosdevices / "c:"
    if not c_link.exists() and not c_link.is_symlink() and (prefix_root / "drive_c").is_dir():
        c_link.symlink_to("../drive_c")

    target = os.path.realpath(str(game_mount))
    e_link = dosdevices / "e:"
    if e_link.is_symlink():
        try:
            current = os.readlink(e_link)
        except OSError:
            current = ""
        if current == target:
            return e_link
        e_link.unlink()
    elif e_link.exists():
        if e_link.is_dir():
            try:
                next(e_link.iterdir())
                raise RuntimeError(
                    f"Refusing to replace non-empty directory '{e_link}' with drive E: symlink."
                )
            except StopIteration:
                e_link.rmdir()
        else:
            raise RuntimeError(
                f"Refusing to replace non-symlink entry '{e_link}' with drive E: symlink."
            )
    e_link.symlink_to(target)
    return e_link


def _find_umu_run(explicit: str = "") -> str:
    candidates: list[str] = []
    if explicit:
        candidates.append(os.path.expanduser(explicit))
    env_val = _env("FCO_UMU_BIN", "")
    if env_val:
        candidates.append(os.path.expanduser(env_val))
    which_val = shutil.which("umu-run")
    if which_val:
        candidates.append(which_val)
    home = Path.home()
    for p in (
        Path("/usr/local/bin/umu-run"),
        Path("/usr/bin/umu-run"),
        home / ".local" / "bin" / "umu-run",
        home / ".config" / "heroic" / "tools" / "runtimes" / "umu" / "umu-run",
    ):
        candidates.append(str(p))

    for cand in candidates:
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return cand
    return ""


def _proton_version_key(path: Path) -> tuple[list[int], str]:
    nums = [int(n) for n in re.findall(r"\d+", path.name)]
    return (nums, path.name)


def _find_proton_dir(explicit: str = "") -> str:
    for raw in (explicit, _env("FCO_PROTON_DIR", "")):
        if raw:
            p = Path(os.path.expanduser(raw))
            if p.is_dir():
                return str(p)
            # Symbolic PROTONPATH values accepted by umu-run (e.g. "GE-Proton", "UMU-Proton")
            if "/" not in raw and "\\" not in raw:
                return raw

    home = Path.home()
    search_roots = (
        home / ".local" / "share" / "nas-game-updater" / "proton",
        home / ".local" / "share" / "Steam" / "compatibilitytools.d",
        home / ".local" / "share" / "umu" / "compatibilitytools",
        Path("/usr/share/steam/compatibilitytools.d"),
    )
    found: list[Path] = []
    for root in search_roots:
        if not root.is_dir():
            continue
        try:
            for entry in root.iterdir():
                if entry.is_dir() and (
                    (entry / "proton").is_file() or (entry / "files" / "bin" / "wine").is_file()
                ):
                    found.append(entry)
        except OSError:
            continue
    if found:
        found.sort(key=_proton_version_key)
        return str(found[-1])

    # Default symbolic runtime for umu-run (auto-provisions UMU-Proton + SLR on first launch)
    return "UMU-Proton"


def _find_wineserver_for_proton(proton_path: str) -> str:
    explicit = _env("FCO_WINESERVER_BIN", "")
    if explicit and Path(explicit).is_file():
        return explicit

    if proton_path and Path(proton_path).is_dir():
        base = Path(proton_path)
        for sub in ("files/bin/wineserver", "dist/bin/wineserver", "bin/wineserver"):
            cand = base / sub
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)

    home = Path.home()
    for root in (
        home / ".local" / "share" / "umu" / "compatibilitytools",
        home / ".local" / "share" / "Steam" / "compatibilitytools.d",
        home / ".local" / "share" / "nas-game-updater" / "proton",
    ):
        if not root.is_dir():
            continue
        for cand in sorted(root.glob("*/files/bin/wineserver"), reverse=True):
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)

    return shutil.which("wineserver") or ""


def resolve_wine_runtime(
    runtime_pref: str = "",
    *,
    umu_bin: str = "",
    proton_dir: str = "",
    wine_bin: str = "",
) -> WineRuntime:
    """Resolve `umu-run` + Proton or system `wine`/`wine64` runtime."""
    pref = (runtime_pref or _env("FCO_WINE_RUNTIME", "auto")).strip().lower()
    if pref not in ("auto", "umu", "wine"):
        raise ValueError(f"Unsupported Wine runtime '{pref}'. Expected auto, umu, or wine.")

    if pref in ("auto", "umu"):
        umu = _find_umu_run(umu_bin)
        if umu:
            pdir = _find_proton_dir(proton_dir)
            ws = _find_wineserver_for_proton(pdir)
            return WineRuntime(kind="umu", executable=umu, proton_path=pdir, wineserver_bin=ws)
        if pref == "umu":
            raise FileNotFoundError(
                "umu-run was not found. Run 'sudo ./wine/install_wine_deps.sh' or pass --runtime wine."
            )

    wbin = ""
    for cand in (wine_bin, _env("FCO_WINE_BIN", ""), shutil.which("wine") or "", shutil.which("wine64") or ""):
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            wbin = cand
            break
    if not wbin:
        raise FileNotFoundError(
            "Neither 'umu-run' nor 'wine' was found. Run 'sudo ./wine/install_wine_deps.sh' first."
        )
    ws = _env("FCO_WINESERVER_BIN", "") or (shutil.which("wineserver") or "")
    return WineRuntime(kind="wine", executable=wbin, wineserver_bin=ws)


def _version_sort_key(exe_path: str | Path) -> tuple[list[int], str]:
    """Parse numeric version segments (e.g., 2.0.1909.2618) so newer builds sort last."""
    ver_str = Path(exe_path).parent.name
    parts = [int(p) if p.isdigit() else -1 for p in ver_str.split(".")]
    return (parts, ver_str)


def find_latest_gxxupdate(prefix_root: Path) -> Path | None:
    garena_root = prefix_root / GARENA_REL_DIR
    if not garena_root.is_dir():
        return None
    exes: list[Path] = []
    for cand in garena_root.glob("*/gxxupdate.exe"):
        if cand.is_file():
            exes.append(cand)
    if not exes:
        for cand in garena_root.glob("*/*"):
            if cand.is_file() and cand.name.lower() == "gxxupdate.exe":
                exes.append(cand)
    if not exes:
        return None
    exes.sort(key=_version_sort_key)
    return exes[-1]


def find_garena_exe(prefix_root: Path) -> Path | None:
    garena_root = prefix_root / GARENA_REL_DIR
    if not garena_root.is_dir():
        return None
    direct = garena_root / "Garena.exe"
    if direct.is_file():
        return direct
    for cand in garena_root.iterdir():
        if cand.is_file() and cand.name.lower() == "garena.exe":
            return cand
    for cand in sorted(garena_root.glob("*/*")):
        if cand.is_file() and cand.name.lower() == "garena.exe":
            return cand
    return None


def _linux_to_wine_c_path(path: Path, prefix_root: Path) -> str:
    drive_c = (prefix_root / "drive_c").resolve()
    rel = path.resolve().relative_to(drive_c)
    return "C:\\" + "\\".join(rel.parts)


def build_winepath(ver_dir: Path, prefix_root: Path) -> str:
    """Collect all DLL subdirectories under `ver_dir` as semicolon-separated Windows C:\\ paths."""
    dll_dirs: set[Path] = set()
    for dirpath, _dirnames, filenames in os.walk(ver_dir):
        if any(fn.lower().endswith(".dll") for fn in filenames):
            dll_dirs.add(Path(dirpath))
    dll_dirs.add(ver_dir)

    win_paths: list[str] = []
    for d in sorted(dll_dirs):
        try:
            win_paths.append(_linux_to_wine_c_path(d, prefix_root))
        except ValueError:
            win_paths.append(str(d))
    return ";".join(dict.fromkeys(win_paths))


def _update_pe_checksum(buf: bytearray) -> None:
    """Recompute PE OptionalHeader.CheckSum in-place if a valid PE header has a non-zero checksum."""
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
    checksum = (acc + len(buf)) & 0xFFFFFFFF
    struct.pack_into("<I", buf, checksum_off, checksum)


def _find_fsfilesystem_dll(ver_dir: Path) -> Path | None:
    libs_dir = ver_dir / "libs"
    if not libs_dir.is_dir():
        return None
    for name in ("FSFileSytem.dll", "FSFileSystem.dll"):
        cand = libs_dir / name
        if cand.is_file():
            return cand
    try:
        for cand in libs_dir.iterdir():
            if cand.is_file() and cand.name.lower() in ("fsfilesytem.dll", "fsfilesystem.dll"):
                return cand
    except OSError:
        return None
    return None


def ensure_fsfilesystem_metadata_limit(
    ver_dir: Path,
    *,
    min_limit_bytes: int = GARENA_METADATA_LIMIT_BYTES,
    logger: _StatusLogger | None = None,
) -> str:
    """Raise Garena's hardcoded 100 MiB libtorrent max_metadata_size in FSFileSytem.dll.

    Returns one of: 'patched', 'already_ok', 'not_found', 'skipped_symlink',
    'pattern_not_found', or 'write_failed'.
    """
    if min_limit_bytes <= 0 or min_limit_bytes >= 0x7FFFFFFF:
        raise ValueError(
            f"min_limit_bytes must be a positive signed 32-bit int (< 2 GiB), got {min_limit_bytes}"
        )

    dll_path = _find_fsfilesystem_dll(ver_dir)
    if dll_path is None:
        return "not_found"
    if dll_path.is_symlink():
        if logger:
            logger.log(f"[!] Refusing to patch symlinked DLL: {dll_path}")
        return "skipped_symlink"

    try:
        raw = dll_path.read_bytes()
    except OSError as exc:
        if logger:
            logger.log(f"[!] Could not read {dll_path.name} for metadata-limit check: {exc}")
        return "write_failed"

    prefix = _FSFILESYSTEM_PATCH_PREFIX
    suffix = _FSFILESYSTEM_PATCH_SUFFIX
    plen = len(prefix)
    slen = len(suffix)
    matches: list[int] = []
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
        if logger:
            logger.log(
                f"[*] {dll_path.name}: metadata-limit opcode signature matched {len(matches)} time(s); "
                "leaving DLL untouched."
            )
        return "pattern_not_found"

    imm_off = matches[0]
    current = struct.unpack_from("<I", raw, imm_off)[0]
    if current >= min_limit_bytes:
        return "already_ok"

    backup_path = dll_path.with_name(f"{dll_path.name}.orig")
    if not backup_path.exists() and not backup_path.is_symlink():
        if not _atomic_write_bytes(backup_path, raw, mode=0o644):
            if logger:
                logger.log(f"[!] Failed to write backup '{backup_path}'; leaving {dll_path.name} untouched.")
            return "write_failed"

    buf = bytearray(raw)
    struct.pack_into("<I", buf, imm_off, min_limit_bytes)
    _update_pe_checksum(buf)
    try:
        orig_mode = (dll_path.stat().st_mode & 0o777) or 0o644
    except OSError:
        orig_mode = 0o644
    if not _atomic_write_bytes(dll_path, bytes(buf), mode=orig_mode):
        if logger:
            logger.log(f"[!] Failed to write patched '{dll_path}'.")
        return "write_failed"

    if logger:
        logger.log(
            f"[*] Patched {dll_path.name} max_metadata_size: "
            f"{current // (1024 * 1024)} MiB -> {min_limit_bytes // (1024 * 1024)} MiB "
            f"(backup: {backup_path.name})."
        )
    return "patched"


def _snapshot_garena_log_offsets(prefix_root: Path) -> dict[str, int]:
    """Record current byte offsets of Garena's updater/downloader logs before launch."""
    log_dir = prefix_root / GARENA_LOG_REL
    offsets: dict[str, int] = {}
    for name in ("gxxupdate.exe.log", "gxxsvc.exe.log", "torrent_common.log"):
        path = log_dir / name
        try:
            offsets[name] = path.stat().st_size if path.is_file() and not path.is_symlink() else 0
        except OSError:
            offsets[name] = 0
    return offsets


def _read_new_log_text(path: Path, start_offset: int, *, max_bytes: int = 262144) -> str:
    if not path.is_file() or path.is_symlink():
        return ""
    try:
        size = path.stat().st_size
        offset = start_offset if 0 <= start_offset <= size else 0
        if size - offset > max_bytes:
            offset = size - max_bytes
        if size <= offset:
            return ""
        with path.open("rb") as fp:
            fp.seek(offset)
            data = fp.read(max_bytes)
        return data.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _detect_garena_log_error(prefix_root: Path, log_offsets: dict[str, int]) -> str | None:
    """Inspect newly appended Garena updater logs for fatal install_failed errors."""
    log_dir = prefix_root / GARENA_LOG_REL
    upd_text = _read_new_log_text(
        log_dir / "gxxupdate.exe.log", log_offsets.get("gxxupdate.exe.log", 0)
    )
    if not upd_text:
        return None
    matches = re.findall(r"GxxAppUpdate\s+install_failed\|([^\r\n]+)", upd_text)
    if not matches:
        return None

    detail_parts = [f"install_failed ({matches[-1].strip()})"]

    svc_text = _read_new_log_text(
        log_dir / "gxxsvc.exe.log", log_offsets.get("gxxsvc.exe.log", 0)
    )
    if svc_text:
        job_matches = re.findall(r"GasPipeClient\s+job_error\|([^\r\n]+)", svc_text)
        if job_matches:
            detail_parts.append(f"job_error ({job_matches[-1].strip()})")

    tor_text = _read_new_log_text(
        log_dir / "torrent_common.log", log_offsets.get("torrent_common.log", 0)
    )
    if tor_text and "File too large" in tor_text:
        detail_parts.append("HTTP metadata 'File too large' (>max_metadata_size)")

    return "; ".join(detail_parts)


def stop_wineserver(
    runtime: WineRuntime,
    prefix_root: Path,
    logger: _StatusLogger | None = None,
) -> None:
    """Terminate all Wine processes in `prefix_root` and wait for wineserver exit."""
    ws = runtime.wineserver_bin or _find_wineserver_for_proton(runtime.proton_path)
    env = runtime.build_env(prefix_root)
    if ws and Path(ws).is_file():
        need_force_kill = False
        ws_usable = True
        for args in (["-k"], ["-w"]):
            try:
                subprocess.run(
                    [ws, *args],
                    env=env,
                    capture_output=True,
                    timeout=15,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                need_force_kill = True
                break
            except OSError as exc:
                ws_usable = False
                if logger:
                    logger.log(f"[!] wineserver {args[0]} warning: {exc}; trying wineboot fallback")
                break

        if need_force_kill:
            if logger:
                logger.log("[!] wineserver did not exit cleanly; escalating to wineserver -k9...")
            for args, tout in ((["-k9"], 10), (["-w"], 5)):
                try:
                    subprocess.run(
                        [ws, *args],
                        env=env,
                        capture_output=True,
                        timeout=tout,
                        check=False,
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    if logger:
                        logger.log(f"[!] wineserver {args[0]} warning: {exc}")
        if ws_usable:
            return

    # Fallback when wineserver path isn't known (e.g. UMU-Proton cached in non-standard location)
    try:
        subprocess.run(
            runtime.build_tool_command("wineboot", "-k", prefix_root=prefix_root),
            env=env,
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        if logger:
            logger.log(f"[!] Fallback wineboot -k warning: {exc}")


# ==============================================================================
# Garena Metadata Sync & Prefix Seeding (E:\_garena_pdata <-> C:\ProgramData\Garena)
# ==============================================================================


def _dir_has_entries(path: Path) -> bool:
    if not path.is_dir():
        return False
    try:
        with os.scandir(path) as it:
            return any(True for _ in it)
    except OSError:
        return False


def _mirror_dir(
    src: Path,
    dst: Path,
    *,
    delete: bool = False,
    excludes: tuple[str, ...] = (),
    logger: _StatusLogger | None = None,
) -> bool:
    dst.mkdir(parents=True, exist_ok=True)
    rsync_bin = shutil.which("rsync")
    if rsync_bin:
        cmd = [
            rsync_bin,
            "-rlt",
            "--no-perms",
            "--no-owner",
            "--no-group",
            "--modify-window=2",
        ]
        if delete:
            cmd.append("--delete")
        for exc in excludes:
            cmd.extend(["--exclude", exc])
        cmd.extend([f"{src}/", f"{dst}/"])
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=600,
                check=False,
            )
        except subprocess.TimeoutExpired:
            if logger:
                logger.log("[!] rsync timed out after 600s.")
            return False
        if res.returncode != 0:
            if logger:
                err = (res.stderr or res.stdout).strip()
                logger.log(f"[!] rsync exited with code {res.returncode}: {err}")
            return False
        return True

    # Pure-Python fallback when rsync is not installed
    exclude_set = set(excludes)
    for root, dirs, files in os.walk(src):
        rel_root = Path(root).relative_to(src)
        dirs[:] = [d for d in dirs if d not in exclude_set]
        target_root = dst / rel_root
        target_root.mkdir(parents=True, exist_ok=True)
        for fn in files:
            if fn in exclude_set:
                continue
            shutil.copy2(Path(root) / fn, target_root / fn)

    if delete:
        src_files = {
            p.relative_to(src)
            for p in src.rglob("*")
            if not any(part in exclude_set for part in p.relative_to(src).parts)
        }
        for existing in sorted(dst.rglob("*"), reverse=True):
            rel = existing.relative_to(dst)
            if any(part in exclude_set for part in rel.parts):
                continue
            if rel not in src_files:
                if existing.is_dir() and not existing.is_symlink():
                    try:
                        existing.rmdir()
                    except OSError:
                        pass
                else:
                    existing.unlink(missing_ok=True)
    return True


def sync_pdata_to_master(
    prefix_root: Path,
    game_mount: Path,
    logger: _StatusLogger | None = None,
) -> bool:
    """Mirror `drive_c/ProgramData/Garena` -> `<game_mount>/_garena_pdata`."""
    if not game_mount.is_dir():
        if logger:
            logger.log(f"[!] Warning: Game mount '{game_mount}' does not exist. Skipping ProgramData sync.")
        return False
    src = prefix_root / GARENA_PDATA_REL
    if not src.is_dir():
        if logger:
            logger.log(f"[!] Warning: Source metadata folder '{src}' does not exist. Skipping ProgramData sync.")
        return False
    if not _dir_has_entries(src):
        if logger:
            logger.log(
                f"[!] Warning: Source metadata folder '{src}' is empty. "
                "Skipping mirror sync to avoid wiping master metadata."
            )
        return False

    dst = game_mount / GAME_PDATA_DIR_NAME
    if logger:
        logger.log(f"[*] Syncing Garena metadata '{src}' -> '{dst}'...")
    ok = _mirror_dir(
        src,
        dst,
        delete=True,
        excludes=(REG_EXPORT_FILENAME, APP_BACKUP_DIR_NAME),
        logger=logger,
    )
    if logger:
        if ok:
            logger.log("[+] Garena metadata synchronized successfully.")
        else:
            logger.log("[!] Warning: Garena metadata sync reported errors.")
    return ok


def _registry_tool_timeout(prefix_root: Path) -> int:
    """Allow extra time for first-run Wine/Proton prefix creation before registry calls."""
    return 30 if (prefix_root / "system.reg").is_file() else 120


def export_garena_registry(
    runtime: WineRuntime,
    prefix_root: Path,
    out_reg_path: Path,
    *,
    display: str = "",
    logger: _StatusLogger | None = None,
) -> bool:
    """Export Garena Windows registry keys from the Wine prefix into `out_reg_path`."""
    env = runtime.build_env(prefix_root, display=display)
    chunks: list[str] = ["Windows Registry Editor Version 5.00\r\n\r\n"]
    exported_any = False
    reg_timeout = _registry_tool_timeout(prefix_root)

    with tempfile.TemporaryDirectory(prefix="fco-reg-exp-") as tmpdir:
        for idx, reg_key in enumerate(GARENA_REG_KEYS):
            tmp_file = Path(tmpdir) / f"part{idx}.reg"
            # Z:\ maps to Linux / inside Wine
            wine_tmp = "Z:" + str(tmp_file).replace("/", "\\")
            try:
                res = subprocess.run(
                    runtime.build_tool_command(
                        "reg", "export", reg_key, wine_tmp, "/y", prefix_root=prefix_root
                    ),
                    env=env,
                    capture_output=True,
                    timeout=reg_timeout,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                if logger:
                    logger.log(f"[!] Warning: reg export '{reg_key}' failed/timed out ({exc}).")
                continue
            if res.returncode == 0 and tmp_file.is_file():
                raw = tmp_file.read_bytes()
                if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                    text = raw.decode("utf-16", errors="replace")
                else:
                    text = raw.decode("utf-8-sig", errors="replace")
                lines = text.splitlines()
                body = "\r\n".join(
                    ln for ln in lines
                    if not ln.startswith("Windows Registry Editor")
                ).strip()
                if body:
                    chunks.append(body + "\r\n\r\n")
                    exported_any = True

    if not exported_any:
        return False

    reg_bytes = b"\xff\xfe" + "".join(chunks).encode("utf-16-le")
    ok = _atomic_write_bytes(out_reg_path, reg_bytes, mode=0o644)
    if ok and logger:
        logger.log(f"[+] Exported Garena registry backup to '{out_reg_path}'.")
    return ok


def import_from_master(
    runtime: WineRuntime,
    prefix_root: Path,
    game_mount: Path,
    *,
    display: str = "",
    logger: _StatusLogger | None = None,
) -> bool:
    """Seed Wine prefix `ProgramData/Garena` (and optional reg/app) from `<game_mount>/_garena_pdata`."""
    master_pdata = game_mount / GAME_PDATA_DIR_NAME
    if not _dir_has_entries(master_pdata):
        if logger:
            logger.log(f"[!] No metadata found at '{master_pdata}' to import.")
        return False

    ensure_drive_e(prefix_root, game_mount)
    dst_pdata = prefix_root / GARENA_PDATA_REL
    if logger:
        logger.log(f"[*] Importing Garena metadata '{master_pdata}' -> '{dst_pdata}'...")
    ok = _mirror_dir(
        master_pdata,
        dst_pdata,
        delete=False,
        excludes=(REG_EXPORT_FILENAME, APP_BACKUP_DIR_NAME),
        logger=logger,
    )

    app_backup = master_pdata / APP_BACKUP_DIR_NAME
    dst_app = prefix_root / GARENA_REL_DIR
    if _dir_has_entries(app_backup) and not find_garena_exe(prefix_root):
        if logger:
            logger.log(f"[*] Restoring Garena launcher files '{app_backup}' -> '{dst_app}'...")
        _mirror_dir(app_backup, dst_app, delete=False, logger=logger)

    reg_file = master_pdata / REG_EXPORT_FILENAME
    if reg_file.is_file():
        wine_reg = "Z:" + str(reg_file.resolve()).replace("/", "\\")
        env = runtime.build_env(prefix_root, display=display)
        reg_timeout = _registry_tool_timeout(prefix_root)
        if logger:
            logger.log(f"[*] Importing Garena registry entries from '{reg_file}'...")
        try:
            subprocess.run(
                runtime.build_tool_command("regedit", "/S", wine_reg, prefix_root=prefix_root),
                env=env,
                capture_output=True,
                timeout=reg_timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            if logger:
                logger.log(f"[!] Warning: Registry import from '{reg_file}' failed/timed out ({exc}).")
            return False
    return ok


# ==============================================================================
# Virtual X11 Display + VNC / noVNC + ffmpeg Video Recording
# ==============================================================================


def find_free_x_display(preferred: int = DEFAULT_DISPLAY_NUM) -> str:
    """Return an unused X11 display string (e.g. ':99')."""
    start = max(10, int(preferred))
    for num in range(start, start + 30):
        lock_file = Path(f"/tmp/.X{num}-lock")
        sock_file = Path(f"/tmp/.X11-unix/X{num}")
        if not lock_file.exists() and not sock_file.exists():
            return f":{num}"
    return f":{start}"


def _find_novnc_web_dir() -> Path | None:
    for cand in NOVNC_WEB_DIRS:
        if cand.is_dir() and (cand / "vnc.html").is_file():
            return cand
    return None


def prune_old_recordings(video_dir: Path, keep: int) -> None:
    if keep <= 0 or not video_dir.is_dir():
        return
    try:
        files = sorted(
            (p for p in video_dir.glob("fco-*.mp4") if p.is_file() and not p.is_symlink()),
            key=lambda p: (p.stat().st_mtime, p.name),
            reverse=True,
        )
        for old in files[keep:]:
            old.unlink(missing_ok=True)
    except OSError:
        pass


def _stop_subprocess(proc: subprocess.Popen | None, *, sigint_first: bool = False) -> None:
    if proc is None:
        return
    if proc.poll() is not None:
        return
    try:
        if sigint_first:
            if proc.stdin is not None:
                try:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
                except OSError:
                    pass
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=6)
                return
            except subprocess.TimeoutExpired:
                pass
        proc.terminate()
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
    except OSError:
        pass


class VirtualDisplaySession:
    """Manages Xvfb, openbox, optional x11vnc/websockify, and ffmpeg x11grab recording."""

    def __init__(
        self,
        *,
        preferred_display: int = DEFAULT_DISPLAY_NUM,
        width: int = SCREEN_WIDTH,
        height: int = SCREEN_HEIGHT,
        vnc_port: int = DEFAULT_VNC_PORT,
        vnc_bind: str = DEFAULT_VNC_BIND,
        vnc_viewonly: bool = True,
        novnc_port: int = DEFAULT_NOVNC_PORT,
        record_video: bool = True,
        video_dir: Path | None = None,
        video_keep: int = DEFAULT_VIDEO_KEEP,
        video_fps: int = DEFAULT_VIDEO_FPS,
        live_frame_path: Path | None = None,
        session_file: Path | None = None,
        mode: str = "update",
        logger: _StatusLogger | None = None,
    ) -> None:
        self.preferred_display = preferred_display
        self.width = width
        self.height = height
        self.vnc_port = vnc_port
        self.vnc_bind = vnc_bind or DEFAULT_VNC_BIND
        self.vnc_viewonly = vnc_viewonly
        self.novnc_port = novnc_port
        self.record_video = record_video
        self.video_dir = video_dir or default_recordings_dir()
        self.video_keep = video_keep
        self.video_fps = video_fps
        self.live_frame_path = live_frame_path
        self.session_file = session_file
        self.mode = mode
        self.logger = logger

        self.display = ""
        self.video_path: Path | None = None
        self.vnc_active_port: int | None = None
        self.novnc_active_port: int | None = None
        self.vnc_password: str = ""
        self._vnc_passwd_file: Path | None = None
        self._xvfb_proc: subprocess.Popen | None = None
        self._wm_proc: subprocess.Popen | None = None
        self._vnc_proc: subprocess.Popen | None = None
        self._novnc_proc: subprocess.Popen | None = None
        self._ffmpeg_proc: subprocess.Popen | None = None
        self._started_at: float = 0.0

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger.log(msg)
        else:
            print(msg, flush=True)

    def __enter__(self) -> VirtualDisplaySession:
        xvfb_bin = shutil.which("Xvfb")
        if not xvfb_bin:
            raise RuntimeError(
                "'Xvfb' is not installed. Run 'sudo ./wine/install_wine_deps.sh' first."
            )

        self.display = find_free_x_display(self.preferred_display)
        disp_num = self.display.lstrip(":")
        self._started_at = time.time()

        self._log(
            f"[*] Starting virtual display {self.display} ({self.width}x{self.height}x{SCREEN_DEPTH})..."
        )
        self._xvfb_proc = subprocess.Popen(
            [
                xvfb_bin,
                self.display,
                "-screen",
                "0",
                f"{self.width}x{self.height}x{SCREEN_DEPTH}",
                "-nolisten",
                "tcp",
                "-ac",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            sock_path = Path(f"/tmp/.X11-unix/X{disp_num}")
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if self._xvfb_proc.poll() is not None:
                    raise RuntimeError(
                        f"Xvfb failed to start on display {self.display} (exit={self._xvfb_proc.returncode})."
                    )
                if sock_path.exists():
                    break
                time.sleep(0.1)
            if not sock_path.exists():
                raise RuntimeError(f"Timed out waiting for X11 socket {sock_path}.")

            x_env = os.environ.copy()
            x_env["DISPLAY"] = self.display

            openbox_bin = shutil.which("openbox")
            if openbox_bin:
                self._wm_proc = subprocess.Popen(
                    [openbox_bin],
                    env=x_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                time.sleep(0.3)

            self._start_vnc_and_novnc(x_env)
            self._start_recording(x_env)
            self._write_session_state(active=True)
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def _start_vnc_and_novnc(self, x_env: dict[str, str]) -> None:
        if self.vnc_port <= 0:
            return
        x11vnc_bin = shutil.which("x11vnc")
        if not x11vnc_bin:
            self._log("[*] x11vnc not installed; VNC live viewing disabled.")
            return

        vnc_cmd = [
            x11vnc_bin,
            "-display",
            self.display,
            "-rfbport",
            str(self.vnc_port),
            "-forever",
            "-shared",
            "-quiet",
        ]
        if self.vnc_bind in ("127.0.0.1", "localhost", "::1"):
            vnc_cmd.extend(["-localhost", "-nopw"])
        else:
            # Classic VNC auth uses up to 8 characters; write to a 0600 temp file
            # and pass via -passwdfile so the secret never appears in process argv.
            self.vnc_password = secrets.token_urlsafe(6)[:8]
            pw_path: Path | None = None
            try:
                fd, pw_tmp = tempfile.mkstemp(prefix=".fco_vnc_pw_", dir="/tmp")
                pw_path = Path(pw_tmp)
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    os.chmod(pw_path, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as pw_fp:
                    pw_fp.write(f"{self.vnc_password}\n")
                self._vnc_passwd_file = pw_path
                vnc_cmd.extend(["-listen", self.vnc_bind, "-passwdfile", str(pw_path)])
            except OSError as exc:
                if pw_path is not None:
                    pw_path.unlink(missing_ok=True)
                self._log(
                    f"[!] Could not write VNC password file ({exc}); restricting x11vnc to localhost."
                )
                self.vnc_password = ""
                self.vnc_bind = "127.0.0.1"
                vnc_cmd.extend(["-localhost", "-nopw"])

        if self.vnc_viewonly:
            vnc_cmd.append("-viewonly")

        self._vnc_proc = subprocess.Popen(
            vnc_cmd,
            env=x_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.4)
        if self._vnc_proc.poll() is None:
            self.vnc_active_port = self.vnc_port
            mode_label = "view-only" if self.vnc_viewonly else "interactive"
            self._log(
                f"[*] VNC server ready ({mode_label}) on {self.vnc_bind}:{self.vnc_port}."
            )
            if self.vnc_bind in ("127.0.0.1", "localhost"):
                user = os.environ.get("USER") or "nasuser"
                host = socket.gethostname() or "nas-host"
                self._log(
                    f"[*] Connect from your PC: ssh -N -L {self.vnc_port}:127.0.0.1:{self.vnc_port} "
                    f"{user}@{host}  (then open VNC -> 127.0.0.1:{self.vnc_port})"
                )
            elif self.vnc_password:
                self._log(f"[*] VNC one-time password: {self.vnc_password}")
        else:
            self._log(f"[!] x11vnc exited early (port {self.vnc_port} may be busy).")
            self._vnc_proc = None

        if self.vnc_active_port and self.novnc_port > 0:
            ws_bin = shutil.which("websockify")
            novnc_dir = _find_novnc_web_dir()
            if ws_bin and novnc_dir:
                if self.vnc_bind in ("127.0.0.1", "localhost"):
                    listen_addr = f"127.0.0.1:{self.novnc_port}"
                elif self.vnc_bind == "::1":
                    listen_addr = f"[::1]:{self.novnc_port}"
                elif ":" in self.vnc_bind and not self.vnc_bind.startswith("["):
                    listen_addr = f"[{self.vnc_bind}]:{self.novnc_port}"
                else:
                    listen_addr = f"{self.vnc_bind}:{self.novnc_port}"

                if self.vnc_bind in ("0.0.0.0", "::", "", "127.0.0.1", "localhost"):
                    target_addr = f"127.0.0.1:{self.vnc_active_port}"
                elif self.vnc_bind == "::1":
                    target_addr = f"[::1]:{self.vnc_active_port}"
                elif ":" in self.vnc_bind and not self.vnc_bind.startswith("["):
                    target_addr = f"[{self.vnc_bind}]:{self.vnc_active_port}"
                else:
                    target_addr = f"{self.vnc_bind}:{self.vnc_active_port}"

                self._novnc_proc = subprocess.Popen(
                    [
                        ws_bin,
                        "--web",
                        str(novnc_dir),
                        listen_addr,
                        target_addr,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                time.sleep(0.3)
                if self._novnc_proc.poll() is None:
                    self.novnc_active_port = self.novnc_port
                    user = os.environ.get("USER") or "nasuser"
                    host = socket.gethostname() or "nas-host"
                    if self.vnc_bind in ("127.0.0.1", "localhost", "::1"):
                        self._log(
                            f"[*] Browser noVNC ready: ssh -N -L {self.novnc_port}:127.0.0.1:{self.novnc_port} "
                            f"{user}@{host}  -> http://127.0.0.1:{self.novnc_port}/vnc.html?autoconnect=1&resize=scale"
                        )
                    else:
                        self._log(
                            f"[*] Browser noVNC ready: http://{host}:{self.novnc_port}/vnc.html?autoconnect=1&resize=scale"
                        )
                else:
                    self._novnc_proc = None

    def _start_recording(self, x_env: dict[str, str]) -> None:
        if not self.record_video:
            return
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            self._log("[*] ffmpeg not installed; skipping video recording.")
            return
        try:
            self.video_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            out_path = self.video_dir / f"fco-{stamp}-{self.mode}.mp4"
            if out_path.is_symlink():
                return
            self._ffmpeg_proc = subprocess.Popen(
                [
                    ffmpeg_bin,
                    "-nostdin",
                    "-y",
                    "-f",
                    "x11grab",
                    "-framerate",
                    str(max(1, self.video_fps)),
                    "-video_size",
                    f"{self.width}x{self.height}",
                    "-i",
                    f"{self.display}.0",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-crf",
                    "28",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+frag_keyframe+empty_moov",
                    str(out_path),
                ],
                env=x_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(0.4)
            if self._ffmpeg_proc.poll() is None:
                self.video_path = out_path
                self._log(f"[*] Recording screen video to: {out_path}")
                prune_old_recordings(self.video_dir, self.video_keep)
            else:
                self._log("[!] ffmpeg video recorder failed to start; continuing without video.")
                self._ffmpeg_proc = None
                out_path.unlink(missing_ok=True)
        except OSError as exc:
            self._log(f"[!] Could not start video recording: {exc}")
            self._ffmpeg_proc = None

    def _write_session_state(self, *, active: bool) -> None:
        if not self.session_file:
            return
        payload: dict[str, Any] = {
            "active": active,
            "mode": self.mode,
            "pid": os.getpid(),
            "display": self.display,
            "width": self.width,
            "height": self.height,
            "vnc_port": self.vnc_active_port,
            "vnc_bind": self.vnc_bind,
            "vnc_viewonly": self.vnc_viewonly,
            "novnc_port": self.novnc_active_port,
            "live_frame_path": str(self.live_frame_path) if self.live_frame_path else "",
            "video_path": str(self.video_path) if self.video_path else "",
            "started_at": self._started_at,
            "updated_at": time.time(),
        }
        _atomic_write_json(self.session_file, payload)

    def publish_live_frame(self, image: Any) -> None:
        if not self.live_frame_path or image is None:
            return
        try:
            buf = io.BytesIO()
            rgb = image.convert("RGB")
            rgb.save(buf, format="JPEG", quality=75)
            _atomic_write_bytes(self.live_frame_path, buf.getvalue(), mode=0o644)
        except Exception:
            pass

    @staticmethod
    def _stop_proc(proc: subprocess.Popen | None, *, sigint_first: bool = False) -> None:
        _stop_subprocess(proc, sigint_first=sigint_first)

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            self._write_session_state(active=False)
        except OSError:
            pass
        self._stop_proc(self._ffmpeg_proc, sigint_first=True)
        self._ffmpeg_proc = None
        self._stop_proc(self._novnc_proc)
        self._novnc_proc = None
        self._stop_proc(self._vnc_proc)
        self._vnc_proc = None
        self._stop_proc(self._wm_proc)
        self._wm_proc = None
        self._stop_proc(self._xvfb_proc)
        self._xvfb_proc = None
        if self._vnc_passwd_file is not None:
            self._vnc_passwd_file.unlink(missing_ok=True)
            self._vnc_passwd_file = None


# ==============================================================================
# X11 Window Control, Capture, OCR & OpenCV Detection
# ==============================================================================


def _x_env(display: str) -> dict[str, str]:
    env = os.environ.copy()
    env["DISPLAY"] = display
    return env


def _run_xdotool(
    cmd: list[str],
    *,
    env: dict[str, str],
    timeout: float = 5.0,
    text: bool = False,
) -> subprocess.CompletedProcess | None:
    """Execute an `xdotool` command safely without allowing `TimeoutExpired` to crash the run."""
    try:
        return subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=text,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _find_updater_window(display: str, title: str = UPDATER_WINDOW_TITLE) -> tuple[str, tuple[int, int, int, int]] | tuple[None, None]:
    xdotool_bin = shutil.which("xdotool")
    if not xdotool_bin or not display:
        return None, None
    env = _x_env(display)
    res = _run_xdotool(
        [xdotool_bin, "search", "--onlyvisible", "--name", title],
        env=env,
        text=True,
    )
    if res is None or res.returncode != 0 or not res.stdout.strip():
        return None, None

    best_wid = None
    best_rect = None
    best_area = 0
    for wid in res.stdout.splitlines():
        wid = wid.strip()
        if not wid:
            continue
        geom = _run_xdotool(
            [xdotool_bin, "getwindowgeometry", "--shell", wid],
            env=env,
            text=True,
        )
        if geom is None or geom.returncode != 0:
            continue
        vals: dict[str, int] = {}
        for ln in geom.stdout.splitlines():
            if "=" in ln:
                k, v = ln.split("=", 1)
                try:
                    vals[k.strip()] = int(v.strip())
                except ValueError:
                    pass
        if {"X", "Y", "WIDTH", "HEIGHT"}.issubset(vals):
            x, y, w, h = vals["X"], vals["Y"], vals["WIDTH"], vals["HEIGHT"]
            area = w * h
            if w > 40 and h > 40 and area > best_area:
                best_area = area
                best_wid = wid
                best_rect = (x, y, x + w, y + h)
    return best_wid, best_rect


def _ensure_window_on_screen(
    display: str,
    wid: str | None,
    rect: tuple[int, int, int, int] | None,
    *,
    screen_width: int = SCREEN_WIDTH,
    screen_height: int = SCREEN_HEIGHT,
) -> bool:
    """Recenter `wid` inside the virtual screen if any edge of `rect` lies off-screen."""
    xdotool_bin = shutil.which("xdotool")
    if not xdotool_bin or not display or not wid or not rect:
        return False
    left, top, right, bottom = rect
    w, h = right - left, bottom - top
    if w <= 0 or h <= 0:
        return False
    if 0 <= left and 0 <= top and right <= screen_width and bottom <= screen_height:
        return False
    nx = max(0, (screen_width - w) // 2)
    ny = max(0, (screen_height - h) // 2)
    # Never pass `--sync` here: xdotool `--sync` hangs indefinitely if geometry already matches.
    _run_xdotool(
        [xdotool_bin, "windowmove", wid, str(nx), str(ny)],
        env=_x_env(display),
    )
    time.sleep(0.2)
    return True


def _activate_window(display: str, wid: str | None, rect: tuple[int, int, int, int] | None) -> None:
    """Raise and activate the Garena Update X11 window without clicking its custom title bar.

    Clicking Garena Update's frameless title bar (`HTCAPTION`) causes Wine (`winex11.drv`)
    to post `_NET_WM_MOVERESIZE` to Openbox; because `xdotool`'s synthetic `ButtonRelease`
    can fire before Openbox grabs the pointer, Openbox stays latched in window-move mode
    and the subsequent `mousemove` to the button drags the window off-screen.
    We also avoid `--sync` and raw `windowfocus`, which can block or conflict with Wine's
    `WM_TAKE_FOCUS` (`WM_HINTS.input = False`) focus model.
    """
    xdotool_bin = shutil.which("xdotool")
    if not xdotool_bin or not display:
        return
    env = _x_env(display)
    _ensure_window_on_screen(display, wid, rect)
    if wid:
        _run_xdotool([xdotool_bin, "windowraise", wid], env=env)
        _run_xdotool([xdotool_bin, "windowactivate", wid], env=env)
        time.sleep(0.2)


def capture_display_image(display: str, width: int = SCREEN_WIDTH, height: int = SCREEN_HEIGHT):
    """Capture the full X11 virtual screen as a Pillow Image (RGB)."""
    if not display:
        return None
    from PIL import Image

    # 1) mss (fastest)
    try:
        import mss  # type: ignore

        with mss.mss(display=display) as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            shot = sct.grab(mon)
            return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    except Exception:
        pass

    env = _x_env(display)

    # 2) ImageMagick `import`
    import_bin = shutil.which("import")
    if import_bin:
        try:
            res = subprocess.run(
                [import_bin, "-window", "root", "png:-"],
                env=env,
                capture_output=True,
                timeout=10,
                check=False,
            )
            if res.returncode == 0 and res.stdout:
                return Image.open(io.BytesIO(res.stdout)).convert("RGB")
        except (OSError, subprocess.TimeoutExpired):
            pass

    # 3) ffmpeg x11grab single frame (available whenever ffmpeg is installed)
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin:
        try:
            res = subprocess.run(
                [
                    ffmpeg_bin,
                    "-nostdin",
                    "-loglevel",
                    "error",
                    "-f",
                    "x11grab",
                    "-draw_mouse",
                    "0",
                    "-video_size",
                    f"{width}x{height}",
                    "-i",
                    f"{display}.0",
                    "-vframes",
                    "1",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "png",
                    "-",
                ],
                env=env,
                capture_output=True,
                timeout=10,
                check=False,
            )
            if res.returncode == 0 and res.stdout:
                return Image.open(io.BytesIO(res.stdout)).convert("RGB")
        except (OSError, subprocess.TimeoutExpired):
            pass

    # 4) scrot fallback
    scrot_bin = shutil.which("scrot")
    if scrot_bin:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as fp:
            tmp_png = Path(fp.name)
        try:
            res = subprocess.run(
                [scrot_bin, "-o", str(tmp_png)],
                env=env,
                capture_output=True,
                timeout=10,
                check=False,
            )
            if res.returncode == 0 and tmp_png.is_file():
                with Image.open(tmp_png) as img:
                    return img.convert("RGB")
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            tmp_png.unlink(missing_ok=True)

    return None


def _ocr_image_tsv(image) -> tuple[str, list[dict[str, Any]]]:
    """Run tesseract TSV OCR on a 2x grayscale-upscaled crop; returns (lower_text, word_boxes)."""
    tesseract_bin = shutil.which("tesseract")
    if not tesseract_bin or image is None:
        return "", []

    from PIL import ImageOps

    gray = ImageOps.grayscale(image)
    scaled = gray.resize((gray.width * 2, gray.height * 2))
    buf = io.BytesIO()
    scaled.save(buf, format="PNG")
    try:
        res = subprocess.run(
            [tesseract_bin, "stdin", "stdout", "--psm", "6", "tsv"],
            input=buf.getvalue(),
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "", []
    if res.returncode != 0 or not res.stdout:
        return "", []

    tsv_text = res.stdout.decode("utf-8", errors="replace")
    words: list[dict[str, Any]] = []
    tokens: list[str] = []
    lines = tsv_text.splitlines()
    for line in lines[1:]:
        cols = line.split("\t")
        if len(cols) < 12:
            continue
        word = cols[11].strip()
        if not word:
            continue
        try:
            left = int(cols[6]) // 2
            top = int(cols[7]) // 2
            width = int(cols[8]) // 2
            height = int(cols[9]) // 2
        except ValueError:
            continue
        words.append(
            {
                "text": word.lower(),
                "left": left,
                "top": top,
                "width": width,
                "height": height,
            }
        )
        tokens.append(word.lower())
    return re.sub(r"\s+", " ", " ".join(tokens)), words


def _find_ocr_phrase_center(
    words: list[dict[str, Any]],
    phrase_words: tuple[str, ...],
    offset_xy: tuple[int, int] = (0, 0),
) -> tuple[int, int] | None:
    if not words or not phrase_words:
        return None
    n = len(phrase_words)
    for i in range(len(words) - n + 1):
        window = words[i : i + n]
        if all(
            phrase_words[k] in re.sub(r"[^a-z0-9]", "", window[k]["text"])
            for k in range(n)
        ):
            left = min(w["left"] for w in window)
            top = min(w["top"] for w in window)
            right = max(w["left"] + w["width"] for w in window)
            bottom = max(w["top"] + w["height"] for w in window)
            return (
                offset_xy[0] + (left + right) // 2,
                offset_xy[1] + (top + bottom) // 2,
            )
    return None


def _template_match_center(
    image,
    template_path: Path,
    *,
    confidence: float = IMAGE_CONFIDENCE,
    region: tuple[int, int, int, int] | None = None,
) -> tuple[int, int] | None:
    if image is None or not template_path.is_file():
        return None
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except ImportError:
        return None

    crop = image
    ox, oy = 0, 0
    if region is not None:
        rx, ry, rw, rh = region
        ox = max(0, rx)
        oy = max(0, ry)
        crop = image.crop((ox, oy, min(image.width, ox + rw), min(image.height, oy + rh)))

    hay = cv2.cvtColor(np.array(crop), cv2.COLOR_RGB2BGR)
    needle = cv2.imread(str(template_path), cv2.IMREAD_COLOR)
    if needle is None:
        return None
    if hay.shape[0] < needle.shape[0] or hay.shape[1] < needle.shape[1]:
        return None
    res = cv2.matchTemplate(hay, needle, cv2.TM_CCOEFF_NORMED)
    _min_val, max_val, _min_loc, max_loc = cv2.minMaxLoc(res)
    if max_val < confidence:
        return None
    th, tw = needle.shape[:2]
    return (ox + int(max_loc[0]) + tw // 2, oy + int(max_loc[1]) + th // 2)


def resolve_template_path(img_name: str, templates_dir: Path | None = None) -> Path | None:
    dirs: list[Path] = []
    if templates_dir is not None:
        dirs.append(templates_dir)
    dirs.extend([SCRIPT_DIR / "templates_wine", SCRIPT_DIR])
    for d in dirs:
        cand = d / img_name
        if cand.is_file():
            return cand
    return None


def has_ui_detector(templates_dir: Path | None = None) -> tuple[bool, str]:
    """Return (available, description) for OCR and/or OpenCV template matching."""
    has_tesseract = bool(shutil.which("tesseract"))
    has_templates = False
    try:
        import cv2  # type: ignore  # noqa: F401
        import numpy  # type: ignore  # noqa: F401

        has_templates = all(
            resolve_template_path(name, templates_dir) is not None
            for name in REQUIRED_TEMPLATES
        )
    except ImportError:
        has_templates = False

    if has_tesseract and has_templates:
        return True, "tesseract OCR + OpenCV templates"
    if has_tesseract:
        return True, "tesseract OCR"
    if has_templates:
        return True, "OpenCV templates"
    return False, "missing tesseract-ocr (and no OpenCV template images)"


def detect_ui_state(
    image,
    win_rect: tuple[int, int, int, int] | None = None,
    templates_dir: Path | None = None,
) -> tuple[str | None, tuple[int, int] | None]:
    """Inspect `image` and return `(state, button_center)` where state is NO_UPDATE|UPDATING|UPDATED|ERROR|None."""
    if image is None:
        return None, None

    offset_xy = (0, 0)
    search_img = image
    if win_rect is not None:
        l, t, r, b = win_rect
        l = max(0, min(image.width - 1, l))
        t = max(0, min(image.height - 1, t))
        r = max(l + 1, min(image.width, r))
        b = max(t + 1, min(image.height, b))
        if r - l >= 120 and b - t >= 80:
            search_img = image.crop((l, t, r, b))
            offset_xy = (l, t)

    text, words = _ocr_image_tsv(search_img)
    if text:
        if "congratulations" in text or "app updated" in text:
            return "UPDATED", None
        if "no app needs to update" in text or "no app needs" in text or "no app need" in text:
            return "NO_UPDATE", None
        if (
            "update app selected" in text
            or "update selected" in text
            or re.search(r"\bupdate\s+\S+\s+selected\b", text)
        ):
            btn_pt = _find_ocr_phrase_center(words, ("update", "app", "selected"), offset_xy)
            if btn_pt is None:
                btn_pt = _find_ocr_phrase_center(words, ("update", "selected"), offset_xy)
            return "UPDATING", btn_pt
        active_markers = (
            "downloading",
            "building manifest",
            "optimize resource",
            "optimizing",
            "installing",
            "extracting",
            "checking",
            "pending",
            "%",
        )
        if not any(marker in text for marker in active_markers):
            if re.search(r"\berror\b", text) or re.search(r"\bfailed\b", text):
                close_pt = _find_ocr_phrase_center(words, ("close",), offset_xy)
                return "ERROR", close_pt

    # Optional OpenCV template fallback
    tpl_congrats = resolve_template_path("msg_congrats.png", templates_dir)
    if tpl_congrats and _template_match_center(image, tpl_congrats):
        return "UPDATED", None
    tpl_no = resolve_template_path("no_update.png", templates_dir)
    if tpl_no and _template_match_center(image, tpl_no):
        return "NO_UPDATE", None
    tpl_btn = resolve_template_path("btn_update.png", templates_dir)
    if tpl_btn:
        pt = _template_match_center(image, tpl_btn)
        if pt:
            return "UPDATING", pt
    tpl_err = resolve_template_path("msg_error.png", templates_dir)
    if tpl_err and _template_match_center(image, tpl_err):
        return "ERROR", None

    return None, None


def resolve_update_button(
    win_rect: tuple[int, int, int, int] | None,
    detected_btn: tuple[int, int] | None,
) -> tuple[int, int] | None:
    """Resolve click target inside the bottom action bar of Garena Update."""
    if not win_rect:
        return detected_btn
    left, top, right, bottom = win_rect
    width, height = right - left, bottom - top
    if width < 160 or height < 120:
        return detected_btn

    bar_height = max(
        BUTTON_BAR_MIN_HEIGHT,
        min(int(height * BUTTON_BAR_HEIGHT_RATIO), BUTTON_BAR_MAX_HEIGHT),
    )
    bar_top = bottom - bar_height
    if detected_btn is not None:
        bx, by = detected_btn
        if left <= bx <= right and bar_top <= by <= bottom:
            return (int(bx), int(by))
    return (left + width // 2, bottom - bar_height // 2)


def _crop_bytes(image, region: tuple[int, int, int, int] | None) -> bytes | None:
    if image is None or region is None:
        return None
    x, y, w, h = region
    x0 = max(0, x)
    y0 = max(0, y)
    x1 = min(image.width, x0 + max(1, w))
    y1 = min(image.height, y0 + max(1, h))
    if x1 <= x0 or y1 <= y0:
        return None
    return image.crop((x0, y0, x1, y1)).tobytes()


def _region_changed(
    before_img,
    after_img,
    region: tuple[int, int, int, int] | None,
    *,
    pixel_threshold: int = VERIFY_PIXEL_DIFF_THRESHOLD,
    min_changed_pixels: int = VERIFY_MIN_CHANGED_PIXELS,
) -> bool:
    """Return True when `region` changed beyond subtle hover-fade tail or compression noise."""
    if before_img is None or after_img is None or region is None:
        return False
    x, y, w, h = region
    x0 = max(0, x)
    y0 = max(0, y)
    x1 = min(before_img.width, after_img.width, x0 + max(1, w))
    y1 = min(before_img.height, after_img.height, y0 + max(1, h))
    if x1 <= x0 or y1 <= y0:
        return False
    from PIL import ImageChops

    c1 = before_img.crop((x0, y0, x1, y1)).convert("RGB")
    c2 = after_img.crop((x0, y0, x1, y1)).convert("RGB")
    if c1.tobytes() == c2.tobytes():
        return False
    diff_gray = ImageChops.difference(c1, c2).convert("L")
    hist = diff_gray.histogram()
    changed_px = sum(hist[pixel_threshold + 1 :])
    return changed_px >= min_changed_pixels


def _is_update_still_unstarted(
    image,
    win_rect: tuple[int, int, int, int] | None = None,
) -> bool:
    """Return True when OCR shows the updater is still idle on 'Pending' + 'Update app selected'."""
    if image is None:
        return False
    search_img = image
    if win_rect is not None:
        l, t, r, b = win_rect
        l = max(0, min(image.width - 1, l))
        t = max(0, min(image.height - 1, t))
        r = max(l + 1, min(image.width, r))
        b = max(t + 1, min(image.height, b))
        if r - l >= 120 and b - t >= 80:
            search_img = image.crop((l, t, r, b))
    text, _ = _ocr_image_tsv(search_img)
    if not text or "pending" not in text:
        return False
    has_btn_text = (
        "update app selected" in text
        or "update selected" in text
        or bool(re.search(r"\bupdate\s+\S+\s+selected\b", text))
    )
    if not has_btn_text:
        return False
    active_markers = ("downloading", "updating", "installing", "extracting", "checking", "%")
    return not any(marker in text for marker in active_markers)


def _reaction_region(
    win_rect: tuple[int, int, int, int] | None,
    btn: tuple[int, int],
) -> tuple[int, int, int, int]:
    if win_rect:
        left, top, right, bottom = win_rect
        width, height = right - left, bottom - top
        if width >= 160 and height >= 120:
            rleft = left + int(width * VERIFY_REGION_LEFT_RATIO)
            rtop = top + int(height * VERIFY_REGION_TOP_RATIO)
            rright = max(rleft + 1, right - VERIFY_REGION_BORDER_INSET)
            rbottom = max(rtop + 1, bottom - VERIFY_REGION_BORDER_INSET)
            return (max(0, rleft), max(0, rtop), max(1, rright - rleft), max(1, rbottom - rtop))
    return (max(0, btn[0] - 210), max(0, btn[1] - 40), 420, 80)


def click_update_button(
    display: str,
    *,
    templates_dir: Path | None = None,
    session: VirtualDisplaySession | None = None,
    diag_dir: Path | None = None,
    logger: _StatusLogger | None = None,
    max_attempts: int = CLICK_ATTEMPTS,
    detected_btn: tuple[int, int] | None = None,
    require_updating_state: bool = False,
) -> bool:
    """Activate Garena Update window, click 'Update app selected', and verify UI reaction."""
    xdotool_bin = shutil.which("xdotool")
    if not xdotool_bin:
        raise RuntimeError("'xdotool' is required for Wine UI automation.")
    env = _x_env(display)

    for attempt in range(1, max_attempts + 1):
        wid, win_rect = _find_updater_window(display)
        _activate_window(display, wid, win_rect)
        refreshed_wid, refreshed_rect = _find_updater_window(display)
        if refreshed_rect is not None:
            wid, win_rect = refreshed_wid, refreshed_rect

        shot = capture_display_image(display)
        if session is not None and shot is not None:
            session.publish_live_frame(shot)
        state, fresh_btn = detect_ui_state(shot, win_rect=win_rect, templates_dir=templates_dir)
        if state == "UPDATED":
            return True
        if state == "ERROR":
            return False
        if require_updating_state and state != "UPDATING":
            return False

        btn_hint = fresh_btn or (detected_btn if attempt == 1 else None)
        target = resolve_update_button(win_rect, btn_hint)
        if not target:
            return False

        region = _reaction_region(win_rect, target)
        # Hover first (WITHOUT `--sync`: `xdotool mousemove --sync` hangs forever when the
        # cursor is already at `target`!) and wait for Garena's ~0.5s hover fade-in to finish.
        _run_xdotool(
            [xdotool_bin, "mousemove", str(target[0]), str(target[1])],
            env=env,
        )
        time.sleep(HOVER_SETTLE_SECONDS)
        before_img = capture_display_image(display)

        _run_xdotool(
            [
                xdotool_bin,
                "mousedown",
                "1",
                "sleep",
                str(MOUSE_PRESS_SECONDS),
                "mouseup",
                "1",
            ],
            env=env,
        )
        time.sleep(CLICK_SETTLE_SECONDS)

        after_wid, after_rect = _find_updater_window(display)
        if (
            win_rect is not None
            and after_rect is not None
            and (
                abs(after_rect[0] - win_rect[0]) > WINDOW_MOVE_TOLERANCE_PX
                or abs(after_rect[1] - win_rect[1]) > WINDOW_MOVE_TOLERANCE_PX
            )
        ):
            if logger:
                logger.log(
                    f"[!] Updater window moved during click (attempt {attempt}/{max_attempts}): "
                    f"before={win_rect} after={after_rect} target={target}; recentering and retrying."
                )
            _ensure_window_on_screen(display, after_wid or wid, after_rect)
            if attempt < max_attempts:
                time.sleep(1.0)
            else:
                save_debug_screenshot(display, "last_click_failed.png", out_dir=diag_dir, logger=logger)
            continue

        after_img = capture_display_image(display)
        if session is not None and after_img is not None:
            session.publish_live_frame(after_img)
        after_state, _ = detect_ui_state(
            after_img, win_rect=after_rect or win_rect, templates_dir=templates_dir
        )
        if after_state == "ERROR":
            return False
        if after_state == "UPDATED" or _region_changed(before_img, after_img, region):
            return True

        if logger:
            logger.log(
                f"[!] 'Update app selected' did not react to click (attempt {attempt}/{max_attempts}): "
                f"target={target} wid={wid} rect={win_rect}."
            )
        if attempt < max_attempts:
            time.sleep(1.0)
        else:
            save_debug_screenshot(display, "last_click_failed.png", out_dir=diag_dir, logger=logger)
    return False


def click_close_button(
    display: str,
    win_rect: tuple[int, int, int, int] | None,
    detected_btn: tuple[int, int] | None = None,
    *,
    proc: subprocess.Popen | None = None,
    logger: _StatusLogger | None = None,
) -> bool:
    """Click the bottom 'Close' action bar on Garena Update and wait briefly for exit."""
    xdotool_bin = shutil.which("xdotool")
    if not xdotool_bin or not display:
        return False
    wid, refreshed_rect = _find_updater_window(display)
    rect = refreshed_rect or win_rect
    target = resolve_update_button(rect, detected_btn)
    if not target:
        return False
    env = _x_env(display)
    _activate_window(display, wid, rect)
    _run_xdotool([xdotool_bin, "mousemove", str(target[0]), str(target[1])], env=env)
    time.sleep(0.2)
    _run_xdotool(
        [
            xdotool_bin,
            "mousedown",
            "1",
            "sleep",
            str(MOUSE_PRESS_SECONDS),
            "mouseup",
            "1",
        ],
        env=env,
    )
    if logger:
        logger.log(f"[*] Clicked 'Close' on Garena Update dialog at {target}.")
    if proc is not None:
        deadline = time.monotonic() + CLOSE_EXIT_WAIT_SECONDS
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return True
            time.sleep(0.25)
    return True


def save_debug_screenshot(
    display: str,
    filename: str,
    *,
    out_dir: Path | None = None,
    logger: _StatusLogger | None = None,
) -> Path | None:
    target_dir = out_dir or default_recordings_dir()
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        out_path = target_dir / filename
        img = capture_display_image(display)
        if img is not None:
            img.save(out_path, format="PNG")
            if logger:
                logger.log(f"[*] Diagnostic screenshot saved to: {out_path}")
            return out_path
    except Exception as exc:
        if logger:
            logger.log(f"[!] Failed to save diagnostic screenshot: {exc}")
    return None


# ==============================================================================
# Core Workflows: Update, Interactive Setup, Import, Export
# ==============================================================================


def wait_for_internet(host: str = "game.garena.com", port: int = 443, timeout: int = INTERNET_TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            with socket.create_connection((host, port), timeout=min(3.0, remaining)):
                return True
        except OSError:
            sleep_for = min(2.0, max(0.0, deadline - time.monotonic()))
            if sleep_for <= 0:
                return False
            time.sleep(sleep_for)


def launch_gxxupdate(
    runtime: WineRuntime,
    prefix_root: Path,
    *,
    display: str,
    region: str = GARENA_REGION,
    patch_metadata_limit: bool = True,
    logger: _StatusLogger | None = None,
) -> subprocess.Popen:
    stop_wineserver(runtime, prefix_root, logger=logger)
    exe_path = find_latest_gxxupdate(prefix_root)
    if exe_path is None:
        raise FileNotFoundError(
            f"Could not find gxxupdate.exe under '{prefix_root / GARENA_REL_DIR}'. "
            "Run setup mode (--mode setup) or import from master (--mode import) first."
        )
    ver_dir = exe_path.parent
    if patch_metadata_limit:
        ensure_fsfilesystem_metadata_limit(ver_dir, logger=logger)
    winepath = build_winepath(ver_dir, prefix_root)
    env = runtime.build_env(prefix_root, winepath=winepath, display=display)

    if logger:
        logger.log(f"[*] Launching Garena Update ({runtime.kind}) from: {exe_path}")
    return subprocess.Popen(
        runtime.build_command(
            str(exe_path),
            "-updateapp",
            "-lang",
            "en",
            "-region",
            region,
            "-gameapiurl",
            GAME_API_URL,
        ),
        cwd=str(ver_dir),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def run_update_workflow(args: argparse.Namespace, logger: _StatusLogger) -> int:
    prefix_base = Path(args.prefix).expanduser()
    prefix_root = resolve_prefix_root(prefix_base)
    game_mount = Path(args.game_mount).expanduser()
    templates_dir = Path(args.templates_dir).expanduser() if args.templates_dir else None

    detector_ok, detector_desc = has_ui_detector(templates_dir)
    if not detector_ok:
        logger.log(f"[-] Error: UI detection unavailable ({detector_desc}).")
        logger.log("STATUS=ERROR_NO_DETECTOR")
        return 1
    logger.log(f"[*] UI detector ready: {detector_desc}")

    runtime = resolve_wine_runtime(
        args.runtime,
        umu_bin=args.umu_bin,
        proton_dir=args.proton_dir,
        wine_bin=args.wine_bin,
    )
    logger.log(f"[*] Wine runtime: {runtime.kind} ({runtime.executable})")

    ensure_drive_e(prefix_root, game_mount)

    proc: subprocess.Popen | None = None
    live_frame_path = (
        Path(args.live_frame).expanduser()
        if args.live_frame
        else _resolve_writable_runtime_path(DEFAULT_LIVE_FRAME_PATH, FALLBACK_LIVE_FRAME_PATH)
    )
    session_file = (
        Path(args.session_file).expanduser()
        if args.session_file
        else _resolve_writable_runtime_path(DEFAULT_SESSION_FILE, FALLBACK_SESSION_FILE)
    )
    diag_dir = Path(args.video_dir).expanduser() if args.video_dir else default_recordings_dir()

    try:
        # Auto-seed ProgramData/Garena from E:\_garena_pdata if the local Wine prefix is empty
        local_pdata = prefix_root / GARENA_PDATA_REL
        master_pdata = game_mount / GAME_PDATA_DIR_NAME
        if not _dir_has_entries(local_pdata) and _dir_has_entries(master_pdata):
            logger.log("[*] Local Wine Garena metadata is empty; seeding from E:\\_garena_pdata...")
            import_from_master(runtime, prefix_root, game_mount, logger=logger)

        logger.log(f"[*] Waiting for Internet connection (game.garena.com:443)...")
        if not wait_for_internet(timeout=args.internet_timeout):
            logger.log("[-] Error: Internet connection timed out.")
            logger.log("STATUS=ERROR_NO_INTERNET")
            return 1
        logger.log("[+] Internet connection is ready.")

        with VirtualDisplaySession(
            preferred_display=args.display_num,
            vnc_port=args.vnc_port,
            vnc_bind=args.vnc_bind,
            vnc_viewonly=not args.allow_vnc_input,
            novnc_port=args.novnc_port,
            record_video=not args.no_record,
            video_dir=diag_dir,
            video_keep=args.video_keep,
            live_frame_path=live_frame_path,
            session_file=session_file,
            mode="update",
            logger=logger,
        ) as vdisp:
            try:
                log_offsets = _snapshot_garena_log_offsets(prefix_root)
                patch_meta = not getattr(args, "no_patch_metadata_limit", False)
                proc = launch_gxxupdate(
                    runtime,
                    prefix_root,
                    display=vdisp.display,
                    region=args.region,
                    patch_metadata_limit=patch_meta,
                    logger=logger,
                )
                time.sleep(3.0)

                logger.log(f"[*] Checking FC Online update status (timeout: {args.detect_timeout}s)...")
                action: str | None = None
                detected_btn: tuple[int, int] | None = None
                last_win_rect: tuple[int, int, int, int] | None = None
                initial_error_detail: str | None = None
                initial_error_hits = 0
                exited_early = False
                deadline_check = time.monotonic() + args.detect_timeout

                while time.monotonic() < deadline_check:
                    wid, win_rect = _find_updater_window(vdisp.display)
                    last_win_rect = win_rect or last_win_rect
                    shot = capture_display_image(vdisp.display)
                    if shot is not None:
                        vdisp.publish_live_frame(shot)
                    state, detected_btn = detect_ui_state(
                        shot, win_rect=win_rect, templates_dir=templates_dir
                    )
                    if state in ("NO_UPDATE", "UPDATING", "UPDATED"):
                        action = state
                        break
                    log_err = _detect_garena_log_error(prefix_root, log_offsets)
                    if state == "ERROR":
                        initial_error_hits += 1
                        if log_err or detected_btn is not None or initial_error_hits >= ERROR_UI_CONFIRM_POLLS:
                            action = "ERROR"
                            initial_error_detail = log_err or "Garena Update UI reported 'Error'"
                            break
                    else:
                        initial_error_hits = 0
                        if log_err:
                            action = "ERROR"
                            initial_error_detail = log_err
                            break
                    if proc.poll() is not None:
                        exited_early = True
                        break
                    time.sleep(2.0)

                if action in ("NO_UPDATE", "UPDATED"):
                    if action == "NO_UPDATE":
                        logger.log("[+] FC Online is already up to date. Closing Garena Update.")
                        logger.log("STATUS=NO_UPDATE")
                        return 0
                    _stop_subprocess(proc)
                    time.sleep(5.0)
                    stop_wineserver(runtime, prefix_root, logger=logger)
                    logger.log("[+] FC Online update already completed!")
                    if not sync_pdata_to_master(prefix_root, game_mount, logger=logger):
                        logger.log("STATUS=ERROR_METADATA_SYNC")
                        return 1
                    logger.log("STATUS=UPDATED")
                    return args.changed_exit_code

                if action == "ERROR":
                    logger.log(
                        f"[-] Error: Garena Update reported a failure ({initial_error_detail})."
                    )
                    save_debug_screenshot(vdisp.display, "last_error.png", out_dir=diag_dir, logger=logger)
                    click_close_button(
                        vdisp.display, last_win_rect, detected_btn, proc=proc, logger=logger
                    )
                    logger.log("STATUS=ERROR_UPDATER_FAILED")
                    return 1

                if action == "UPDATING":
                    clicked = click_update_button(
                        vdisp.display,
                        templates_dir=templates_dir,
                        session=vdisp,
                        diag_dir=diag_dir,
                        logger=logger,
                    )
                    if clicked:
                        logger.log(
                            f"[+] Clicked 'Update app selected'. "
                            f"Downloading and applying patch (max wait: {args.timeout // 60} minutes)..."
                        )
                    else:
                        logger.log(
                            "[!] Update button clicked but UI did not change yet. "
                            "Keeping patch window open and retrying while waiting..."
                        )

                    deadline = time.monotonic() + args.timeout
                    next_reclick = time.monotonic() + CLICK_RETRY_INTERVAL
                    updated_ok = False
                    updater_exited = False
                    updater_error_detail: str | None = None
                    error_ui_hits = 0
                    error_btn_pt: tuple[int, int] | None = None
                    last_win_rect = None

                    while time.monotonic() < deadline:
                        wid, win_rect = _find_updater_window(vdisp.display)
                        if _ensure_window_on_screen(vdisp.display, wid, win_rect):
                            wid, win_rect = _find_updater_window(vdisp.display)
                        if win_rect is not None:
                            last_win_rect = win_rect
                        shot = capture_display_image(vdisp.display)
                        if shot is not None:
                            vdisp.publish_live_frame(shot)
                        state, state_btn = detect_ui_state(
                            shot, win_rect=win_rect, templates_dir=templates_dir
                        )
                        if state == "UPDATED":
                            updated_ok = True
                            break
                        log_err = _detect_garena_log_error(prefix_root, log_offsets)
                        if state == "ERROR":
                            error_ui_hits += 1
                            if log_err or state_btn is not None or error_ui_hits >= ERROR_UI_CONFIRM_POLLS:
                                updater_error_detail = log_err or "Garena Update UI reported 'Error'"
                                error_btn_pt = state_btn
                                break
                        else:
                            error_ui_hits = 0
                            if log_err:
                                updater_error_detail = log_err
                                break
                        if proc.poll() is not None:
                            shot2 = capture_display_image(vdisp.display)
                            st2, _ = detect_ui_state(
                                shot2, win_rect=win_rect, templates_dir=templates_dir
                            )
                            if st2 == "UPDATED":
                                updated_ok = True
                            else:
                                updater_exited = True
                            break
                        if time.monotonic() >= next_reclick:
                            next_reclick = time.monotonic() + CLICK_RETRY_INTERVAL
                            should_reclick = (
                                not clicked and state == "UPDATING"
                            ) or (
                                clicked
                                and state == "UPDATING"
                                and _is_update_still_unstarted(shot, win_rect)
                            )
                            if should_reclick:
                                clicked = click_update_button(
                                    vdisp.display,
                                    templates_dir=templates_dir,
                                    session=vdisp,
                                    diag_dir=diag_dir,
                                    logger=logger,
                                    detected_btn=state_btn,
                                    require_updating_state=True,
                                )
                                if clicked:
                                    logger.log(
                                        "[+] Clicked 'Update app selected' on retry. "
                                        "Downloading and applying patch..."
                                    )
                        time.sleep(5.0)

                    if updated_ok:
                        time.sleep(5.0)
                        stop_wineserver(runtime, prefix_root, logger=logger)
                        logger.log("[+] FC Online update completed successfully!")
                        if not sync_pdata_to_master(prefix_root, game_mount, logger=logger):
                            logger.log("STATUS=ERROR_METADATA_SYNC")
                            return 1
                        logger.log("STATUS=UPDATED")
                        return args.changed_exit_code

                    if updater_error_detail:
                        logger.log(
                            f"[-] Error: Garena Update reported a failure ({updater_error_detail})."
                        )
                        save_debug_screenshot(vdisp.display, "last_error.png", out_dir=diag_dir, logger=logger)
                        click_close_button(
                            vdisp.display, last_win_rect, error_btn_pt, proc=proc, logger=logger
                        )
                        logger.log("STATUS=ERROR_UPDATER_FAILED")
                        return 1

                    if updater_exited:
                        logger.log(
                            f"[-] Error: gxxupdate.exe exited prematurely (code={proc.returncode}) "
                            "before completion screen appeared."
                        )
                    else:
                        logger.log("[-] Error: Update timed out before completion screen appeared.")
                    save_debug_screenshot(vdisp.display, "last_error.png", out_dir=diag_dir, logger=logger)
                    if not clicked:
                        logger.log("STATUS=ERROR_CLICK_FAILED")
                    elif updater_exited:
                        logger.log("STATUS=ERROR_UPDATER_EXITED")
                    else:
                        logger.log("STATUS=ERROR_TIMEOUT")
                    return 1

                # Unknown UI
                if exited_early:
                    logger.log(
                        f"[-] Error: gxxupdate.exe exited prematurely (code={proc.returncode}) during UI detection."
                    )
                else:
                    logger.log(
                        f"[-] Error: Could not recognize Garena Update UI within {args.detect_timeout}s."
                    )
                save_debug_screenshot(vdisp.display, "last_unknown.png", out_dir=diag_dir, logger=logger)
                logger.log("STATUS=ERROR_UI_NOT_FOUND")
                return 1
            finally:
                _stop_subprocess(proc)
    finally:
        _stop_subprocess(proc)
        stop_wineserver(runtime, prefix_root, logger=logger)


def _discover_garena_installer(game_mount: Path, explicit: str = "") -> Path | None:
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file():
            return p
        raise FileNotFoundError(f"Garena installer not found: '{p}'")
    search_dirs = (
        game_mount / INSTALLER_SUBDIR_NAME,
        Path.home() / "Downloads",
        SCRIPT_DIR,
    )
    for d in search_dirs:
        if not d.is_dir():
            continue
        for pat in ("*Garena*.exe", "*garena*.exe"):
            matches = sorted(d.glob(pat))
            if matches:
                return matches[-1]
    return None


def run_setup_workflow(args: argparse.Namespace, logger: _StatusLogger) -> int:
    """Launch an interactive Wine desktop (VNC + noVNC) to install Garena, login, and locate/install FC Online on E:\\."""
    prefix_base = Path(args.prefix).expanduser()
    prefix_root = resolve_prefix_root(prefix_base)
    game_mount = Path(args.game_mount).expanduser()

    runtime = resolve_wine_runtime(
        args.runtime,
        umu_bin=args.umu_bin,
        proton_dir=args.proton_dir,
        wine_bin=args.wine_bin,
    )
    logger.log(f"[*] Setup mode using Wine runtime: {runtime.kind} ({runtime.executable})")
    prefix_root.mkdir(parents=True, exist_ok=True)
    ensure_drive_e(prefix_root, game_mount)
    logger.log(f"[*] Mapped Wine drive E:\\ -> {game_mount}")

    live_frame_path = (
        Path(args.live_frame).expanduser()
        if args.live_frame
        else _resolve_writable_runtime_path(DEFAULT_LIVE_FRAME_PATH, FALLBACK_LIVE_FRAME_PATH)
    )
    session_file = (
        Path(args.session_file).expanduser()
        if args.session_file
        else _resolve_writable_runtime_path(DEFAULT_SESSION_FILE, FALLBACK_SESSION_FILE)
    )
    diag_dir = Path(args.video_dir).expanduser() if args.video_dir else default_recordings_dir()

    stop_event = threading.Event()
    proc: subprocess.Popen | None = None
    setup_failed = False
    wine_dirty = False

    try:
        # Optionally import existing metadata first if prefix is empty and master already has _garena_pdata
        if not _dir_has_entries(prefix_root / GARENA_PDATA_REL) and _dir_has_entries(
            game_mount / GAME_PDATA_DIR_NAME
        ):
            wine_dirty = True
            import_from_master(runtime, prefix_root, game_mount, logger=logger)

        with VirtualDisplaySession(
            preferred_display=args.display_num,
            vnc_port=args.vnc_port,
            vnc_bind=args.vnc_bind,
            vnc_viewonly=False,
            novnc_port=args.novnc_port,
            record_video=bool(args.record_setup),
            video_dir=diag_dir,
            video_keep=args.video_keep,
            live_frame_path=live_frame_path,
            session_file=session_file,
            mode="setup",
            logger=logger,
        ) as vdisp:
            wine_dirty = True

            def _frame_pump() -> None:
                while not stop_event.wait(2.0):
                    shot = capture_display_image(vdisp.display)
                    if shot is not None:
                        vdisp.publish_live_frame(shot)

            pump_thread = threading.Thread(target=_frame_pump, daemon=True)
            pump_thread.start()

            try:
                env = runtime.build_env(prefix_root, display=vdisp.display)
                garena_exe = find_garena_exe(prefix_root)
                installer_exe = _discover_garena_installer(game_mount, args.installer)
                ran_installer = False
                installer_rc: int | None = None

                if garena_exe is None and installer_exe is not None:
                    logger.log(f"[*] Launching Garena installer: {installer_exe}")
                    logger.log("[*] Complete the Garena installation inside VNC/noVNC.")
                    proc = subprocess.Popen(
                        runtime.build_command(str(installer_exe)),
                        cwd=str(installer_exe.parent),
                        env=env,
                    )
                    while proc.poll() is None and not stop_event.is_set():
                        time.sleep(1.0)
                    installer_rc = proc.returncode
                    proc = None
                    ran_installer = True
                    garena_exe = find_garena_exe(prefix_root)
                    if garena_exe is None and not stop_event.is_set():
                        # Give stub installers a moment to flush files on exit
                        for _ in range(4):
                            time.sleep(1.0)
                            garena_exe = find_garena_exe(prefix_root)
                            if garena_exe is not None:
                                break

                if garena_exe is not None:
                    if not getattr(args, "no_patch_metadata_limit", False):
                        latest_upd = find_latest_gxxupdate(prefix_root)
                        if latest_upd is not None:
                            ensure_fsfilesystem_metadata_limit(latest_upd.parent, logger=logger)
                    logger.log(f"[*] Launching Garena client: {garena_exe}")
                    logger.log(
                        "[*] Log into Garena in VNC/noVNC, choose FC Online, and select/install on E:\\ (which points to your NAS master drive)."
                    )
                    logger.log("[*] Close Garena (or stop this setup job) when done.")
                    proc = subprocess.Popen(
                        runtime.build_command(str(garena_exe)),
                        cwd=str(garena_exe.parent),
                        env=env,
                    )
                    while proc.poll() is None and not stop_event.is_set():
                        time.sleep(1.0)
                elif ran_installer:
                    setup_failed = True
                    logger.log(
                        f"[-] Installer '{installer_exe.name}' exited (code={installer_rc}) and Garena.exe was not found in '{prefix_root}'."
                    )
                    return 1
                else:
                    logger.log(
                        "[!] Garena.exe is not installed in this Wine prefix yet, and no installer .exe was found."
                    )
                    logger.log(
                        f"[*] Download the official Garena PC installer (e.g. from https://www.garena.vn/gpc), "
                        f"place it in '{game_mount / INSTALLER_SUBDIR_NAME}' (or pass --installer /path/to/GarenaInstaller.exe), "
                        f"or open it using the Wine File Manager ('winefile') on the VNC desktop."
                    )
                    proc = subprocess.Popen(
                        runtime.build_tool_command("winefile", prefix_root=prefix_root),
                        cwd=str(prefix_root),
                        env=env,
                    )
                    while proc.poll() is None and not stop_event.is_set():
                        time.sleep(1.0)

                logger.log("[*] Setup desktop closed; flushing Wine metadata to master drive...")
            finally:
                stop_event.set()
                pump_thread.join(timeout=3.0)
                _stop_subprocess(proc)
                stop_wineserver(runtime, prefix_root, logger=logger)
                wine_dirty = False
                if _dir_has_entries(prefix_root / GARENA_PDATA_REL):
                    sync_ok = sync_pdata_to_master(prefix_root, game_mount, logger=logger)
                    wine_dirty = True
                    reg_ok = export_garena_registry(
                        runtime,
                        prefix_root,
                        game_mount / GAME_PDATA_DIR_NAME / REG_EXPORT_FILENAME,
                        display="",
                        logger=logger,
                    )
                    stop_wineserver(runtime, prefix_root, logger=logger)
                    wine_dirty = False
                    if not (sync_ok and reg_ok):
                        setup_failed = True
                logger.log("STATUS=ERROR_SETUP_FAILED" if setup_failed else "STATUS=SETUP_COMPLETE")
            return 1 if setup_failed else 0
    finally:
        if wine_dirty:
            stop_wineserver(runtime, prefix_root, logger=logger)


def run_import_workflow(args: argparse.Namespace, logger: _StatusLogger) -> int:
    prefix_base = Path(args.prefix).expanduser()
    prefix_root = resolve_prefix_root(prefix_base)
    game_mount = Path(args.game_mount).expanduser()
    runtime = resolve_wine_runtime(
        args.runtime,
        umu_bin=args.umu_bin,
        proton_dir=args.proton_dir,
        wine_bin=args.wine_bin,
    )
    prefix_root.mkdir(parents=True, exist_ok=True)
    ok = False
    try:
        ok = import_from_master(runtime, prefix_root, game_mount, logger=logger)
    finally:
        stop_wineserver(runtime, prefix_root, logger=logger)
    logger.log("STATUS=IMPORTED" if ok else "STATUS=ERROR_IMPORT_FAILED")
    return 0 if ok else 1


def run_export_workflow(args: argparse.Namespace, logger: _StatusLogger) -> int:
    prefix_base = Path(args.prefix).expanduser()
    prefix_root = resolve_prefix_root(prefix_base)
    game_mount = Path(args.game_mount).expanduser()
    runtime = resolve_wine_runtime(
        args.runtime,
        umu_bin=args.umu_bin,
        proton_dir=args.proton_dir,
        wine_bin=args.wine_bin,
    )
    ok = False
    try:
        ok = sync_pdata_to_master(prefix_root, game_mount, logger=logger)
        if ok:
            ok = export_garena_registry(
                runtime,
                prefix_root,
                game_mount / GAME_PDATA_DIR_NAME / REG_EXPORT_FILENAME,
                logger=logger,
            )
    finally:
        stop_wineserver(runtime, prefix_root, logger=logger)
    logger.log("STATUS=EXPORTED" if ok else "STATUS=ERROR_EXPORT_FAILED")
    return 0 if ok else 1


# ==============================================================================
# CLI Entrypoint
# ==============================================================================


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run or set up Garena FC Online in Linux Wine/Proton against mounted lv_game_master."
    )
    parser.add_argument(
        "--mode",
        choices=("update", "setup", "import", "export"),
        default="update",
        help="Operation mode (default: update)",
    )
    parser.add_argument(
        "--game-mount",
        default=_env("NAS_MOUNT_DIR", "/mnt/game_master"),
        help="Mounted master game volume path mapped to Wine E:\\ (default: /mnt/game_master)",
    )
    parser.add_argument(
        "--prefix",
        default=str(default_wine_prefix()),
        help="Wine prefix directory on NAS local storage",
    )
    parser.add_argument(
        "--runtime",
        choices=("auto", "umu", "wine"),
        default=_env("FCO_WINE_RUNTIME", "auto"),
        help="Wine runner runtime: auto, umu (umu-run + Proton), or wine",
    )
    parser.add_argument("--umu-bin", default=_env("FCO_UMU_BIN", ""), help="Explicit umu-run path")
    parser.add_argument("--proton-dir", default=_env("FCO_PROTON_DIR", ""), help="Explicit Proton dir or PROTONPATH name")
    parser.add_argument("--wine-bin", default=_env("FCO_WINE_BIN", ""), help="Explicit wine binary path")
    parser.add_argument("--region", default=_env("FCO_GARENA_REGION", GARENA_REGION), help="Garena region code (default: VN)")
    parser.add_argument("--installer", default="", help="Path to Garena installer .exe for --mode setup")
    parser.add_argument("--templates-dir", default="", help="Optional directory containing fallback PNG templates")
    parser.add_argument("--display-num", type=int, default=_env_int("FCO_WINE_DISPLAY", DEFAULT_DISPLAY_NUM))
    parser.add_argument("--vnc-port", type=int, default=_env_int("FCO_WINE_VNC_PORT", DEFAULT_VNC_PORT), help="VNC port (0 disables)")
    parser.add_argument("--vnc-bind", default=_env("FCO_WINE_VNC_BIND", DEFAULT_VNC_BIND), help="VNC listen address (default: 127.0.0.1)")
    parser.add_argument("--allow-vnc-input", action="store_true", help="Allow mouse/keyboard input over VNC during update mode")
    parser.add_argument("--novnc-port", type=int, default=_env_int("FCO_WINE_NOVNC_PORT", DEFAULT_NOVNC_PORT), help="noVNC websockify port (0 disables)")
    parser.add_argument("--no-record", action="store_true", default=not _env_bool("FCO_WINE_RECORD_VIDEO", True), help="Disable ffmpeg video recording in update mode")
    parser.add_argument("--record-setup", action="store_true", help="Also record video during --mode setup")
    parser.add_argument("--video-dir", default="", help="Directory for MP4 recordings and debug screenshots")
    parser.add_argument("--video-keep", type=int, default=_env_int("FCO_WINE_VIDEO_KEEP", DEFAULT_VIDEO_KEEP))
    parser.add_argument("--live-frame", default=_env("FCO_WINE_LIVE_FRAME", ""), help="Path for live JPEG frame preview")
    parser.add_argument("--session-file", default=_env("FCO_WINE_SESSION_FILE", ""), help="Path for active Wine desktop session JSON")
    parser.add_argument(
        "--status-log",
        default=_env("FCO_WINE_STATUS_LOG", ""),
        help="Live status log file path (default: /run/nas-game-updater/fco_wine_status.log; 'none' disables)",
    )
    parser.add_argument(
        "--archive-log-dir",
        default="",
        help="Optional directory to save archived fco-wine-*.log files",
    )
    parser.add_argument(
        "--no-patch-metadata-limit",
        action="store_true",
        default=not _env_bool("FCO_GARENA_PATCH_METADATA_LIMIT", True),
        help="Disable auto-patching Garena FSFileSytem.dll's hardcoded 100 MiB metadata limit",
    )
    parser.add_argument("--changed-exit-code", type=int, default=CHANGED_EXIT_CODE, help="Exit code when FC Online was updated (default: 20)")
    parser.add_argument("--internet-timeout", type=int, default=INTERNET_TIMEOUT)
    parser.add_argument("--detect-timeout", type=int, default=UI_DETECT_TIMEOUT)
    parser.add_argument("--timeout", type=int, default=UPDATE_TIMEOUT)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    raw_status = str(args.status_log or "").strip()
    if raw_status.lower() == "none":
        status_path: Path | None = None
    elif raw_status:
        status_path = Path(raw_status).expanduser()
    else:
        status_path = _resolve_writable_runtime_path(DEFAULT_STATUS_LOG, FALLBACK_STATUS_LOG)
    archive_dir = Path(args.archive_log_dir).expanduser() if args.archive_log_dir else None
    logger = _StatusLogger(status_path, archive_dir=archive_dir)
    logger.open()

    prev_sigterm = signal.getsignal(signal.SIGTERM)

    def _on_term(signum, _frame):  # pragma: no cover - signal path
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _on_term)
    try:
        if args.mode == "update":
            return run_update_workflow(args, logger)
        if args.mode == "setup":
            return run_setup_workflow(args, logger)
        if args.mode == "import":
            return run_import_workflow(args, logger)
        return run_export_workflow(args, logger)
    except KeyboardInterrupt:
        logger.log("[*] Interrupted by signal.")
        logger.log("STATUS=CANCELLED")
        return 130
    except SystemExit as exc:
        if isinstance(exc.code, int) and exc.code >= 128:
            logger.log(f"[*] Terminated by signal (code={exc.code}).")
            logger.log("STATUS=CANCELLED")
        raise
    except Exception as exc:
        logger.log(f"[!] Unexpected error: {exc}")
        logger.log("STATUS=ERROR_CRASH")
        return 1
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        logger.close()


if __name__ == "__main__":
    sys.exit(main())
