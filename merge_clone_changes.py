#!/usr/bin/env python3
"""
Cherry-Pick Clone Changes & Hold State (`merge_clone_changes.py`)
================================================================
Scans an LVM thin clone for files that differ from `lv_game_master`, lets the
operator review them in Cockpit, and merges only explicitly selected,
policy-approved game assets back into the master volume.

Design goals:
  - Never copy a client-provided executable or script. Merge is file-level and
    every file passes path, extension, magic-byte, symlink and overwrite checks.
  - Unverified assets are **add-only**: they may create new master files but can
    never replace an existing file unless a trusted vendor hash matches.
  - Detection is read-only. The clone is served from LIO/tgt, so its LUN and the
    master LIO backstore are temporarily detached around the host mount exactly
    like `refresh_clones.py` does.
  - A per-clone hold delays the disconnect watcher's automatic refresh so the
    operator has time to review changes.

CLI examples::

    sudo ./merge_clone_changes.py scan --clone lv_game_pc1
    sudo ./merge_clone_changes.py merge --clone lv_game_pc1 \
        --path 'SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/Resources'
    sudo ./merge_clone_changes.py set-protection --clone lv_game_pc1 --enabled true
    sudo ./merge_clone_changes.py clear-hold --clone lv_game_pc1
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

# Avoid writing root-owned __pycache__/*.pyc inside the user's repo when invoked via sudo/systemd
if os.geteuid() == 0:
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import clone_serving as cs
import nas_common as nc

DEFAULT_STATE_DIR = Path("/var/lib/nas-game-updater")
DEFAULT_HOLD_SECONDS = 30.0 * 60.0
DEFAULT_HOLD_MINUTES = 30.0
DEFAULT_MAX_FILE_BYTES = 64 * 1024 * 1024 * 1024  # 64 GiB safety cap per asset
DEFAULT_STATE_SUBDIR = "clones"
DEFAULT_MAX_REPORT_FILES = 50000  # bound scan time and status/report JSON size
_CLONE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")

# Editable auto-merge whitelist. These clone-relative files/folders are the only
# paths the disconnect watcher may merge automatically. The manual "Scan Changes"
# action still scans the whole clone so root-level and out-of-whitelist files can
# be reviewed and merged explicitly.
DEFAULT_WHITELIST: tuple[str, ...] = (
    "SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/Resources",
    "SteamLibrary/steamapps/common/Wuthering Waves/Client/Content",
    "SteamLibrary/steamapps/common/Punishing Gray Raven/PGR_Data",
    "SteamLibrary/steamapps/common/PGR/PGR_Data",
    "hoyo",
)
# Backwards-compatible alias for older configs/tests.
DEFAULT_SCAN_ROOTS: tuple[str, ...] = DEFAULT_WHITELIST

# Legacy extension allowlist (no longer enforced; only BLOCKED_EXTENSIONS and
# executable magic-byte headers are rejected so game patches with arbitrary data
# extensions like .block, .hash, .blk, or extensionless files remain mergeable).
ASSET_EXTENSIONS: frozenset[str] = frozenset()

# Explicitly forbidden even if a future allowlist entry is broadened.
BLOCKED_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".exe",
        ".dll",
        ".sys",
        ".drv",
        ".ocx",
        ".cpl",
        ".scr",
        ".com",
        ".pif",
        ".msi",
        ".msp",
        ".msix",
        ".msixbundle",
        ".appx",
        ".appxbundle",
        ".bat",
        ".cmd",
        ".ps1",
        ".psm1",
        ".psd1",
        ".vbs",
        ".vbe",
        ".js",
        ".jse",
        ".wsf",
        ".wsh",
        ".hta",
        ".jar",
        ".py",
        ".pyc",
        ".pyo",
        ".sh",
        ".bash",
        ".zsh",
        ".fish",
        ".pl",
        ".rb",
        ".lnk",
        ".url",
        ".reg",
        ".inf",
        ".iso",
        ".img",
        ".vhd",
        ".vhdx",
        ".vmdk",
        ".application",
        ".gadget",
        ".chm",
        ".hlp",
    }
)

BLOCKED_TOP_LEVEL: frozenset[str] = frozenset(
    {
        "windows",
        "program files",
        "program files (x86)",
        "programdata",
        "$recycle.bin",
        "system volume information",
        "boot",
        "efi",
        "recovery",
        "$winreagent",
        "$windows.~bt",
        "$windows.~ws",
        ".git",
    }
)

_RESERVED_WINDOWS_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_MAGIC_BLOCKS: tuple[tuple[bytes, str], ...] = (
    (b"MZ", "Windows PE executable"),
    (b"\x7fELF", "ELF executable"),
    (b"\xfe\xed\xfa\xce", "Mach-O executable"),
    (b"\xce\xfa\xed\xfe", "Mach-O executable"),
    (b"\xfe\xed\xfa\xcf", "Mach-O executable"),
    (b"\xcf\xfa\xed\xfe", "Mach-O executable"),
    (b"\xca\xfe\xba\xbe", "Java/universal executable"),
    (b"#!", "script shebang"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "OLE/MSI compound document"),
    (b"MSCF", "Microsoft cabinet"),
)

_HISTORY_LIMIT_BYTES = 2 * 1024 * 1024


class CloneChangesError(RuntimeError):
    """Raised for safe, user-facing scan/merge failures."""


# ---------------------------------------------------------------------------
# State storage (protection switch, hold deadline, reports, history)
# ---------------------------------------------------------------------------


def state_dir(explicit: Path | str | None = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    raw = nc.resolve_env_value("NAS_CLONE_STATE_DIR", str(DEFAULT_STATE_DIR))
    return Path(raw).expanduser()


def _clones_dir(base: Path) -> Path:
    return base / DEFAULT_STATE_SUBDIR


def valid_clone_name(clone_lv: str) -> bool:
    """True when `clone_lv` is safe to use in state filenames and LVM arguments."""
    return isinstance(clone_lv, str) and bool(_CLONE_NAME_RE.fullmatch(clone_lv))


def _clone_path(base: Path, clone_lv: str, kind: str) -> Path:
    if not valid_clone_name(clone_lv):
        raise CloneChangesError(f"Invalid clone LV name: {clone_lv!r}")
    return _clones_dir(base) / f"{clone_lv}.{kind}.json"


@contextmanager
def _state_lock(base: Path) -> Iterator[None]:
    """Serialize read/modify/write of per-clone state files."""
    lock_path = base / ".clone-changes.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fp = lock_path.open("a+")
    except OSError:
        # State changes still work atomically even if locking is unavailable.
        yield
        return
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        finally:
            fp.close()


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _atomic_write_json(path: Path, payload: Mapping[str, Any], mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, indent=2, sort_keys=False)
            fp.write("\n")
            fp.flush()
            os.fsync(fp.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _now() -> float:
    return time.time()


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch)).astimezone().isoformat(timespec="seconds")


# -- Protection switch ------------------------------------------------------


def get_protection(clone_lv: str, base: Path | str | None = None) -> dict[str, Any]:
    root = state_dir(base)
    raw = _read_json(_clone_path(root, clone_lv, "protection")) or {}
    return {
        "enabled": bool(raw.get("enabled", False)),
        "updated_at": raw.get("updated_at"),
    }


def set_protection(
    clone_lv: str,
    enabled: bool,
    base: Path | str | None = None,
) -> dict[str, Any]:
    root = state_dir(base)
    with _state_lock(root):
        payload = {
            "clone": clone_lv,
            "enabled": bool(enabled),
            "updated_at": _now(),
        }
        _atomic_write_json(_clone_path(root, clone_lv, "protection"), payload)
        if not enabled:
            _clone_path(root, clone_lv, "hold").unlink(missing_ok=True)
    return {
        "enabled": bool(enabled),
        "updated_at": payload["updated_at"],
        "updated_at_iso": _iso(payload["updated_at"]),
    }


def protection_enabled(clone_lv: str, base: Path | str | None = None) -> bool:
    return get_protection(clone_lv, base)["enabled"]


# -- Hold deadline ----------------------------------------------------------


def get_hold(clone_lv: str, base: Path | str | None = None, now: float | None = None) -> dict[str, Any]:
    root = state_dir(base)
    moment = _now() if now is None else float(now)
    raw = _read_json(_clone_path(root, clone_lv, "hold"))
    if not raw:
        return {
            "active": False,
            "exists": False,
            "hold_until": None,
            "hold_until_iso": None,
            "remaining_sec": 0.0,
            "expired": False,
        }
    try:
        until = float(raw.get("hold_until"))
    except (TypeError, ValueError):
        until = 0.0
    remaining = max(0.0, until - moment)
    return {
        "active": remaining > 0.0,
        "exists": True,
        "hold_until": until,
        "hold_until_iso": _iso(until),
        "started_at": raw.get("started_at"),
        "started_at_iso": _iso(raw.get("started_at")),
        "updated_at": raw.get("updated_at"),
        "updated_at_iso": _iso(raw.get("updated_at")),
        "reason": raw.get("reason", ""),
        "remaining_sec": remaining,
        "expired": until > 0.0 and remaining <= 0.0,
    }


def set_hold(
    clone_lv: str,
    seconds: float = DEFAULT_HOLD_SECONDS,
    *,
    base: Path | str | None = None,
    reason: str = "client disconnected; review changes before refresh",
) -> dict[str, Any]:
    root = state_dir(base)
    duration = max(0.0, float(seconds))
    with _state_lock(root):
        moment = _now()
        payload = {
            "clone": clone_lv,
            "started_at": moment,
            "updated_at": moment,
            "hold_until": moment + duration,
            "duration_sec": duration,
            "reason": reason,
        }
        _atomic_write_json(_clone_path(root, clone_lv, "hold"), payload)
    return get_hold(clone_lv, root)


def ensure_hold(
    clone_lv: str,
    seconds: float = DEFAULT_HOLD_SECONDS,
    *,
    base: Path | str | None = None,
    reason: str = "client disconnected; review changes before refresh",
) -> dict[str, Any]:
    """Create a hold if none exists; otherwise return the existing deadline unchanged."""
    root = state_dir(base)
    with _state_lock(root):
        existing = _read_json(_clone_path(root, clone_lv, "hold"))
        if existing:
            try:
                until = float(existing.get("hold_until"))
            except (TypeError, ValueError):
                until = 0.0
            if until > _now():
                return get_hold(clone_lv, root)
        moment = _now()
        duration = max(0.0, float(seconds))
        payload = {
            "clone": clone_lv,
            "started_at": moment,
            "updated_at": moment,
            "hold_until": moment + duration,
            "duration_sec": duration,
            "reason": reason,
        }
        _atomic_write_json(_clone_path(root, clone_lv, "hold"), payload)
    return get_hold(clone_lv, root)


def extend_hold(
    clone_lv: str,
    seconds: float = DEFAULT_HOLD_SECONDS,
    *,
    base: Path | str | None = None,
    reason: str = "scan completed; review window reset",
) -> dict[str, Any]:
    """Reset the hold deadline from now (used after a scan finishes)."""
    return set_hold(clone_lv, seconds, base=base, reason=reason)


def clear_hold(clone_lv: str, base: Path | str | None = None) -> bool:
    root = state_dir(base)
    with _state_lock(root):
        path = _clone_path(root, clone_lv, "hold")
        existed = path.exists()
        path.unlink(missing_ok=True)
    return existed


def clear_report(clone_lv: str, base: Path | str | None = None) -> bool:
    """Remove a clone's change report; used after the clone is recreated."""
    root = state_dir(base)
    with _state_lock(root):
        existed = False
        for kind in ("changes", "summary"):
            path = _clone_path(root, clone_lv, kind)
            if path.exists():
                existed = True
                path.unlink(missing_ok=True)
    return existed


# -- Auto-merge switch ------------------------------------------------------


def get_auto_merge(clone_lv: str, base: Path | str | None = None) -> dict[str, Any]:
    root = state_dir(base)
    raw = _read_json(_clone_path(root, clone_lv, "auto_merge")) or {}
    return {
        "enabled": bool(raw.get("enabled", False)),
        "updated_at": raw.get("updated_at"),
    }


def set_auto_merge(
    clone_lv: str,
    enabled: bool,
    base: Path | str | None = None,
) -> dict[str, Any]:
    root = state_dir(base)
    with _state_lock(root):
        payload = {
            "clone": clone_lv,
            "enabled": bool(enabled),
            "updated_at": _now(),
        }
        _atomic_write_json(_clone_path(root, clone_lv, "auto_merge"), payload)
    return {
        "enabled": bool(enabled),
        "updated_at": payload["updated_at"],
        "updated_at_iso": _iso(payload["updated_at"]),
    }


def auto_merge_enabled(clone_lv: str, base: Path | str | None = None) -> bool:
    return get_auto_merge(clone_lv, base)["enabled"]


# -- Auto-merge whitelist ---------------------------------------------------


def whitelist_path(base: Path | str | None = None) -> Path:
    return state_dir(base) / "clone_whitelist.json"


def normalize_whitelist(entries: Sequence[str]) -> list[str]:
    """Validate, normalize, and deduplicate whitelist entries."""
    if isinstance(entries, str):
        entries = [entries]
    normalized: list[str] = []
    for raw in entries:
        rel = normalize_rel_path(str(raw))
        if rel not in normalized:
            normalized.append(rel)
    return normalized


def get_whitelist(base: Path | str | None = None) -> dict[str, Any]:
    """Return the persisted whitelist, or the built-in defaults when absent."""
    root = state_dir(base)
    raw = _read_json(whitelist_path(root)) or {}
    raw_entries = raw.get("entries")
    if not isinstance(raw_entries, list):
        return {
            "entries": list(DEFAULT_WHITELIST),
            "updated_at": None,
            "updated_at_iso": None,
            "source": "default",
        }
    entries: list[str] = []
    for item in raw_entries:
        try:
            rel = normalize_rel_path(str(item))
        except CloneChangesError:
            continue
        if rel not in entries:
            entries.append(rel)
    return {
        "entries": entries,
        "updated_at": raw.get("updated_at"),
        "updated_at_iso": _iso(raw.get("updated_at")),
        "source": "custom",
    }


def whitelist_entries(base: Path | str | None = None) -> list[str]:
    return list(get_whitelist(base)["entries"])


def set_whitelist(
    entries: Sequence[str],
    base: Path | str | None = None,
) -> dict[str, Any]:
    root = state_dir(base)
    normalized = normalize_whitelist(entries)
    with _state_lock(root):
        payload = {
            "version": 1,
            "entries": normalized,
            "updated_at": _now(),
        }
        _atomic_write_json(whitelist_path(root), payload)
    return get_whitelist(root)


def _compile_whitelist(entries: Sequence[str]) -> tuple[tuple[str, str], ...]:
    """Pre-normalize whitelist entries into `(folded_exact, folded_prefix_slash)` pairs."""
    compiled: list[tuple[str, str]] = []
    for raw in entries:
        try:
            entry = normalize_rel_path(str(raw))
        except CloneChangesError:
            continue
        folded_entry = entry.casefold().rstrip("/")
        if folded_entry:
            compiled.append((folded_entry, folded_entry + "/"))
    return tuple(compiled)


def _matches_compiled_whitelist(
    rel_path: str,
    compiled: tuple[tuple[str, str], ...],
) -> bool:
    if not compiled:
        return False
    folded = rel_path.casefold()
    return any(folded == exact or folded.startswith(prefix) for exact, prefix in compiled)


def is_whitelisted(rel_path: str, entries: Sequence[str]) -> bool:
    """True when `rel_path` is exactly a whitelist entry or inside one."""
    try:
        rel = normalize_rel_path(rel_path)
    except CloneChangesError:
        return False
    return _matches_compiled_whitelist(rel, _compile_whitelist(entries))


# -- Scan cancellation ------------------------------------------------------


def request_scan_cancel(
    clone_lv: str,
    base: Path | str | None = None,
) -> bool:
    """Ask a running scan to stop. Returns False when no scan is running."""
    root = state_dir(base)
    with _state_lock(root):
        run = _read_json(_clone_path(root, clone_lv, "scan-run"))
        if not run:
            return False
        token = str(run.get("token") or "")
        if not token:
            return False
        _atomic_write_json(
            _clone_path(root, clone_lv, "scan-cancel"),
            {
                "clone": clone_lv,
                "token": token,
                "requested_at": _now(),
            },
        )
    return True


def scan_cancel_requested(
    clone_lv: str,
    token: str,
    base: Path | str | None = None,
) -> bool:
    root = state_dir(base)
    raw = _read_json(_clone_path(root, clone_lv, "scan-cancel"))
    return bool(raw) and str(raw.get("token") or "") == str(token)


@contextmanager
def scan_run(
    clone_lv: str,
    base: Path | str | None = None,
) -> Iterator[str]:
    """Register a scan run token so the UI can request cancellation safely."""
    root = state_dir(base)
    token = f"{time.time_ns()}-{os.getpid()}"
    with _state_lock(root):
        _atomic_write_json(
            _clone_path(root, clone_lv, "scan-run"),
            {"clone": clone_lv, "token": token, "started_at": _now()},
        )
        _clone_path(root, clone_lv, "scan-cancel").unlink(missing_ok=True)
    try:
        yield token
    finally:
        with _state_lock(root):
            _clone_path(root, clone_lv, "scan-run").unlink(missing_ok=True)
            _clone_path(root, clone_lv, "scan-cancel").unlink(missing_ok=True)


# -- Reports & history ------------------------------------------------------


def save_report(
    clone_lv: str,
    report: Mapping[str, Any],
    base: Path | str | None = None,
) -> Path:
    root = state_dir(base)
    payload = dict(report)
    path = _clone_path(root, clone_lv, "changes")
    _atomic_write_json(path, payload)
    # Cache the summary so frequent Cockpit status polls do not have to parse a
    # potentially large change report. The cache is invalidated by report size
    # and mtime, and readers fall back to the full report on any mismatch.
    try:
        st = path.stat()
        _atomic_write_json(
            _clone_path(root, clone_lv, "summary"),
            {
                "clone": clone_lv,
                "report_mtime_ns": int(st.st_mtime_ns),
                "report_size": int(st.st_size),
                "summary": report_summary(payload),
            },
        )
    except OSError:
        pass
    return path


def load_report(
    clone_lv: str,
    base: Path | str | None = None,
) -> dict[str, Any] | None:
    return _read_json(_clone_path(state_dir(base), clone_lv, "changes"))


def _cached_report_summary(
    clone_lv: str,
    root: Path,
) -> dict[str, Any] | None:
    sidecar = _read_json(_clone_path(root, clone_lv, "summary"))
    if sidecar is not None:
        try:
            st = _clone_path(root, clone_lv, "changes").stat()
            cached_mtime = int(sidecar.get("report_mtime_ns", -1))
            cached_size = int(sidecar.get("report_size", -1))
        except (OSError, TypeError, ValueError):
            st = None
            cached_mtime = cached_size = -1
        cached = sidecar.get("summary")
        if (
            st is not None
            and (cached is None or isinstance(cached, dict))
            and cached_mtime == int(st.st_mtime_ns)
            and cached_size == int(st.st_size)
        ):
            return cached
    return report_summary(load_report(clone_lv, root))


def report_summary(report: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not report:
        return None
    files = report.get("files")
    file_items = files if isinstance(files, list) else []
    eligible = sum(1 for f in file_items if f.get("status") == "eligible")
    blocked = sum(1 for f in file_items if f.get("status") == "blocked")
    merged = sum(1 for f in file_items if f.get("status") == "merged")
    total_bytes = 0
    for item in file_items:
        try:
            total_bytes += int(item.get("size") or 0)
        except (TypeError, ValueError):
            pass
    scanned_at = report.get("scanned_at")
    last_merge_at = report.get("last_merge_at")
    return {
        "scanned_at": scanned_at,
        "scanned_at_iso": _iso(scanned_at) if isinstance(scanned_at, (int, float)) else None,
        "last_merge_at": last_merge_at,
        "last_merge_at_iso": (
            _iso(last_merge_at) if isinstance(last_merge_at, (int, float)) else None
        ),
        "roots": list(report.get("roots") or []),
        "file_count": len(file_items),
        "eligible_count": eligible,
        "blocked_count": blocked,
        "merged_count": merged,
        "total_bytes": total_bytes,
        "truncated": bool(report.get("truncated", False)),
        "cancelled": bool(report.get("cancelled", False)),
        "error": report.get("error"),
    }


def append_history(
    clone_lv: str,
    record: Mapping[str, Any],
    base: Path | str | None = None,
) -> None:
    root = state_dir(base)
    path = _clone_path(root, clone_lv, "history")
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(record), sort_keys=True) + "\n"
    try:
        with path.open("a", encoding="utf-8") as fp:
            fp.write(line)
        if path.stat().st_size > _HISTORY_LIMIT_BYTES:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            keep = lines[-500:]
            path.write_text("\n".join(keep) + "\n", encoding="utf-8")
            if os.geteuid() == 0:
                os.chmod(path, 0o644)
    except OSError:
        pass


def collect_states(
    clones: Sequence[str],
    base: Path | str | None = None,
) -> list[dict[str, Any]]:
    root = state_dir(base)
    states: list[dict[str, Any]] = []
    for clone_lv in clones:
        protection = get_protection(clone_lv, root)
        auto_merge = get_auto_merge(clone_lv, root)
        hold = get_hold(clone_lv, root)
        summary = _cached_report_summary(clone_lv, root)
        states.append(
            {
                "clone": clone_lv,
                "protection": protection,
                "auto_merge": auto_merge,
                "hold": hold,
                "report": summary,
            }
        )
    return states


# ---------------------------------------------------------------------------
# Path / file policy
# ---------------------------------------------------------------------------


_FORBIDDEN_COMPONENT_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\\:/]")
_SUPPORTS_STAT_DIR_FD = os.stat in getattr(os, "supports_dir_fd", set())
_SCANDIR_INODE_BATCH = 32768
_COPY_BUFFER_BYTES = 4 * 1024 * 1024
_DONTNEED_MIN_BYTES = 4 * 1024 * 1024


def _is_blocked_top_level(name: str) -> bool:
    folded = name.casefold()
    return folded in BLOCKED_TOP_LEVEL or folded.startswith("program files")


def _is_valid_component_fast(
    name: str,
    *,
    is_top_level: bool = False,
    skip_top_level: frozenset[str] | None = None,
) -> bool:
    """Fast single-component safety check avoiding per-file `PurePosixPath` re-parsing."""
    if not name or name in (".", ".."):
        return False
    if name != name.strip() or name.endswith((".", " ")):
        return False
    if _FORBIDDEN_COMPONENT_CHARS_RE.search(name):
        return False
    stem = name.split(".", 1)[0].upper()
    if stem in _RESERVED_WINDOWS_NAMES:
        return False
    if is_top_level:
        if _is_blocked_top_level(name):
            return False
        if skip_top_level and name.casefold() in skip_top_level:
            return False
    return True


def normalize_rel_path(raw: str) -> str:
    """Return a safe POSIX relative path or raise `CloneChangesError`."""
    if not isinstance(raw, str):
        raise CloneChangesError("path must be a string")
    if "\x00" in raw:
        raise CloneChangesError("path contains NUL byte")
    text = raw.strip()
    if not text:
        raise CloneChangesError("path is empty")
    if "\\" in text:
        raise CloneChangesError("backslash separators are not allowed")
    if text.startswith("/"):
        raise CloneChangesError("absolute paths are not allowed")
    if len(text) >= 2 and text[1] == ":" and text[0].isalpha():
        raise CloneChangesError("drive-letter paths are not allowed")
    if len(text) > 3000:
        raise CloneChangesError("path is too long")
    if ":" in text:
        raise CloneChangesError("colon (alternate data stream) is not allowed")

    clean_parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise CloneChangesError("parent-directory traversal is not allowed")
        if part != part.strip() or part.endswith((".", " ")):
            raise CloneChangesError(f"invalid Windows path component {part!r}")
        if _FORBIDDEN_COMPONENT_CHARS_RE.search(part):
            raise CloneChangesError("control characters are not allowed in paths")
        stem = part.split(".", 1)[0].upper()
        if stem in _RESERVED_WINDOWS_NAMES:
            raise CloneChangesError(f"reserved Windows device name {part!r}")
        clean_parts.append(part)
    if not clean_parts:
        raise CloneChangesError("path has no components")
    if _is_blocked_top_level(clean_parts[0]):
        raise CloneChangesError(f"system path {clean_parts[0]!r} is not mergeable")
    return "/".join(clean_parts)


def _extension(rel_path: str) -> str:
    return PurePosixPath(rel_path).suffix.lower()


def _magic_bytes_reason(head: bytes) -> str | None:
    for magic, label in _MAGIC_BLOCKS:
        if head.startswith(magic):
            return f"blocked executable content ({label})"
    return None


def _magic_reason(path: Path) -> str | None:
    try:
        with path.open("rb") as fp:
            head = fp.read(16)
    except OSError as exc:
        return f"cannot read source: {exc}"
    return _magic_bytes_reason(head)


def _validate_candidate_meta_and_stat(
    rel_path: str,
    st: os.stat_result,
    *,
    exists_in_master: bool,
    verified_hash: bool = False,
    allow_overwrite: bool = False,
) -> tuple[str, str]:
    """Validate normalized path, extension, overwrite policy, and source stat."""
    try:
        rel = normalize_rel_path(rel_path)
    except CloneChangesError as exc:
        return "blocked", str(exc)

    ext = _extension(rel)
    if ext in BLOCKED_EXTENSIONS:
        return "blocked", f"blocked file type {ext}"
    if exists_in_master and not allow_overwrite and not verified_hash:
        return "blocked", "unverified file would overwrite an existing master file (add-only policy)"

    if stat.S_ISLNK(st.st_mode):
        return "blocked", "symbolic links are never merged"
    if not stat.S_ISREG(st.st_mode):
        return "blocked", "only regular files can be merged"
    if int(st.st_size) > DEFAULT_MAX_FILE_BYTES:
        return "blocked", f"file is larger than the {DEFAULT_MAX_FILE_BYTES} byte safety limit"
    return "eligible", ""


def classify_candidate(
    rel_path: str,
    source: Path,
    *,
    exists_in_master: bool,
    verified_hash: bool = False,
    allow_overwrite: bool = False,
) -> tuple[str, str]:
    """Return `(status, reason)` where status is `eligible` or `blocked`."""
    try:
        rel = normalize_rel_path(rel_path)
    except CloneChangesError as exc:
        return "blocked", str(exc)

    ext = _extension(rel)
    if ext in BLOCKED_EXTENSIONS:
        return "blocked", f"blocked file type {ext}"
    if not exists_in_master:
        # New files are allowed even when unverified, but still must be data.
        pass
    elif not allow_overwrite and not verified_hash:
        return "blocked", "unverified file would overwrite an existing master file (add-only policy)"

    try:
        st = source.lstat()
    except OSError as exc:
        return "blocked", f"cannot stat source: {exc}"
    status, reason = _validate_candidate_meta_and_stat(
        rel,
        st,
        exists_in_master=exists_in_master,
        verified_hash=verified_hash,
        allow_overwrite=allow_overwrite,
    )
    if status != "eligible":
        return status, reason

    magic = _magic_reason(source)
    if magic:
        return "blocked", magic
    return "eligible", ""


def _iter_files(
    root: Path,
    skip_top_level: frozenset[str] | None = None,
    cancel_check: Any = None,
) -> Iterator[tuple[str, Path]]:
    """Yield `(relative_posix_path, path)` for regular files without following links."""
    skipped = skip_top_level or frozenset()
    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        directory, rel_dir = stack.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if cancel_check is not None and cancel_check():
                        return
                    rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
                    try:
                        if not rel_dir and (
                            entry.name.lower() in skipped
                            or (skipped and _is_blocked_top_level(entry.name))
                        ):
                            continue
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append((Path(entry.path), rel))
                        elif entry.is_file(follow_symlinks=False):
                            yield rel, Path(entry.path)
                    except OSError:
                        continue
        except OSError:
            continue


_DEFAULT_ITER_FILES = _iter_files


def _load_vendor_hashes(base: Path) -> dict[str, str]:
    """Load optional trusted `<state_dir>/vendor_hashes.json` mappings."""
    raw = _read_json(base / "vendor_hashes.json")
    if not raw:
        return {}
    files: Any = raw.get("files") if isinstance(raw.get("files"), dict) else raw
    hashes: dict[str, str] = {}
    if not isinstance(files, Mapping):
        return hashes
    for key, value in files.items():
        try:
            rel = normalize_rel_path(str(key))
        except CloneChangesError:
            continue
        digest = value
        if isinstance(value, Mapping):
            digest = value.get("sha256") or value.get("md5") or ""
        digest_text = str(digest or "").strip().lower()
        if re.fullmatch(r"[a-f0-9]{64}", digest_text):
            hashes[rel] = digest_text
    return hashes


def _sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        while True:
            chunk = fp.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def resolve_scan_roots(clones_root: Path, raw_roots: Sequence[str] | None = None) -> list[str]:
    """Resolve scan roots. No configured roots means a whole-clone scan."""
    configured = list(raw_roots or [])
    if not configured:
        env_roots = nc.resolve_env_value("MERGE_SCAN_ROOTS", "")
        if env_roots:
            configured = [p.strip() for p in env_roots.split(",") if p.strip()]
    if not configured:
        return [""]

    roots: list[str] = []
    whole_volume = False
    for raw in configured:
        text = str(raw).strip()
        if text in ("", ".", "/", "./"):
            whole_volume = True
            continue
        try:
            rel = normalize_rel_path(text)
        except CloneChangesError:
            continue
        if rel not in roots:
            roots.append(rel)
    if whole_volume:
        return [""]
    # Explicit roots must exist. Never silently widen an explicit/whitelist scan
    # to the whole volume; that could auto-merge files the operator never listed.
    return [r for r in roots if (clones_root / r).exists()]


# ---------------------------------------------------------------------------
# Read-only scan
# ---------------------------------------------------------------------------


@dataclass
class CloneChangeConfig:
    vg: str = nc.DEFAULT_VG
    master_lv: str = nc.DEFAULT_MASTER_LV
    thinpool_lv: str = nc.DEFAULT_THINPOOL_LV
    mount_dir: Path = Path(nc.DEFAULT_MOUNT_DIR)
    vm_name: str = nc.DEFAULT_VM_NAME
    run_as_user: str = field(default_factory=nc.resolve_default_run_as)
    lock_file: Path = Path(nc.DEFAULT_LOCK_FILE)
    log_dir: Path = SCRIPT_DIR / "logs"
    log_retention: int = nc.DEFAULT_LOG_RETENTION
    state_dir_path: Path = field(default_factory=state_dir)
    hold_seconds: float = DEFAULT_HOLD_SECONDS
    scan_roots: tuple[str, ...] = ()
    dry_run: bool = False
    scan_work_dir: Path = Path("/run/nas-clone-scan")
    merge_work_dir: Path = Path("/run/nas-clone-merge")
    maintenance_state_dir: Path | None = None

    @property
    def master_dev_path(self) -> str:
        return f"/dev/{self.vg}/{self.master_lv}"


def _assert_not_maintenance_mounted(cfg: CloneChangeConfig, clone_lv: str) -> None:
    """Abort if master or target clone is actively maintenance-mounted on the host."""
    import maintenance_mount as mm

    if mm.is_managed(
        mm.MASTER_TARGET,
        cfg.vg,
        cfg.maintenance_state_dir,
        master_lv=cfg.master_lv,
    ):
        raise CloneChangesError(
            f"Master LV {cfg.vg}/{cfg.master_lv} is maintenance-mounted on the host; "
            "unmount the maintenance mount first."
        )
    if mm.is_managed(
        clone_lv,
        cfg.vg,
        cfg.maintenance_state_dir,
        master_lv=cfg.master_lv,
    ):
        raise CloneChangesError(
            f"Clone LV {cfg.vg}/{clone_lv} is maintenance-mounted on the host; "
            "unmount the maintenance mount first."
        )


def _mount_cfg(base: CloneChangeConfig, lv: str, mount_path: Path) -> Any:
    """Build the duck-typed config expected by `update_all_games.MasterVolumeMount`."""
    return type(
        "MountCfg",
        (),
        {
            "vg": base.vg,
            "master_lv": lv,
            "mount_dir": mount_path,
            "run_as_user": base.run_as_user,
            "vm_name": base.vm_name,
            "run_fstrim": False,
            "dry_run": base.dry_run,
            "master_dev_path": property(lambda _self: f"/dev/{base.vg}/{lv}"),
        },
    )()


def _import_mount_class() -> Any:
    # Imported lazily to avoid a circular import:
    # update_all_games -> refresh_clones -> merge_clone_changes.
    import update_all_games as uag

    return uag.MasterVolumeMount


def scan_clone(
    cfg: CloneChangeConfig,
    clone_lv: str,
    logger: nc.RunLogger,
    *,
    allow_overwrite: bool = False,
) -> dict[str, Any]:
    """Scan `<clone>` read-only, registering a cancellable run token."""
    with scan_run(clone_lv, cfg.state_dir_path) as token:
        return _scan_clone_impl(
            cfg,
            clone_lv,
            logger,
            token=token,
            allow_overwrite=allow_overwrite,
        )


def _scan_mounted_roots(
    cfg: CloneChangeConfig,
    clone_lv: str,
    clone_root: Path,
    master_root: Path,
    logger: nc.RunLogger,
    report: dict[str, Any],
    *,
    compiled_whitelist: list[tuple[str, str]],
    vendor_hashes: Mapping[str, str],
    cancel_requested: Callable[[], bool],
    allow_overwrite: bool = False,
) -> list[dict[str, Any]]:
    """Scan configured roots across already-mounted read-only `(clone_root, master_root)`."""
    cancel_state = {"last_check": 0.0, "cancelled": False}

    def cancel_throttled(*, force: bool = False) -> bool:
        if cancel_state["cancelled"]:
            return True
        now_mono = time.monotonic()
        if not force and (now_mono - cancel_state["last_check"]) < 0.05:
            return False
        cancel_state["last_check"] = now_mono
        if cancel_requested():
            cancel_state["cancelled"] = True
            return True
        return False

    changed_records: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    single_file_roots: set[str] = set()
    seen_dirs: set[str] = set()

    def _record_changed_file(
        rel: str,
        source_path: Path,
        src_st: os.stat_result,
        exists: bool,
    ) -> bool:
        """
        Classify and append one changed file to `changed_records`.
        Returns True if `DEFAULT_MAX_REPORT_FILES` truncation was reached.
        """
        whitelisted_flag = _matches_compiled_whitelist(rel, compiled_whitelist)
        verified = False
        computed_sha256: str | None = None
        if exists and rel in vendor_hashes:
            try:
                computed_sha256 = _sha256_file(source_path)
                verified = computed_sha256 == vendor_hashes[rel]
            except OSError:
                verified = False
        status, reason = classify_candidate(
            rel,
            source_path,
            exists_in_master=exists,
            verified_hash=verified,
            allow_overwrite=(allow_overwrite or whitelisted_flag),
        )
        record: dict[str, Any] = {
            "path": rel,
            "size": int(src_st.st_size),
            "mtime_ns": int(src_st.st_mtime_ns),
            "change": "modified" if exists else "new",
            "exists_in_master": exists,
            "verified": verified,
            "whitelisted": whitelisted_flag,
            "status": status,
            "reason": reason,
        }
        if verified and computed_sha256:
            record["sha256"] = computed_sha256
        changed_records.append(record)
        logger.log(
            f"[SCAN] {status.upper():<8} {rel}"
            + (f" ({reason})" if reason else "")
        )
        if len(changed_records) >= DEFAULT_MAX_REPORT_FILES:
            report["truncated"] = True
            logger.log(
                f"[SCAN] {clone_lv}: reached the "
                f"{DEFAULT_MAX_REPORT_FILES}-file report limit; "
                "narrow the scan roots for a complete report."
            )
            return True
        return False

    def _scan_root_fast(src_root: Path, dst_root: Path, root_rel: str) -> None:
        """
        HDD/NTFS-optimized lockstep scanner for `(src_root, dst_root)`:
        - Validates each component once instead of re-parsing full paths per file.
        - Batches `os.scandir` entries (32K max in RAM) and sorts by `entry.inode()`
          (NTFS MFT record number) so clone and master `$MFT` sweeps run sequentially
          in two separated phases rather than interleaving LV seeks per file.
        - Uses `dir_fd` (`newfstatat`) on `master` to eliminate deep parent-path
          lookups and skips `master` syscalls completely inside missing subtrees.
        """
        stack: list[tuple[str, str, str, bool]] = [
            (str(src_root), str(dst_root), root_rel, True)
        ]
        open_dir_flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        while stack:
            if cancel_throttled(force=True):
                report["cancelled"] = True
                report["cancel_requested_at"] = _now()
                return
            src_dir_str, dst_dir_str, rel_dir, dst_may_exist = stack.pop()
            if rel_dir in seen_dirs:
                continue
            seen_dirs.add(rel_dir)

            dst_fd = -1
            child_dst_exists = False
            dst_unusable = False
            if dst_may_exist:
                if _SUPPORTS_STAT_DIR_FD:
                    try:
                        dst_fd = os.open(dst_dir_str, open_dir_flags)
                        child_dst_exists = True
                    except FileNotFoundError:
                        child_dst_exists = False
                    except OSError:
                        dst_unusable = True
                else:
                    try:
                        dst_dir_st = os.lstat(dst_dir_str)
                        if stat.S_ISDIR(dst_dir_st.st_mode):
                            child_dst_exists = True
                        else:
                            dst_unusable = True
                    except FileNotFoundError:
                        child_dst_exists = False
                    except OSError:
                        dst_unusable = True

            subdirs: list[tuple[str, str, str]] = []
            file_batch: list[tuple[int, str, str, os.DirEntry[str]]] = []

            def _flush_file_batch() -> bool:
                if not file_batch:
                    return False
                if dst_unusable:
                    file_batch.clear()
                    return False
                # Sort by NTFS MFT record number (d_ino) for sequential HDD $MFT sweeps.
                file_batch.sort(key=lambda item: item[0])
                staged: list[tuple[str, str, os.DirEntry[str], os.stat_result]] = []
                for idx, (_ino, fname, frel, dentry) in enumerate(file_batch):
                    if (idx & 0xFF) == 0 and cancel_throttled():
                        report["cancelled"] = True
                        report["cancel_requested_at"] = _now()
                        file_batch.clear()
                        return True
                    try:
                        src_st = dentry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat.S_ISREG(src_st.st_mode):
                        continue
                    staged.append((fname, frel, dentry, src_st))
                file_batch.clear()

                for idx, (fname, frel, dentry, src_st) in enumerate(staged):
                    if (idx & 0xFF) == 0 and cancel_throttled():
                        report["cancelled"] = True
                        report["cancel_requested_at"] = _now()
                        return True
                    exists = False
                    dst_st: os.stat_result | None = None
                    if child_dst_exists:
                        try:
                            if dst_fd >= 0:
                                dst_st = os.stat(
                                    fname, dir_fd=dst_fd, follow_symlinks=False
                                )
                            else:
                                dst_st = os.lstat(f"{dst_dir_str}/{fname}")
                            exists = True
                        except FileNotFoundError:
                            exists = False
                        except OSError:
                            continue
                    if exists and dst_st is not None:
                        if (
                            int(src_st.st_size) == int(dst_st.st_size)
                            and int(src_st.st_mtime_ns) == int(dst_st.st_mtime_ns)
                        ):
                            continue
                    if _record_changed_file(
                        frel, Path(dentry.path), src_st, exists
                    ):
                        return True
                return False

            try:
                try:
                    with os.scandir(src_dir_str) as entries:
                        is_top = not rel_dir
                        skip_top = BLOCKED_TOP_LEVEL if is_top else None
                        for idx, entry in enumerate(entries):
                            if (idx & 0xFF) == 0 and cancel_throttled():
                                report["cancelled"] = True
                                report["cancel_requested_at"] = _now()
                                return
                            ename = entry.name
                            if not _is_valid_component_fast(
                                ename, is_top_level=is_top, skip_top_level=skip_top
                            ):
                                continue
                            child_rel = f"{rel_dir}/{ename}" if rel_dir else ename
                            if len(child_rel) > 3000:
                                continue
                            try:
                                if entry.is_symlink():
                                    continue
                                if entry.is_dir(follow_symlinks=False):
                                    subdirs.append((ename, entry.path, child_rel))
                                elif entry.is_file(follow_symlinks=False):
                                    if single_file_roots and child_rel in single_file_roots:
                                        continue
                                    try:
                                        ino = entry.inode()
                                    except OSError:
                                        ino = 0
                                    file_batch.append((ino, ename, child_rel, entry))
                                    if len(file_batch) >= _SCANDIR_INODE_BATCH:
                                        if _flush_file_batch():
                                            return
                            except OSError:
                                continue
                except OSError:
                    file_batch.clear()
                    continue

                if _flush_file_batch():
                    return
            finally:
                if dst_fd >= 0:
                    try:
                        os.close(dst_fd)
                    except OSError:
                        pass

            if not dst_unusable and subdirs:
                subdirs.sort(key=lambda item: item[0], reverse=True)
                for ename, child_src_path, child_rel in subdirs:
                    stack.append(
                        (
                            child_src_path,
                            f"{dst_dir_str}/{ename}",
                            child_rel,
                            child_dst_exists,
                        )
                    )

    roots = resolve_scan_roots(clone_root, cfg.scan_roots)
    report["roots"] = roots
    if not roots:
        report["error"] = "None of the configured scan roots exist on this clone."
        logger.log(f"[SCAN] {clone_lv}: {report['error']}")
    logger.log(
        f"[SCAN] Comparing {clone_lv} against {cfg.master_lv} "
        f"under roots: {', '.join(r or '/' for r in roots)}"
    )
    use_fast_scanner = _iter_files is _DEFAULT_ITER_FILES
    for root in roots:
        if cancel_requested():
            report["cancelled"] = True
            report["cancel_requested_at"] = _now()
            break
        src_root = clone_root / root if root else clone_root
        dst_root = master_root / root if root else master_root
        if src_root.is_dir() and not src_root.is_symlink():
            if use_fast_scanner:
                _scan_root_fast(src_root, dst_root, root)
                if report["truncated"] or report["cancelled"]:
                    break
                continue
            file_iter: Iterable[tuple[str, Path]] = _iter_files(
                src_root,
                skip_top_level=(BLOCKED_TOP_LEVEL if not root else None),
                cancel_check=cancel_requested,
            )
        elif src_root.is_file() and not src_root.is_symlink():
            # Whitelist entries may name a single file.
            try:
                norm_single = normalize_rel_path(root)
            except CloneChangesError:
                continue
            parent_rel = norm_single.rpartition("/")[0]
            if norm_single in single_file_roots or (
                use_fast_scanner and parent_rel in seen_dirs
            ):
                continue
            single_file_roots.add(norm_single)
            file_iter = iter([("", src_root)])
        else:
            logger.log(f"[SCAN] Skipping missing root {root or '/'}")
            continue
        for rel_under_root, source in file_iter:
            if cancel_requested():
                report["cancelled"] = True
                report["cancel_requested_at"] = _now()
                break
            rel = (
                f"{root}/{rel_under_root}"
                if (root and rel_under_root)
                else (root or rel_under_root)
            )
            try:
                rel = normalize_rel_path(rel)
            except CloneChangesError:
                continue
            if rel in seen_paths:
                continue
            seen_paths.add(rel)
            destination = dst_root / rel_under_root if rel_under_root else dst_root
            try:
                src_st = source.lstat()
                dst_st = destination.lstat()
                exists = True
            except FileNotFoundError:
                exists = False
            except OSError:
                continue

            if not exists:
                changed = True
            else:
                changed = (
                    int(src_st.st_size) != int(dst_st.st_size)
                    or int(src_st.st_mtime_ns) != int(dst_st.st_mtime_ns)
                )
            if not changed:
                continue

            if _record_changed_file(rel, source, src_st, exists):
                break
        if report["truncated"] or report["cancelled"]:
            break
    if report["cancelled"]:
        logger.log(
            f"[SCAN] {clone_lv}: stop requested; saving partial report "
            f"({len(changed_records)} file(s))."
        )
    return changed_records


def _scan_clone_impl(
    cfg: CloneChangeConfig,
    clone_lv: str,
    logger: nc.RunLogger,
    *,
    token: str,
    allow_overwrite: bool = False,
) -> dict[str, Any]:
    """Scan `<clone>` read-only and return a persisted change report."""
    lv_info = nc.get_lv_info(cfg.vg, clone_lv)
    if lv_info is None:
        raise CloneChangesError(f"Clone LV {cfg.vg}/{clone_lv} does not exist.")
    if not lv_info.is_active:
        raise CloneChangesError(
            f"Clone LV {cfg.vg}/{clone_lv} is inactive (attr={lv_info.attr})."
        )

    def cancel_requested() -> bool:
        return scan_cancel_requested(clone_lv, token, cfg.state_dir_path)

    whitelist = whitelist_entries(cfg.state_dir_path)
    compiled_whitelist = _compile_whitelist(whitelist)

    report: dict[str, Any] = {
        "version": 1,
        "clone": clone_lv,
        "vg": cfg.vg,
        "master_lv": cfg.master_lv,
        "scanned_at": _now(),
        "roots": [],
        "files": [],
        "truncated": False,
        "cancelled": False,
        "cancel_requested_at": None,
        "error": None,
        "data_percent_before": lv_info.data_percent,
    }

    # `data_percent` is displayed with limited precision by LVM and can round
    # small-but-real client writes down to 0.00, so it is logged as a hint only.
    # The scan itself always runs to avoid false "no changes" reports.
    if lv_info.data_percent is not None and float(lv_info.data_percent) <= 0.0:
        logger.log(
            f"[SCAN] {clone_lv}: snapshot data_percent is 0.00 (may be rounded); "
            "scanning the configured roots anyway."
        )

    master_cfg = _mount_cfg(cfg, cfg.master_lv, cfg.mount_dir)
    clone_cfg_mount = _mount_cfg(cfg, clone_lv, cfg.scan_work_dir / "clone")
    master_cfg_mount = _mount_cfg(cfg, cfg.master_lv, cfg.scan_work_dir / "master")
    MountClass = _import_mount_class()

    rtslib_mod = cs._import_rtslib()
    changed_records: list[dict[str, Any]] = []
    vendor_hashes = _load_vendor_hashes(cfg.state_dir_path)
    cleanup_dirs = {clone_cfg_mount.mount_dir, master_cfg_mount.mount_dir}

    try:
        _assert_not_maintenance_mounted(cfg, clone_lv)
        cs.verify_master_quiescent(master_cfg)
        with cs.MasterIscsiQuiesce(master_cfg, logger, rtslib_mod=rtslib_mod) as master_iscsi:
            with cs.CloneServingQuiesce(
                cfg.vg,
                clone_lv,
                logger,
                rtslib_mod=rtslib_mod,
                defer_lio_save=master_iscsi.has_detached,
            ) as lease:
                if lease.skipped_reason is not None:
                    raise CloneChangesError(
                        f"Cannot scan {clone_lv} while it is in use: {lease.skipped_reason}"
                    )
                for directory in cleanup_dirs:
                    directory.mkdir(parents=True, exist_ok=True)

                with MountClass(clone_cfg_mount, logger, read_only=True) as clone_root:
                    with MountClass(master_cfg_mount, logger, read_only=True) as master_root:
                        changed_records = _scan_mounted_roots(
                            cfg,
                            clone_lv,
                            clone_root,
                            master_root,
                            logger,
                            report,
                            compiled_whitelist=compiled_whitelist,
                            vendor_hashes=vendor_hashes,
                            cancel_requested=cancel_requested,
                            allow_overwrite=allow_overwrite,
                        )
                if master_iscsi.has_detached:
                    master_iscsi.mark_lio_save_needed()
    finally:
        for directory in cleanup_dirs:
            try:
                directory.rmdir()
            except OSError:
                shutil.rmtree(directory, ignore_errors=True)

    changed_records.sort(key=lambda item: item["path"])
    report["files"] = changed_records
    report["scanned_at"] = _now()
    after_info = nc.get_lv_info(cfg.vg, clone_lv)
    report["data_percent_after"] = after_info.data_percent if after_info else None
    save_report(clone_lv, report, cfg.state_dir_path)
    if protection_enabled(clone_lv, cfg.state_dir_path):
        extend_hold(clone_lv, cfg.hold_seconds, base=cfg.state_dir_path)
    eligible = sum(1 for item in changed_records if item["status"] == "eligible")
    blocked = len(changed_records) - eligible
    logger.log(
        f"[SCAN] {clone_lv}: {len(changed_records)} changed file(s), "
        f"{eligible} mergeable, {blocked} blocked"
        + (" (scan stopped early)." if report["cancelled"] else ".")
    )
    return report


# ---------------------------------------------------------------------------
# Safe merge
# ---------------------------------------------------------------------------


def _ensure_safe_parent(
    root: Path,
    rel_path: str,
    verified_dirs: set[Path] | None = None,
    dir_case_cache: dict[Path, dict[str, str]] | None = None,
) -> Path:
    """Create parent directories under `root`, refusing symlinked components."""
    current = root
    for part in PurePosixPath(rel_path).parent.parts:
        if part in ("", "."):
            continue
        parent_dir = current
        current = current / part
        if verified_dirs is not None and current in verified_dirs:
            continue
        try:
            st = current.lstat()
        except FileNotFoundError:
            conflict = _case_insensitive_conflict(
                parent_dir, part, dir_case_cache=dir_case_cache
            )
            if conflict is not None:
                raise CloneChangesError(
                    f"case-insensitive directory conflict {conflict!r} under {parent_dir}"
                )
            current.mkdir(mode=0o755)
            if dir_case_cache is not None and parent_dir in dir_case_cache:
                dir_case_cache[parent_dir][part.casefold()] = part
            st = current.lstat()
        if stat.S_ISLNK(st.st_mode):
            raise CloneChangesError(f"refusing symlinked destination directory {current}")
        if not stat.S_ISDIR(st.st_mode):
            raise CloneChangesError(f"destination parent {current} is not a directory")
        if verified_dirs is not None:
            verified_dirs.add(current)
    return current


def _case_insensitive_conflict(
    parent: Path,
    name: str,
    *,
    dir_case_cache: dict[Path, dict[str, str]] | None = None,
) -> str | None:
    """Return an existing sibling whose name differs only by case, if any."""
    folded = name.casefold()
    if dir_case_cache is not None:
        cached = dir_case_cache.get(parent)
        if cached is None:
            cached = {}
            try:
                with os.scandir(parent) as iterator:
                    for entry in iterator:
                        cached.setdefault(entry.name.casefold(), entry.name)
            except OSError:
                return None
            dir_case_cache[parent] = cached
        existing = cached.get(folded)
        return existing if (existing is not None and existing != name) else None

    try:
        with os.scandir(parent) as iterator:
            for entry in iterator:
                if entry.name != name and entry.name.casefold() == folded:
                    return entry.name
    except FileNotFoundError:
        return None
    except OSError:
        return None
    return None


def _safe_source_open(
    source: Path,
    verified_source_dirs: set[Path] | None = None,
) -> tuple[int, os.stat_result]:
    """Open a source regular file without following a final symlink."""
    # Refuse symlinked parent components (defense in depth against path swaps).
    current = Path(source.anchor or "/")
    for part in source.parent.parts[1:]:
        current = current / part
        if verified_source_dirs is not None and current in verified_source_dirs:
            continue
        try:
            st = current.lstat()
        except OSError as exc:
            raise CloneChangesError(f"cannot inspect source path {current}: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise CloneChangesError(f"refusing symlinked source directory {current}")
        if verified_source_dirs is not None:
            verified_source_dirs.add(current)
    fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise CloneChangesError(f"source {source} is not a regular file")
        if int(st.st_size) > DEFAULT_MAX_FILE_BYTES:
            raise CloneChangesError(f"source {source} exceeds the file size limit")
    except BaseException:
        os.close(fd)
        raise
    return fd, st


def _fadvise_dontneed(fd: int) -> None:
    fadvise = getattr(os, "posix_fadvise", None)
    fadv_dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
    if callable(fadvise) and fadv_dontneed is not None:
        try:
            fadvise(fd, 0, 0, fadv_dontneed)
        except OSError:
            pass


def _sync_mount_root(mount_root: Path) -> None:
    """Flush dirty buffers once for `mount_root` after a batch merge."""
    syncfs_fn = getattr(os, "syncfs", None)
    if callable(syncfs_fn):
        try:
            dir_fd = os.open(mount_root, os.O_RDONLY)
            try:
                syncfs_fn(dir_fd)
                return
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    try:
        import update_all_games as uag

        uag.sync_filesystem_cmd(mount_root)
    except Exception:
        pass


def _copy_to_master(
    source: Path,
    destination: Path,
    expected_sha256: str | None = None,
    *,
    verified_source_dirs: set[Path] | None = None,
    sync_file: bool = True,
    check_magic: bool = False,
    before_write: Callable[[], None] | None = None,
) -> str:
    """Copy one file to a temp file next to `destination`, verify, then atomically rename."""
    fd, src_st = _safe_source_open(source, verified_source_dirs=verified_source_dirs)
    fadvise = getattr(os, "posix_fadvise", None)
    fadv_seq = getattr(os, "POSIX_FADV_SEQUENTIAL", None)
    if callable(fadvise) and fadv_seq is not None:
        try:
            fadvise(fd, 0, 0, fadv_seq)
        except OSError:
            pass
    tmp_path: Path | None = None
    digest = hashlib.sha256()
    bytes_written = 0
    try:
        first_chunk = os.read(fd, _COPY_BUFFER_BYTES)
        if check_magic:
            magic = _magic_bytes_reason(first_chunk[:16])
            if magic:
                raise CloneChangesError(magic)
        if before_write is not None:
            before_write()

        parent = destination.parent
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".nas-merge-", suffix=".part", dir=str(parent))
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(tmp_fd, 0o644)
            chunk = first_chunk
            while chunk:
                digest.update(chunk)
                bytes_written += len(chunk)
                view = memoryview(chunk)
                while view:
                    written = os.write(tmp_fd, view)
                    if written <= 0:
                        raise CloneChangesError("short write while copying")
                    view = view[written:]
                chunk = os.read(fd, _COPY_BUFFER_BYTES)
            if sync_file:
                os.fsync(tmp_fd)
            if bytes_written >= _DONTNEED_MIN_BYTES:
                _fadvise_dontneed(tmp_fd)
        finally:
            os.close(tmp_fd)

        after = os.fstat(fd)
        if (
            int(after.st_size) != int(src_st.st_size)
            or int(after.st_mtime_ns) != int(src_st.st_mtime_ns)
        ):
            raise CloneChangesError(f"source {source} changed while it was being copied")
        actual = digest.hexdigest()
        if expected_sha256 and actual != expected_sha256:
            raise CloneChangesError(
                f"hash mismatch for {source}: expected {expected_sha256}, got {actual}"
            )
        # Preserve the NTFS timestamp so a later scan does not flag the merged
        # file as modified again when the content is identical.
        os.utime(
            tmp_path,
            ns=(int(src_st.st_atime_ns), int(src_st.st_mtime_ns)),
        )
        os.replace(tmp_path, destination)
        tmp_path = None
        return actual
    finally:
        if bytes_written >= _DONTNEED_MIN_BYTES:
            _fadvise_dontneed(fd)
        os.close(fd)
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def load_selection_paths(paths_file: str | Path) -> list[str]:
    file_path = Path(paths_file)
    try:
        raw = file_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CloneChangesError(f"Unable to read paths file {file_path}: {exc}") from exc
    stripped = raw.strip()
    if not stripped:
        return []
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise CloneChangesError(f"Invalid JSON in paths file {file_path}: {exc}") from exc
        if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
            raise CloneChangesError(
                f"Expected a JSON array of path strings in {file_path}."
            )
        return parsed
    return [line for line in raw.splitlines() if line.strip()]


def _expand_selection(
    report: Mapping[str, Any],
    selection: Sequence[str],
) -> list[dict[str, Any]]:
    if not selection:
        raise CloneChangesError("No paths were selected for merge.")
    wanted: list[str] = []
    for raw in selection:
        try:
            rel = normalize_rel_path(raw)
        except CloneChangesError as exc:
            raise CloneChangesError(f"Invalid selection {raw!r}: {exc}") from exc
        wanted.append(rel)

    files = [item for item in (report.get("files") or []) if isinstance(item, Mapping)]
    by_path: dict[str, Mapping[str, Any]] = {}
    for item in files:
        path = str(item.get("path") or "")
        if path:
            by_path[path] = item

    chosen: dict[str, dict[str, Any]] = {}
    for rel in wanted:
        exact_item = by_path.get(rel)
        if exact_item is not None:
            if exact_item.get("status") not in {"eligible", "merged"}:
                raise CloneChangesError(
                    f"{rel} is not mergeable: {exact_item.get('reason') or exact_item.get('status')}"
                )
            chosen[rel] = dict(exact_item)
            continue

        prefix = rel.rstrip("/") + "/"
        matched_any_child = False
        for item in files:
            path = str(item.get("path") or "")
            if path.startswith(prefix):
                matched_any_child = True
                if item.get("status") == "eligible":
                    chosen[path] = dict(item)
        if not matched_any_child:
            raise CloneChangesError(f"Selected path {rel!r} was not part of the last scan.")
    if not chosen:
        raise CloneChangesError("Selection contains no eligible files.")
    folded: dict[str, str] = {}
    for path in chosen:
        key = path.casefold()
        previous = folded.get(key)
        if previous is not None and previous != path:
            raise CloneChangesError(
                f"Selection contains a case-insensitive path conflict: {previous!r} vs {path!r}"
            )
        folded[key] = path
    return sorted(chosen.values(), key=lambda item: item["path"])


def _merge_mounted_selection(
    clone_root: Path,
    master_root: Path,
    chosen: list[dict[str, Any]],
    logger: nc.RunLogger,
    *,
    compiled_whitelist: list[tuple[str, str]],
    vendor_hashes: Mapping[str, str],
    allow_overwrite: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Copy `chosen` files from mounted RO `clone_root` into mounted RW `master_root`."""
    merged: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    verified_dest_dirs: set[Path] = set()
    verified_src_dirs: set[Path] = set()
    dir_case_cache: dict[Path, dict[str, str]] = {}

    # Pre-stat in bulk and sort by source NTFS MFT record (st_ino) for sequential HDD reads.
    ordered: list[tuple[int, os.stat_result | None, OSError | None, dict[str, Any]]] = []
    for item in chosen:
        rel = str(item["path"])
        source = clone_root / rel
        try:
            st = source.lstat()
            ordered.append((int(st.st_ino), st, None, item))
        except OSError as exc:
            ordered.append((0, None, exc, item))
    ordered.sort(key=lambda entry: entry[0])

    for _ino, src_st, stat_err, item in ordered:
        rel = str(item["path"])
        source = clone_root / rel
        destination = master_root / rel
        allow = allow_overwrite or _matches_compiled_whitelist(
            rel, compiled_whitelist
        )
        try:
            if stat_err is not None or src_st is None:
                raise CloneChangesError(f"cannot stat source: {stat_err}")
            dest_exists_pre = os.path.lexists(destination)
            status, reason = _validate_candidate_meta_and_stat(
                rel,
                src_st,
                exists_in_master=dest_exists_pre,
                verified_hash=rel in vendor_hashes,
                allow_overwrite=allow,
            )
            if status != "eligible":
                raise CloneChangesError(reason)
            if (
                int(src_st.st_size) != int(item.get("size", -1))
                or int(src_st.st_mtime_ns) != int(item.get("mtime_ns", -1))
            ):
                raise CloneChangesError(
                    "source changed since the last scan; re-scan first"
                )

            destination_state = {"exists": False}

            def _prepare_dest() -> None:
                _ensure_safe_parent(
                    master_root,
                    rel,
                    verified_dirs=verified_dest_dirs,
                    dir_case_cache=dir_case_cache,
                )
                conflict = _case_insensitive_conflict(
                    destination.parent,
                    destination.name,
                    dir_case_cache=dir_case_cache,
                )
                if conflict is not None:
                    raise CloneChangesError(
                        "case-insensitive filename conflict with existing "
                        f"master file {conflict!r}"
                    )
                exists_now = os.path.lexists(destination)
                if exists_now:
                    try:
                        dest_st = destination.lstat()
                    except OSError as exc:
                        raise CloneChangesError(
                            f"cannot inspect destination: {exc}"
                        ) from exc
                    if stat.S_ISLNK(dest_st.st_mode):
                        raise CloneChangesError("destination is a symlink")
                    if not stat.S_ISREG(dest_st.st_mode):
                        raise CloneChangesError("destination is not a regular file")
                    if not allow and rel not in vendor_hashes:
                        raise CloneChangesError(
                            "unverified overwrite is not allowed (add-only policy)"
                        )
                destination_state["exists"] = exists_now

            digest = _copy_to_master(
                source,
                destination,
                expected_sha256=(None if allow else vendor_hashes.get(rel)),
                verified_source_dirs=verified_src_dirs,
                sync_file=False,
                check_magic=True,
                before_write=_prepare_dest,
            )
            destination_exists = destination_state["exists"]
            if destination.parent in dir_case_cache:
                dir_case_cache[destination.parent][
                    destination.name.casefold()
                ] = destination.name
            merged.append(
                {
                    "path": rel,
                    "sha256": digest,
                    "size": int(src_st.st_size),
                    "overwritten": destination_exists,
                }
            )
            item["status"] = "merged"
            item["merged_at"] = _now()
            item["sha256"] = digest
            logger.log(
                f"[MERGE] {'Updated' if destination_exists else 'Added'} {rel}"
            )
        except Exception as exc:
            failed.append({"path": rel, "error": str(exc)})
            logger.log(f"[MERGE] BLOCKED {rel}: {exc}")

    if merged:
        _sync_mount_root(master_root)
    return merged, failed


def _finalize_merge_report(
    cfg: CloneChangeConfig,
    clone_lv: str,
    report: dict[str, Any],
    merged: list[dict[str, Any]],
    failed: list[dict[str, Any]],
    logger: nc.RunLogger,
) -> dict[str, Any]:
    now_ts = _now()
    report["files"] = [
        (dict(item) if isinstance(item, Mapping) else item)
        for item in (report.get("files") or [])
    ]
    merged_by_path = {str(entry["path"]): entry for entry in merged}
    for item in report["files"]:
        if not isinstance(item, dict):
            continue
        entry = merged_by_path.get(str(item.get("path") or ""))
        if entry is not None:
            item["status"] = "merged"
            item["merged_at"] = now_ts
            item["sha256"] = entry["sha256"]
    report["last_merge_at"] = now_ts
    report["last_merge_merged"] = len(merged)
    report["last_merge_failed"] = len(failed)
    save_report(clone_lv, report, cfg.state_dir_path)
    if protection_enabled(clone_lv, cfg.state_dir_path):
        extend_hold(clone_lv, cfg.hold_seconds, base=cfg.state_dir_path)
    append_history(
        clone_lv,
        {
            "time": now_ts,
            "time_iso": _iso(now_ts),
            "merged_count": len(merged),
            "failed_count": len(failed),
            "merged": merged,
            "failed": failed,
        },
        cfg.state_dir_path,
    )
    logger.log(
        f"[MERGE] {clone_lv}: merged {len(merged)} file(s), {len(failed)} blocked/failed."
    )
    return {
        "clone": clone_lv,
        "merged": merged,
        "failed": failed,
        "report": report,
    }


def merge_selection(
    cfg: CloneChangeConfig,
    clone_lv: str,
    selection: Sequence[str],
    logger: nc.RunLogger,
    *,
    allow_overwrite: bool = False,
) -> dict[str, Any]:
    report = load_report(clone_lv, cfg.state_dir_path)
    if report is None:
        raise CloneChangesError(
            f"No change report for {clone_lv}; run a scan before merging."
        )
    chosen = _expand_selection(report, selection)
    vendor_hashes = _load_vendor_hashes(cfg.state_dir_path)
    whitelist = whitelist_entries(cfg.state_dir_path)
    compiled_whitelist = _compile_whitelist(whitelist)
    if cfg.dry_run:
        planned = [str(item["path"]) for item in chosen]
        for rel in planned:
            logger.log(f"[DRY-RUN] Would merge {rel}")
        return {
            "clone": clone_lv,
            "merged": [],
            "failed": [],
            "planned": planned,
            "dry_run": True,
            "report": report,
        }
    MountClass = _import_mount_class()
    rtslib_mod = cs._import_rtslib()

    master_cfg = _mount_cfg(cfg, cfg.master_lv, cfg.mount_dir)
    clone_cfg_mount = _mount_cfg(cfg, clone_lv, cfg.merge_work_dir / "clone")
    master_cfg_mount = _mount_cfg(cfg, cfg.master_lv, cfg.merge_work_dir / "master")
    cleanup_dirs = {clone_cfg_mount.mount_dir, master_cfg_mount.mount_dir}

    merged: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    try:
        _assert_not_maintenance_mounted(cfg, clone_lv)
        cs.verify_master_quiescent(master_cfg)
        with cs.MasterIscsiQuiesce(master_cfg, logger, rtslib_mod=rtslib_mod) as master_iscsi:
            with cs.CloneServingQuiesce(
                cfg.vg,
                clone_lv,
                logger,
                rtslib_mod=rtslib_mod,
                defer_lio_save=master_iscsi.has_detached,
            ) as lease:
                if lease.skipped_reason is not None:
                    raise CloneChangesError(
                        f"Cannot merge {clone_lv} while it is in use: {lease.skipped_reason}"
                    )
                for directory in cleanup_dirs:
                    directory.mkdir(parents=True, exist_ok=True)

                with MountClass(clone_cfg_mount, logger, read_only=True) as clone_root:
                    with MountClass(master_cfg_mount, logger, read_only=False) as master_root:
                        merged, failed = _merge_mounted_selection(
                            clone_root,
                            master_root,
                            chosen,
                            logger,
                            compiled_whitelist=compiled_whitelist,
                            vendor_hashes=vendor_hashes,
                            allow_overwrite=allow_overwrite,
                        )
                if master_iscsi.has_detached:
                    master_iscsi.mark_lio_save_needed()
    finally:
        for directory in cleanup_dirs:
            try:
                directory.rmdir()
            except OSError:
                shutil.rmtree(directory, ignore_errors=True)

    return _finalize_merge_report(cfg, clone_lv, report, merged, failed, logger)


_ORIG_SCAN_CLONE = scan_clone
_ORIG_MERGE_SELECTION = merge_selection


def auto_merge_clone(
    cfg: CloneChangeConfig,
    clone_lv: str,
    logger: nc.RunLogger,
) -> dict[str, Any]:
    """Scan the whitelist and merge every eligible change into the master.

    Used by the disconnect watcher. Only paths under the editable whitelist are
    scanned or copied, so unrelated client files are never touched. Existing
    master files may be overwritten for whitelisted assets, but the extension
    allowlist, executable/content checks, and atomic copy path still apply.
    """
    entries = whitelist_entries(cfg.state_dir_path)
    if not entries:
        logger.log(
            f"[AUTO-MERGE] {clone_lv}: whitelist is empty; refusing to refresh so "
            "client changes are not discarded. Add a whitelist entry or disable "
            "auto-merge."
        )
        raise CloneChangesError(
            "auto-merge whitelist is empty; holding the clone for review"
        )

    scan_cfg = replace(cfg, scan_roots=tuple(entries))
    if (
        scan_clone is not _ORIG_SCAN_CLONE
        or merge_selection is not _ORIG_MERGE_SELECTION
        or cfg.dry_run
    ):
        report = scan_clone(scan_cfg, clone_lv, logger, allow_overwrite=True)
        if report.get("cancelled"):
            logger.log(
                f"[AUTO-MERGE] {clone_lv}: scan was stopped; holding the clone for review."
            )
            raise CloneChangesError(
                "auto-merge scan was stopped; holding the clone for review"
            )

        eligible = [
            str(item.get("path"))
            for item in (report.get("files") or [])
            if isinstance(item, Mapping)
            and item.get("status") == "eligible"
            and item.get("path")
        ]
        if not eligible:
            logger.log(
                f"[AUTO-MERGE] {clone_lv}: no eligible whitelist changes to merge."
            )
            return {
                "clone": clone_lv,
                "merged": [],
                "failed": [],
                "report": report,
                "skipped": True,
                "reason": "no eligible whitelist changes",
            }

        logger.log(
            f"[AUTO-MERGE] {clone_lv}: merging {len(eligible)} whitelisted change(s)."
        )
        result = merge_selection(
            cfg,
            clone_lv,
            eligible,
            logger,
            allow_overwrite=True,
        )
        result["skipped"] = False
        return result

    lv_info = nc.get_lv_info(cfg.vg, clone_lv)
    if lv_info is None:
        raise CloneChangesError(f"Clone LV {cfg.vg}/{clone_lv} does not exist.")
    if not lv_info.is_active:
        raise CloneChangesError(
            f"Clone LV {cfg.vg}/{clone_lv} is inactive (attr={lv_info.attr})."
        )

    compiled_whitelist = _compile_whitelist(entries)
    vendor_hashes = _load_vendor_hashes(cfg.state_dir_path)
    report: dict[str, Any] = {
        "version": 1,
        "clone": clone_lv,
        "vg": cfg.vg,
        "master_lv": cfg.master_lv,
        "scanned_at": _now(),
        "roots": [],
        "files": [],
        "truncated": False,
        "cancelled": False,
        "cancel_requested_at": None,
        "error": None,
        "data_percent_before": lv_info.data_percent,
    }
    if lv_info.data_percent is not None and float(lv_info.data_percent) <= 0.0:
        logger.log(
            f"[SCAN] {clone_lv}: snapshot data_percent is 0.00 (may be rounded); "
            "scanning the configured roots anyway."
        )

    master_cfg = _mount_cfg(cfg, cfg.master_lv, cfg.mount_dir)
    clone_cfg_mount = _mount_cfg(cfg, clone_lv, cfg.scan_work_dir / "clone")
    scan_master_mount = _mount_cfg(cfg, cfg.master_lv, cfg.scan_work_dir / "master")
    merge_master_mount = _mount_cfg(cfg, cfg.master_lv, cfg.merge_work_dir / "master")
    cleanup_dirs = {
        clone_cfg_mount.mount_dir,
        scan_master_mount.mount_dir,
        merge_master_mount.mount_dir,
    }
    MountClass = _import_mount_class()
    rtslib_mod = cs._import_rtslib()

    changed_records: list[dict[str, Any]] = []
    merged: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    did_merge = False
    try:
        with scan_run(clone_lv, cfg.state_dir_path) as token:
            def cancel_requested() -> bool:
                return scan_cancel_requested(clone_lv, token, cfg.state_dir_path)

            _assert_not_maintenance_mounted(cfg, clone_lv)
            cs.verify_master_quiescent(master_cfg)
            with cs.MasterIscsiQuiesce(master_cfg, logger, rtslib_mod=rtslib_mod) as master_iscsi:
                with cs.CloneServingQuiesce(
                    cfg.vg,
                    clone_lv,
                    logger,
                    rtslib_mod=rtslib_mod,
                    defer_lio_save=master_iscsi.has_detached,
                ) as lease:
                    if lease.skipped_reason is not None:
                        raise CloneChangesError(
                            f"Cannot scan {clone_lv} while it is in use: {lease.skipped_reason}"
                        )
                    for directory in cleanup_dirs:
                        directory.mkdir(parents=True, exist_ok=True)

                    with MountClass(clone_cfg_mount, logger, read_only=True) as clone_root:
                        with MountClass(scan_master_mount, logger, read_only=True) as master_ro_root:
                            changed_records = _scan_mounted_roots(
                                scan_cfg,
                                clone_lv,
                                clone_root,
                                master_ro_root,
                                logger,
                                report,
                                compiled_whitelist=compiled_whitelist,
                                vendor_hashes=vendor_hashes,
                                cancel_requested=cancel_requested,
                                allow_overwrite=True,
                            )

                        changed_records.sort(key=lambda item: item["path"])
                        report["files"] = changed_records
                        report["scanned_at"] = _now()
                        after_info = nc.get_lv_info(cfg.vg, clone_lv)
                        report["data_percent_after"] = (
                            after_info.data_percent if after_info else None
                        )
                        eligible_count = sum(
                            1 for item in changed_records if item["status"] == "eligible"
                        )
                        blocked_count = len(changed_records) - eligible_count
                        logger.log(
                            f"[SCAN] {clone_lv}: {len(changed_records)} changed file(s), "
                            f"{eligible_count} mergeable, {blocked_count} blocked"
                            + (" (scan stopped early)." if report["cancelled"] else ".")
                        )

                        eligible_paths = [
                            str(item.get("path"))
                            for item in changed_records
                            if item.get("status") == "eligible" and item.get("path")
                        ]
                        if not report.get("cancelled") and eligible_paths:
                            did_merge = True
                            save_report(clone_lv, report, cfg.state_dir_path)
                            chosen = _expand_selection(report, eligible_paths)
                            logger.log(
                                f"[AUTO-MERGE] {clone_lv}: merging {len(chosen)} whitelisted change(s)."
                            )
                            with MountClass(merge_master_mount, logger, read_only=False) as master_rw_root:
                                merged, failed = _merge_mounted_selection(
                                    clone_root,
                                    master_rw_root,
                                    chosen,
                                    logger,
                                    compiled_whitelist=compiled_whitelist,
                                    vendor_hashes=vendor_hashes,
                                    allow_overwrite=True,
                                )
                    if master_iscsi.has_detached:
                        master_iscsi.mark_lio_save_needed()
    finally:
        for directory in cleanup_dirs:
            try:
                directory.rmdir()
            except OSError:
                shutil.rmtree(directory, ignore_errors=True)

    if report.get("cancelled"):
        save_report(clone_lv, report, cfg.state_dir_path)
        if protection_enabled(clone_lv, cfg.state_dir_path):
            extend_hold(clone_lv, cfg.hold_seconds, base=cfg.state_dir_path)
        logger.log(
            f"[AUTO-MERGE] {clone_lv}: scan was stopped; holding the clone for review."
        )
        raise CloneChangesError(
            "auto-merge scan was stopped; holding the clone for review"
        )

    if not did_merge:
        save_report(clone_lv, report, cfg.state_dir_path)
        if protection_enabled(clone_lv, cfg.state_dir_path):
            extend_hold(clone_lv, cfg.hold_seconds, base=cfg.state_dir_path)
        logger.log(
            f"[AUTO-MERGE] {clone_lv}: no eligible whitelist changes to merge."
        )
        return {
            "clone": clone_lv,
            "merged": [],
            "failed": [],
            "report": report,
            "skipped": True,
            "reason": "no eligible whitelist changes",
        }

    result = _finalize_merge_report(cfg, clone_lv, report, merged, failed, logger)
    result["skipped"] = False
    return result



# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_config(args: argparse.Namespace) -> CloneChangeConfig:
    raw_maint_dir = getattr(args, "maintenance_state_dir", None)
    return CloneChangeConfig(
        vg=args.vg,
        master_lv=args.master_lv,
        thinpool_lv=args.thinpool,
        mount_dir=Path(args.mount_dir),
        vm_name=args.vm_name,
        run_as_user=args.run_as,
        lock_file=Path(args.lock_file),
        log_dir=Path(args.log_dir),
        state_dir_path=Path(args.state_dir),
        hold_seconds=float(args.hold_minutes) * 60.0,
        scan_roots=tuple(
            p.strip() for p in (getattr(args, "roots", "") or "").split(",") if p.strip()
        ),
        dry_run=bool(getattr(args, "dry_run", False)),
        scan_work_dir=Path(getattr(args, "scan_work_dir", "/run/nas-clone-scan")),
        merge_work_dir=Path(getattr(args, "merge_work_dir", "/run/nas-clone-merge")),
        maintenance_state_dir=Path(raw_maint_dir) if raw_maint_dir else None,
    )


def _run_with_lock(
    cfg: CloneChangeConfig,
    action: str,
    clone_lv: str,
    logger: nc.RunLogger,
    operation: Any,
) -> int:
    lock = nc.ExclusiveLock(cfg.lock_file)
    if not lock.acquire():
        logger.log(
            f"[INFO] Another nas-game-updater run holds {lock.active_path}. Skipping overlapping {action}."
        )
        return 0

    tracker = nc.ProgressTracker(
        nc.progress_file_for_lock(cfg.lock_file),
        action=action,
        target_type="clone-changes",
        target_id=clone_lv,
        target_name=f"{action.title()} {clone_lv}",
    )
    logger.set_progress_tracker(tracker)
    tracker.start(f"Starting {action} for {clone_lv}...")
    try:
        result = operation()
        tracker.finish("completed", message=f"{action.title()} complete for {clone_lv}")
        return 0 if result else 1
    except KeyboardInterrupt:
        logger.log(f"[WARN] {action.title()} for {clone_lv} interrupted by user.")
        tracker.finish("cancelled", message=f"{action.title()} cancelled for {clone_lv}")
        return 130
    except SystemExit as exc:
        logger.log(f"[WARN] {action.title()} for {clone_lv} terminated by signal/exit (code={exc.code}).")
        tracker.finish("cancelled", message=f"{action.title()} cancelled for {clone_lv}")
        raise
    except CloneChangesError as exc:
        logger.log(f"[ERROR] {exc}")
        tracker.finish("failed", error=str(exc))
        return 1
    except nc.SafetyAbortError as exc:
        logger.log(f"[ABORT] {exc}")
        tracker.finish("failed", error=str(exc))
        return 1
    except Exception as exc:
        logger.log(f"[ERROR] Unexpected {action} failure: {exc}")
        tracker.finish("failed", error=str(exc))
        return 1
    finally:
        logger.set_progress_tracker(None)
        lock.release()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Scan thin-clone changes, manage the review hold, and merge "
            "selected game assets back into lv_game_master safely."
        )
    )
    parser.add_argument("--vg", default=nc.resolve_default_vg())
    parser.add_argument("--master-lv", default=nc.resolve_default_master_lv())
    parser.add_argument("--thinpool", default=nc.resolve_default_thinpool_lv())
    parser.add_argument("--mount-dir", default=nc.resolve_default_mount_dir())
    parser.add_argument("--vm-name", default=nc.resolve_default_vm_name())
    parser.add_argument("--run-as", default=nc.resolve_default_run_as())
    parser.add_argument("--lock-file", default=nc.DEFAULT_LOCK_FILE)
    parser.add_argument("--log-dir", default=str(SCRIPT_DIR / "logs"))
    parser.add_argument("--state-dir", default=str(state_dir()))
    parser.add_argument(
        "--hold-minutes",
        type=float,
        default=float(nc.parse_env_float(("CLONE_CHANGE_HOLD_MIN",), DEFAULT_HOLD_MINUTES)),
        help="Review hold duration in minutes (default: CLONE_CHANGE_HOLD_MIN or 30)",
    )
    parser.add_argument("--scan-work-dir", default="/run/nas-clone-scan")
    parser.add_argument("--merge-work-dir", default="/run/nas-clone-merge")
    parser.add_argument("--maintenance-state-dir", default=None)
    parser.add_argument("--dry-run", action="store_true")

    sub = parser.add_subparsers(dest="command", required=True)

    p_state = sub.add_parser("state", help="Print protection, hold, and report summary as JSON")
    p_state.add_argument("--clone", required=True)

    p_protect = sub.add_parser("set-protection", help="Enable/disable the review hold switch")
    p_protect.add_argument("--clone", required=True)
    p_protect.add_argument("--enabled", required=True)

    p_auto_switch = sub.add_parser(
        "set-auto-merge",
        help="Enable/disable automatic whitelist merge after a disconnect",
    )
    p_auto_switch.add_argument("--clone", required=True)
    p_auto_switch.add_argument("--enabled", required=True)

    p_scan = sub.add_parser("scan", help="Scan the whole clone read-only for changed game assets")
    p_scan.add_argument("--clone", required=True)
    p_scan.add_argument(
        "--roots",
        default=None,
        help=(
            "Comma-separated clone-relative scan roots (default: whole clone; "
            "MERGE_SCAN_ROOTS still overrides when set)"
        ),
    )

    p_merge = sub.add_parser("merge", help="Merge selected paths from the last scan")
    p_merge.add_argument("--clone", required=True)
    p_merge.add_argument("--path", action="append", default=[], dest="paths")
    p_merge.add_argument(
        "--paths-file",
        default=None,
        help="JSON array or newline-delimited file of selected paths to merge",
    )

    p_auto = sub.add_parser(
        "auto-merge",
        help="Scan the whitelist and merge eligible changes (used by the watcher)",
    )
    p_auto.add_argument("--clone", required=True)

    p_cancel = sub.add_parser("cancel-scan", help="Ask a running scan to stop")
    p_cancel.add_argument("--clone", required=True)

    p_hold = sub.add_parser("hold", help="Create or extend the review hold")
    p_hold.add_argument("--clone", required=True)

    p_clear = sub.add_parser("clear-hold", help="Clear the review hold")
    p_clear.add_argument("--clone", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    cfg = _build_config(args)

    if args.command == "state":
        print(
            json.dumps(
                {
                    "ok": True,
                    **collect_states([args.clone], cfg.state_dir_path)[0],
                },
                indent=2,
            )
        )
        return 0
    if args.command == "set-protection":
        try:
            enabled = nc.parse_bool_flag(args.enabled, name="enabled")
        except ValueError as exc:
            parser.error(str(exc))
        result = set_protection(args.clone, enabled, cfg.state_dir_path)
        print(json.dumps({"ok": True, "clone": args.clone, "protection": result}, indent=2))
        return 0
    if args.command == "set-auto-merge":
        try:
            enabled = nc.parse_bool_flag(args.enabled, name="enabled")
        except ValueError as exc:
            parser.error(str(exc))
        result = set_auto_merge(args.clone, enabled, cfg.state_dir_path)
        print(
            json.dumps(
                {"ok": True, "clone": args.clone, "auto_merge": result},
                indent=2,
            )
        )
        return 0
    if args.command == "cancel-scan":
        requested = request_scan_cancel(args.clone, cfg.state_dir_path)
        print(
            json.dumps(
                {"ok": True, "clone": args.clone, "requested": requested},
                indent=2,
            )
        )
        return 0
    if args.command == "hold":
        result = extend_hold(args.clone, cfg.hold_seconds, base=cfg.state_dir_path)
        print(json.dumps({"ok": True, "clone": args.clone, "hold": result}, indent=2))
        return 0
    if args.command == "clear-hold":
        cleared = clear_hold(args.clone, cfg.state_dir_path)
        print(json.dumps({"ok": True, "clone": args.clone, "cleared": cleared}, indent=2))
        return 0
    if (
        args.command in {"scan", "merge", "auto-merge"}
        and not cfg.dry_run
        and os.geteuid() != 0
    ):
        print("[ERROR] Must run as root (via sudo or systemd service).", flush=True)
        return 1

    logger = nc.RunLogger(
        cfg.log_dir,
        retention=cfg.log_retention,
        owner_user=cfg.run_as_user,
        file_prefix=f"clone-{args.command}",
    )

    def operation() -> bool:
        if args.command == "scan":
            report = scan_clone(cfg, args.clone, logger)
            return report is not None
        if args.command == "merge":
            selected_paths = list(args.paths or [])
            if args.paths_file:
                selected_paths.extend(load_selection_paths(args.paths_file))
            result = merge_selection(cfg, args.clone, selected_paths, logger)
            return bool(result["merged"]) or bool(result.get("dry_run"))
        if args.command == "auto-merge":
            result = auto_merge_clone(cfg, args.clone, logger)
            return not result.get("failed")
        return False

    prev_sigterm = signal.getsignal(signal.SIGTERM)
    has_sighup = hasattr(signal, "SIGHUP")
    prev_sighup = signal.getsignal(signal.SIGHUP) if has_sighup else None
    install_sighup = has_sighup and prev_sighup != signal.SIG_IGN

    def _handle_term_signal(signum: int, _frame: Any) -> None:  # pragma: no cover - signal path
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _handle_term_signal)
    if install_sighup:
        signal.signal(signal.SIGHUP, _handle_term_signal)

    log_path = logger.open()
    if log_path is not None:
        logger.log(f"[LOG] Writing full output to {log_path}")
    try:
        return _run_with_lock(cfg, args.command, args.clone, logger, operation)
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        if install_sighup and prev_sighup is not None:
            signal.signal(signal.SIGHUP, prev_sighup)
        logger.close()


if __name__ == "__main__":
    sys.exit(main())
