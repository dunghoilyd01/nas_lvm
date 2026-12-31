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

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
import bisect
import fcntl
import fnmatch
import hashlib
import importlib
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

aia: Any = nc.LazyModuleProxy("ai_advisor")
wr: Any = nc.LazyModuleProxy("win_redirects")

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

# Ephemeral runtime, log, config, and hardware-bound shader cache directories
# pruned early during automatic disconnect merges (manual whole-clone scans
# still visit everything outside BLOCKED_TOP_LEVEL so operators can inspect).
DEFAULT_AUTO_MERGE_EXCLUDE_DIRS: tuple[str, ...] = (
    "logs",
    "crashes",
    "crashreport",
    "crashreportclient",
    "webcaches",
    "webcache",
    "cefcache",
    "gpucache",
    "code cache",
    "shadercache",
    "d3dscache",
    "pso",
    "localstorage",
    "savegames",
    "config",
    "temp",
    "tmp",
    ".nas_winlinks",
    ".nas_winlinks_client",
    ".nas_defaults",
    ".nas_ai_backups",
    ".sophon_cache",
)

DEFAULT_AUTO_MERGE_EXCLUDE_GLOBS: tuple[str, ...] = (
    "*.log",
    "*.dmp",
    "*.mdmp",
    "*.tmp",
    "*.part",
    "*.downloading",
    "*.download",
    "*.crdownload",
    "*.lock",
    "*.bak",
    "*.old",
    "*.upipelinecache",
    "*.ushaderprecache",
    "*.foz",
    "*.dxvk-cache",
    "d3ddriverbytecodeblob*",
    "gameusersettings.ini",
    "drivererror.log",
    ".nas_redirects.json",
)

INCOMPLETE_DOWNLOAD_GLOBS: tuple[str, ...] = (
    "*.part",
    "*.tmp",
    "*.downloading",
    "*.download",
    "*.crdownload",
    "*_tmp.*",
    "*_tmp",
)

INCOMPLETE_DOWNLOAD_DIRS: frozenset[str] = frozenset(
    {
        "downloading",
        "patchtemp",
        "updatetemp",
    }
)

_BINARY_CONSISTENCY_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".exe",
        ".dll",
        ".sys",
        ".drv",
        ".ocx",
        ".msi",
    }
)

_CONTAINER_WHITELIST_ROOTS: frozenset[str] = frozenset(
    {
        "hoyo",
        "steamlibrary/steamapps/common",
    }
)

_LANG_DIR_RE = re.compile(r"^lang_([a-z0-9_-]+)$", re.IGNORECASE)
_MOUNT_LANG_RE = re.compile(r"^(?:mount|manifest)lang_([a-z0-9_-]+)(?:_.*)?\.txt$", re.IGNORECASE)
_ROLE_VOICE_RE = re.compile(r"^role_lang_.*_([a-z]{2,5})(?:\.[^.]+)?$", re.IGNORECASE)
_OPTION_PACK_RE = re.compile(r"^(?:mount)?option_pack_([a-z0-9_-]+)(?:\.txt)?$", re.IGNORECASE)
_HOYO_AUDIO_FILE_RE = re.compile(r"^audio_([a-z0-9_-]+)_pkg_version$", re.IGNORECASE)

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
        with path.open("r", encoding="utf-8") as fp:
            raw = json.load(fp)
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


# -- Master generation, scope watermarks & clone lineage --------------------


def master_state_path(base: Path | str | None = None) -> Path:
    return state_dir(base) / "master_state.json"


def _normalize_master_state(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    src = raw if isinstance(raw, Mapping) else {}
    try:
        master_gen = max(0, int(src.get("master_gen", 0)))
    except (TypeError, ValueError):
        master_gen = 0
    try:
        global_gen = max(0, int(src.get("global_mutation_gen", 0)))
    except (TypeError, ValueError):
        global_gen = 0

    scopes: dict[str, dict[str, Any]] = {}
    raw_scopes = src.get("scopes")
    if isinstance(raw_scopes, Mapping):
        for key, val in raw_scopes.items():
            if not isinstance(key, str) or not key.strip() or not isinstance(val, Mapping):
                continue
            try:
                last_gen = max(0, int(val.get("last_gen", 0)))
            except (TypeError, ValueError):
                last_gen = 0
            updated_at = val.get("last_updated_at")
            scopes[key] = {
                "last_gen": last_gen,
                "last_updated_at": updated_at,
                "last_updated_at_iso": _iso(updated_at) if isinstance(updated_at, (int, float)) else None,
                "last_updated_by": str(val.get("last_updated_by") or ""),
                "files": int(val.get("files") or 0),
                "bytes": int(val.get("bytes") or 0),
            }

    prefix_gens: dict[str, dict[str, Any]] = {}
    raw_prefixes = src.get("prefix_gens")
    if isinstance(raw_prefixes, Mapping):
        for key, val in raw_prefixes.items():
            if not isinstance(key, str) or not key.strip():
                continue
            folded = key.casefold().strip("/")
            if not folded:
                continue
            if isinstance(val, Mapping):
                try:
                    pgen = max(0, int(val.get("last_gen", 0)))
                except (TypeError, ValueError):
                    pgen = 0
                updated_at = val.get("last_updated_at")
                prefix_gens[folded] = {
                    "last_gen": pgen,
                    "last_updated_at": updated_at,
                    "last_updated_at_iso": _iso(updated_at) if isinstance(updated_at, (int, float)) else None,
                    "last_updated_by": str(val.get("last_updated_by") or ""),
                }
            else:
                try:
                    pgen = max(0, int(val))
                except (TypeError, ValueError):
                    continue
                prefix_gens[folded] = {
                    "last_gen": pgen,
                    "last_updated_at": None,
                    "last_updated_at_iso": None,
                    "last_updated_by": "",
                }

    updated_at = src.get("updated_at")
    return {
        "version": 1,
        "master_gen": master_gen,
        "global_mutation_gen": global_gen,
        "global_updated_by": str(src.get("global_updated_by") or ""),
        "updated_at": updated_at,
        "updated_at_iso": _iso(updated_at) if isinstance(updated_at, (int, float)) else None,
        "scopes": scopes,
        "prefix_gens": prefix_gens,
    }


def get_master_state(base: Path | str | None = None) -> dict[str, Any]:
    root = state_dir(base)
    return _normalize_master_state(_read_json(master_state_path(root)))


def resolve_game_scope(rel_path: str) -> tuple[str, str, bool]:
    """
    Resolve a clone-relative path into `(game_scope, effective_scope, is_additive)`.

    - Core game files map to `<game_scope>:core` (`is_additive=False`) so 2 clients
      updating the same game use strict First-Winner deduplication.
    - Voice packs, language packs, and option packs map to independent per-pack
      sub-scopes (e.g. `steam:wuthering waves:lang:ja`, `hoyo:star rail games:audio:japanese`)
      with `is_additive=True`, so PC1 adding JP audio and PC2 adding KR audio are both kept,
      while two PCs both adding JP audio only merge once.
    """
    cleaned = rel_path.strip("/")
    parts = [p for p in cleaned.split("/") if p]
    folded = [p.casefold() for p in parts]

    if len(folded) >= 4 and folded[0] == "steamlibrary" and folded[1] == "steamapps" and folded[2] == "common":
        game_scope = f"steam:{folded[3]}"
        sub_parts = parts[4:]
        sub_folded = folded[4:]
    elif len(folded) >= 2 and folded[0] == "hoyo":
        game_scope = f"hoyo:{folded[1]}"
        sub_parts = parts[2:]
        sub_folded = folded[2:]
    elif folded:
        game_scope = f"path:{folded[0]}"
        sub_parts = parts[1:]
        sub_folded = folded[1:]
    else:
        return ("path:root", "path:root:core", False)

    # Check additive sub-scope patterns (voice packs, language packs, option packs).
    for idx, comp in enumerate(sub_parts):
        m_lang = _LANG_DIR_RE.fullmatch(comp)
        if m_lang:
            tag = m_lang.group(1).casefold()
            return (game_scope, f"{game_scope}:lang:{tag}", True)
        m_opt = _OPTION_PACK_RE.fullmatch(comp)
        if m_opt:
            pack = m_opt.group(1).casefold()
            return (game_scope, f"{game_scope}:option:{pack}", True)
        if sub_folded[idx] == "audio" and idx + 1 < len(sub_folded):
            nxt = sub_folded[idx + 1]
            # HoYo Persistent/Audio/<Lang>/... or AudioAssets/<Lang>/...
            if nxt and "." not in nxt:
                return (game_scope, f"{game_scope}:audio:{nxt}", True)

    if sub_parts:
        fname = sub_parts[-1]
        m_mlang = _MOUNT_LANG_RE.fullmatch(fname)
        if m_mlang:
            return (game_scope, f"{game_scope}:lang:{m_mlang.group(1).casefold()}", True)
        m_rvoice = _ROLE_VOICE_RE.fullmatch(fname)
        if m_rvoice and any(c == "rolevoice" for c in sub_folded[:-1]):
            return (game_scope, f"{game_scope}:lang:{m_rvoice.group(1).casefold()}", True)
        m_haudio = _HOYO_AUDIO_FILE_RE.fullmatch(fname)
        if m_haudio:
            return (game_scope, f"{game_scope}:audio:{m_haudio.group(1).casefold()}", True)

    return (game_scope, f"{game_scope}:core", False)


def _root_may_contain_additive_subscopes(root_rel: str) -> bool:
    """True when a scanned root may hold disjoint additive packs (voice/option packs)."""
    folded = root_rel.casefold().strip("/")
    if not folded:
        return True
    if folded == "hoyo" or folded.startswith("hoyo/"):
        return True
    if "resources" in folded or "audio" in folded or "lang_" in folded or "option_pack" in folded:
        return True
    return False


def scope_effective_gen(
    master_state: Mapping[str, Any],
    scope_id: str,
    rel_path: str = "",
) -> tuple[int, str]:
    """Return `(effective_gen, updated_by)` for `scope_id` (and optional `rel_path`)."""
    best_gen = int(master_state.get("global_mutation_gen") or 0)
    best_by = str(master_state.get("global_updated_by") or "") if best_gen > 0 else ""

    scopes = master_state.get("scopes")
    if isinstance(scopes, Mapping):
        entry = scopes.get(scope_id)
        if isinstance(entry, Mapping):
            sgen = int(entry.get("last_gen") or 0)
            if sgen >= best_gen and sgen > 0:
                best_gen = sgen
                best_by = str(entry.get("last_updated_by") or best_by)

    if rel_path:
        folded = rel_path.casefold().strip("/")
        prefix_gens = master_state.get("prefix_gens")
        if isinstance(prefix_gens, Mapping):
            for pref, pinfo in prefix_gens.items():
                if not isinstance(pinfo, Mapping):
                    continue
                if folded == pref or folded.startswith(pref + "/"):
                    pgen = int(pinfo.get("last_gen") or 0)
                    if pgen > best_gen:
                        best_gen = pgen
                        best_by = str(pinfo.get("last_updated_by") or best_by)
    return best_gen, best_by


def bump_master_generation(
    base: Path | str | None = None,
    *,
    updated_by: str,
    scope_ids: Sequence[str] = (),
    path_prefixes: Sequence[str] = (),
    global_mutation: bool = False,
    summary_by_scope: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Increment `master_gen` and update affected scope/prefix/global watermarks."""
    root = state_dir(base)
    with _state_lock(root):
        st = _normalize_master_state(_read_json(master_state_path(root)))
        now_ts = _now()
        new_gen = int(st["master_gen"]) + 1
        st["master_gen"] = new_gen
        st["updated_at"] = now_ts
        st["updated_at_iso"] = _iso(now_ts)

        if global_mutation:
            st["global_mutation_gen"] = new_gen
            st["global_updated_by"] = updated_by

        for raw_prefix in path_prefixes:
            folded = str(raw_prefix).strip().strip("/").casefold()
            if not folded:
                continue
            st["prefix_gens"][folded] = {
                "last_gen": new_gen,
                "last_updated_at": now_ts,
                "last_updated_at_iso": _iso(now_ts),
                "last_updated_by": updated_by,
            }
            # Also advance any already-tracked scopes under this prefix so UI
            # scope tables reflect the server updater immediately.
            for sc_key, sc_val in st["scopes"].items():
                if (folded == "hoyo" and sc_key.startswith("hoyo:")) or (
                    folded.startswith("steamlibrary") and sc_key.startswith("steam:")
                ):
                    sc_val["last_gen"] = new_gen
                    sc_val["last_updated_at"] = now_ts
                    sc_val["last_updated_at_iso"] = _iso(now_ts)
                    sc_val["last_updated_by"] = updated_by

        for sc_id in dict.fromkeys(str(s) for s in scope_ids if str(s).strip()):
            stats = (summary_by_scope or {}).get(sc_id) or {}
            st["scopes"][sc_id] = {
                "last_gen": new_gen,
                "last_updated_at": now_ts,
                "last_updated_at_iso": _iso(now_ts),
                "last_updated_by": updated_by,
                "files": int(stats.get("files") or 0),
                "bytes": int(stats.get("bytes") or 0),
            }

        _atomic_write_json(master_state_path(root), st)
        return st


def bump_master_for_paths(
    base: Path | str | None = None,
    *,
    updated_by: str,
    paths: Sequence[str] = (),
    sizes: Mapping[str, int] | None = None,
    path_prefixes: Sequence[str] = (),
    global_mutation: bool = False,
) -> dict[str, Any]:
    """Resolve `paths` to game/additive scopes and bump `master_gen`."""
    summary_by_scope: dict[str, dict[str, int]] = {}
    for rel in paths:
        _gscope, eff_scope, _add = resolve_game_scope(rel)
        bucket = summary_by_scope.setdefault(eff_scope, {"files": 0, "bytes": 0})
        bucket["files"] += 1
        if sizes is not None:
            bucket["bytes"] += int(sizes.get(rel) or 0)
    return bump_master_generation(
        base,
        updated_by=updated_by,
        scope_ids=list(summary_by_scope.keys()),
        path_prefixes=path_prefixes,
        global_mutation=global_mutation,
        summary_by_scope=summary_by_scope,
    )


def record_clone_lineage(
    clone_lv: str,
    *,
    base_gen: int | None = None,
    clone_lv_uuid: str = "",
    master_lv_uuid: str = "",
    master_thin_id: int | None = None,
    clone_thin_id: int | None = None,
    base: Path | str | None = None,
) -> dict[str, Any]:
    """Persist snapshot lineage for `clone_lv` when freshly snapshotted from master."""
    root = state_dir(base)
    with _state_lock(root):
        if base_gen is None:
            base_gen = int(_normalize_master_state(_read_json(master_state_path(root)))["master_gen"])
        now_ts = _now()
        payload: dict[str, Any] = {
            "version": 1,
            "clone": clone_lv,
            "base_gen": max(0, int(base_gen)),
            "created_at": now_ts,
            "created_at_iso": _iso(now_ts),
            "clone_lv_uuid": str(clone_lv_uuid or ""),
            "master_lv_uuid": str(master_lv_uuid or ""),
            "master_thin_id": master_thin_id,
            "clone_thin_id": clone_thin_id,
            "clean_since_refresh": True,
        }
        _atomic_write_json(_clone_path(root, clone_lv, "lineage"), payload)
        return payload


def get_clone_lineage(
    clone_lv: str,
    base: Path | str | None = None,
) -> dict[str, Any] | None:
    root = state_dir(base)
    raw = _read_json(_clone_path(root, clone_lv, "lineage"))
    if not raw:
        return None
    try:
        base_gen = max(0, int(raw.get("base_gen", 0)))
    except (TypeError, ValueError):
        base_gen = 0
    created_at = raw.get("created_at")
    return {
        "clone": clone_lv,
        "base_gen": base_gen,
        "created_at": created_at,
        "created_at_iso": _iso(created_at) if isinstance(created_at, (int, float)) else None,
        "clone_lv_uuid": str(raw.get("clone_lv_uuid") or ""),
        "master_lv_uuid": str(raw.get("master_lv_uuid") or ""),
        "master_thin_id": raw.get("master_thin_id"),
        "clone_thin_id": raw.get("clone_thin_id"),
        "clean_since_refresh": bool(raw.get("clean_since_refresh", False)),
    }


def mark_clone_dirty(clone_lv: str, base: Path | str | None = None) -> None:
    """Mark `clone_lv` as having had an active client session since its last refresh."""
    root = state_dir(base)
    with _state_lock(root):
        path = _clone_path(root, clone_lv, "lineage")
        raw = _read_json(path)
        if not raw:
            return
        if raw.get("clean_since_refresh") is False:
            return
        raw["clean_since_refresh"] = False
        raw["dirty_at"] = _now()
        _atomic_write_json(path, raw)


def is_clone_clean_since_refresh(
    clone_lv: str,
    *,
    vg: str | None = None,
    master_lv: str | None = None,
    thinpool_lv: str | None = None,
    base: Path | str | None = None,
    storage_backend: str | None = None,
) -> bool:
    """
    True when `clone_lv` is provably untouched since its last snapshot refresh,
    making it safe to refresh immediately after another clone updates master.
    """
    root = state_dir(base)
    lineage = get_clone_lineage(clone_lv, root)
    if lineage is not None:
        if not lineage["clean_since_refresh"]:
            return False
        if vg:
            lv_info = nc.query_lv_info(vg, clone_lv, backend=storage_backend)
            if lv_info is None:
                return False
            if lineage["clone_lv_uuid"] and lv_info.lv_uuid and lineage["clone_lv_uuid"] != lv_info.lv_uuid:
                return False
        return True
    # ZFS O(1) fast path: `written == 0` proves the clone has zero writes since its
    # origin snapshot even if master_gen has moved ahead.
    if vg and nc.is_zfs_backend(storage_backend):
        import zfs_backend as zb

        written = zb.query_zvol_written_bytes(vg, clone_lv)
        if written is not None:
            return written == 0
    # Legacy fallback before first lineage-recorded refresh: only trust thin_delta == 0
    # when master_gen == 0 (otherwise master writes look like <different> blocks).
    if vg and master_lv and thinpool_lv:
        m_state = get_master_state(root)
        if m_state["master_gen"] == 0:
            m_info = nc.query_lv_info(vg, master_lv, backend=storage_backend)
            c_info = nc.query_lv_info(vg, clone_lv, backend=storage_backend)
            if m_info and c_info and m_info.thin_id is not None and c_info.thin_id is not None:
                delta = nc.query_thin_delta_changed_blocks(vg, thinpool_lv, m_info.thin_id, c_info.thin_id)
                return delta == 0
    return False


def save_last_auto_merge(
    clone_lv: str,
    payload: Mapping[str, Any],
    base: Path | str | None = None,
) -> None:
    root = state_dir(base)
    data = dict(payload)
    data.setdefault("clone", clone_lv)
    data.setdefault("time", _now())
    data["time_iso"] = _iso(data["time"]) if isinstance(data.get("time"), (int, float)) else None
    _atomic_write_json(_clone_path(root, clone_lv, "last_auto_merge"), data)


def get_last_auto_merge(
    clone_lv: str,
    base: Path | str | None = None,
) -> dict[str, Any] | None:
    return _read_json(_clone_path(state_dir(base), clone_lv, "last_auto_merge"))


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


def default_smart_options() -> dict[str, Any]:
    return {
        "first_winner_enabled": True,
        "additive_packs_enabled": True,
        "incomplete_download_guard": True,
        "binary_consistency_guard": True,
        "exclude_dirs": list(DEFAULT_AUTO_MERGE_EXCLUDE_DIRS),
        "exclude_globs": list(DEFAULT_AUTO_MERGE_EXCLUDE_GLOBS),
    }


def _normalize_smart_options(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    defaults = default_smart_options()
    if not isinstance(raw, Mapping):
        return defaults
    out = dict(defaults)
    for key in (
        "first_winner_enabled",
        "additive_packs_enabled",
        "incomplete_download_guard",
        "binary_consistency_guard",
    ):
        if key in raw:
            out[key] = bool(raw[key])
    for key in ("exclude_dirs", "exclude_globs"):
        if isinstance(raw.get(key), list):
            cleaned: list[str] = []
            for item in raw[key]:
                val = str(item or "").strip().casefold()
                if val and val not in cleaned:
                    cleaned.append(val)
            out[key] = cleaned
    return out


def get_whitelist(base: Path | str | None = None) -> dict[str, Any]:
    """Return the persisted whitelist, or the built-in defaults when absent."""
    root = state_dir(base)
    raw = _read_json(whitelist_path(root)) or {}
    raw_entries = raw.get("entries")
    smart_opts = _normalize_smart_options(raw.get("smart_options"))
    if not isinstance(raw_entries, list):
        return {
            "entries": list(DEFAULT_WHITELIST),
            "updated_at": None,
            "updated_at_iso": None,
            "source": "default",
            "smart_options": smart_opts,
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
        "smart_options": smart_opts,
    }


def whitelist_entries(base: Path | str | None = None) -> list[str]:
    return list(get_whitelist(base)["entries"])


def set_whitelist(
    entries: Sequence[str],
    base: Path | str | None = None,
    *,
    smart_options: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    root = state_dir(base)
    normalized = normalize_whitelist(entries)
    with _state_lock(root):
        existing = _read_json(whitelist_path(root)) or {}
        merged_opts = _normalize_smart_options(
            smart_options if smart_options is not None else existing.get("smart_options")
        )
        payload = {
            "version": 2,
            "entries": normalized,
            "smart_options": merged_opts,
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


_HISTORY_MAX_ITEMS_PER_ENTRY = 200


def append_history(
    clone_lv: str,
    record: Mapping[str, Any],
    base: Path | str | None = None,
) -> None:
    root = state_dir(base)
    path = _clone_path(root, clone_lv, "history")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(record)
    for key in ("merged", "failed"):
        items = payload.get(key)
        if isinstance(items, list) and len(items) > _HISTORY_MAX_ITEMS_PER_ENTRY:
            payload[key] = items[:_HISTORY_MAX_ITEMS_PER_ENTRY]
            payload[f"{key}_truncated"] = True
    line = json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n"
    try:
        with path.open("a", encoding="utf-8") as fp:
            fp.write(line)
        if path.stat().st_size > _HISTORY_LIMIT_BYTES:
            from collections import deque

            keep: deque[str] = deque(maxlen=500)
            with path.open("r", encoding="utf-8", errors="replace") as fp:
                for raw_line in fp:
                    s = raw_line.rstrip("\r\n")
                    if s:
                        keep.append(s)
            fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as out_fp:
                    for item_line in keep:
                        out_fp.write(item_line)
                        out_fp.write("\n")
                os.chmod(tmp_path, 0o644)
                os.replace(tmp_path, path)
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise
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
        lineage = get_clone_lineage(clone_lv, root)
        last_auto = get_last_auto_merge(clone_lv, root)
        states.append(
            {
                "clone": clone_lv,
                "protection": protection,
                "auto_merge": auto_merge,
                "hold": hold,
                "report": summary,
                "lineage": lineage,
                "last_auto_merge": last_auto,
            }
        )
    return states


# ---------------------------------------------------------------------------
# Path / file policy
# ---------------------------------------------------------------------------


_FORBIDDEN_COMPONENT_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\\:/]")
_SUPPORTS_STAT_DIR_FD = os.stat in getattr(os, "supports_dir_fd", set())
_SCANDIR_INODE_BATCH = 8192
_COPY_BUFFER_BYTES = 4 * 1024 * 1024
_DONTNEED_MIN_BYTES = 4 * 1024 * 1024
_DIR_CASE_CACHE_MAX_DIR_ENTRIES = 8192
_DIR_CASE_CACHE_MAX_TOTAL_ENTRIES = 32768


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
    storage_backend: str = field(default_factory=nc.resolve_default_storage_backend)

    @property
    def master_dev_path(self) -> str:
        return nc.volume_dev_path(self.vg, self.master_lv, backend=self.storage_backend)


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
    backend = getattr(base, "storage_backend", None) or nc.resolve_default_storage_backend()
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
            "swap_win_links": False,
            "storage_backend": backend,
            "master_dev_path": property(
                lambda _self: nc.volume_dev_path(base.vg, lv, backend=backend)
            ),
        },
    )()


def _is_incomplete_download_name(filename: str) -> bool:
    folded = filename.casefold()
    return any(fnmatch.fnmatch(folded, pat) for pat in INCOMPLETE_DOWNLOAD_GLOBS)


def _is_excluded_filename(filename: str, exclude_globs: Sequence[str]) -> bool:
    if not exclude_globs:
        return False
    folded = filename.casefold()
    return any(fnmatch.fnmatch(folded, pat) for pat in exclude_globs)


def _files_identical_content(src: Path, dst: Path, size: int) -> bool:
    """Return True iff `src` and `dst` (known equal size) have identical bytes without following symlinks."""
    if size <= 0:
        return True
    sample_bytes = 64 * 1024
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    src_fd = -1
    dst_fd = -1
    try:
        src_fd = os.open(src, flags)
        dst_fd = os.open(dst, flags)
        if not stat.S_ISREG(os.fstat(src_fd).st_mode) or not stat.S_ISREG(os.fstat(dst_fd).st_mode):
            return False
        with os.fdopen(src_fd, "rb") as f_src, os.fdopen(dst_fd, "rb") as f_dst:
            src_fd = -1
            dst_fd = -1
            if size > sample_bytes * 4:
                # Fast 3-spot probe (head, middle, tail) to reject differing large
                # .pak files in microseconds before streaming the full payload.
                for offset in (0, max(0, (size // 2) - (sample_bytes // 2)), max(0, size - sample_bytes)):
                    f_src.seek(offset)
                    f_dst.seek(offset)
                    if f_src.read(sample_bytes) != f_dst.read(sample_bytes):
                        return False
                f_src.seek(0)
                f_dst.seek(0)
            chunk_size = 1024 * 1024
            try:
                while True:
                    b1 = f_src.read(chunk_size)
                    b2 = f_dst.read(chunk_size)
                    if b1 != b2:
                        return False
                    if not b1:
                        return True
            finally:
                if size >= _DONTNEED_MIN_BYTES:
                    _fadvise_dontneed(f_src.fileno())
                    _fadvise_dontneed(f_dst.fileno())
    except OSError:
        return False
    finally:
        if src_fd >= 0:
            try:
                os.close(src_fd)
            except OSError:
                pass
        if dst_fd >= 0:
            try:
                os.close(dst_fd)
            except OSError:
                pass


def _detect_incomplete_steam_games(clone_root: Path) -> dict[str, str]:
    """Return `{game_scope: reason}` for Steam apps whose ACF reports non-ready StateFlags."""
    steam_lib = clone_root / "SteamLibrary"
    steamapps = steam_lib / "steamapps"
    if steam_lib.is_symlink() or steamapps.is_symlink() or not steamapps.is_dir():
        return {}
    incomplete: dict[str, str] = {}
    try:
        entries = list(steamapps.iterdir())
    except OSError:
        return {}
    installdir_re = re.compile(r'"installdir"\s+"([^"]+)"', re.IGNORECASE)
    stateflags_re = re.compile(r'"StateFlags"\s+"([^"]+)"', re.IGNORECASE)
    appid_re = re.compile(r"^appmanifest_(\d+)\.acf$", re.IGNORECASE)
    max_acf_bytes = 2 * 1024 * 1024
    for entry in entries:
        m_id = appid_re.fullmatch(entry.name)
        if not m_id or entry.is_symlink() or not entry.is_file():
            continue
        try:
            st = entry.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > max_acf_bytes:
                continue
            text = entry.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m_dir = installdir_re.search(text)
        m_flags = stateflags_re.search(text)
        if not m_dir or not m_flags:
            continue
        flags = m_flags.group(1).strip()
        if flags and flags != "4":
            gscope = f"steam:{m_dir.group(1).strip().casefold()}"
            incomplete[gscope] = f"Steam app {m_id.group(1)} StateFlags={flags} (update in progress)"
    return incomplete


def _cleanup_empty_mount_dirs(directories: Sequence[Path] | set[Path]) -> None:
    """Remove temporary mountpoint directories ONLY when unmounted and empty (never rmtree!)."""
    for directory in directories:
        try:
            if not directory.exists() or directory.is_symlink():
                continue
            if nc.is_mountpoint(directory):
                continue
            directory.rmdir()
        except OSError:
            pass


def _expand_auto_merge_roots(
    clone_root: Path,
    raw_roots: Sequence[str],
    *,
    exclude_dirs: frozenset[str] = frozenset(),
) -> list[str]:
    """
    Resolve configured whitelist roots and expand multi-game container roots
    (like `hoyo` or `SteamLibrary/steamapps/common`) into per-game child roots
    so individual games can be gated in O(1) without blocking sibling games.
    """
    resolved = resolve_scan_roots(clone_root, raw_roots)
    expanded: list[str] = []
    for root in resolved:
        folded = root.casefold().strip("/")
        target = clone_root / root if root else clone_root
        if folded in _CONTAINER_WHITELIST_ROOTS and target.is_dir() and not target.is_symlink():
            try:
                children = sorted(os.scandir(target), key=lambda e: e.name)
            except OSError:
                children = []
            for child in children:
                if not _is_valid_component_fast(child.name):
                    continue
                if child.name.casefold() in exclude_dirs:
                    continue
                try:
                    if child.is_symlink():
                        continue
                    child_rel = f"{root}/{child.name}"
                    if child.is_dir(follow_symlinks=False) or child.is_file(follow_symlinks=False):
                        if child_rel not in expanded:
                            expanded.append(child_rel)
                except OSError:
                    continue
            continue
        if root not in expanded:
            expanded.append(root)
    return expanded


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
    exclude_dirs: frozenset[str] = frozenset(),
    exclude_globs: Sequence[str] = (),
    dedup_identical: bool = False,
    incomplete_markers: dict[str, list[str]] | None = None,
    explicit_roots: Sequence[str] | None = None,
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
    track_seen_dirs = False
    folded_exclude_globs = tuple(g.casefold() for g in exclude_globs if g)

    def _note_incomplete(rel_path: str, reason: str) -> None:
        if incomplete_markers is None:
            return
        gscope, _escope, _add = resolve_game_scope(rel_path)
        bucket = incomplete_markers.setdefault(gscope, [])
        if reason not in bucket and len(bucket) < 10:
            bucket.append(reason)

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
        gscope, escope, is_additive = resolve_game_scope(rel)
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
            "game_scope": gscope,
            "scope": escope,
            "additive": is_additive,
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
            if track_seen_dirs:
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
                    except OSError as exc:
                        dst_unusable = True
                        report["error"] = (
                            f"Cannot inspect master directory '{rel_dir}': {exc}"
                        )
                else:
                    try:
                        dst_dir_st = os.lstat(dst_dir_str)
                        if stat.S_ISDIR(dst_dir_st.st_mode):
                            child_dst_exists = True
                        else:
                            dst_unusable = True
                            report["error"] = (
                                f"Master path '{rel_dir}' is not a directory"
                            )
                    except FileNotFoundError:
                        child_dst_exists = False
                    except OSError as exc:
                        dst_unusable = True
                        report["error"] = (
                            f"Cannot inspect master directory '{rel_dir}': {exc}"
                        )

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
                        if (
                            dedup_identical
                            and int(src_st.st_size) == int(dst_st.st_size)
                            and _files_identical_content(
                                Path(dentry.path),
                                Path(f"{dst_dir_str}/{fname}"),
                                int(src_st.st_size),
                            )
                        ):
                            continue
                        if (
                            incomplete_markers is not None
                            and int(src_st.st_size) == 0
                            and int(dst_st.st_size) > 0
                        ):
                            _note_incomplete(frel, f"0-byte truncation of {frel}")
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
                                    ename_folded = ename.casefold()
                                    if incomplete_markers is not None and ename_folded in INCOMPLETE_DOWNLOAD_DIRS:
                                        try:
                                            with os.scandir(entry.path) as sub_it:
                                                if any(True for _ in sub_it):
                                                    _note_incomplete(
                                                        child_rel,
                                                        f"active staging directory {child_rel}",
                                                    )
                                        except OSError:
                                            pass
                                        continue
                                    if exclude_dirs and ename_folded in exclude_dirs:
                                        continue
                                    subdirs.append((ename, entry.path, child_rel))
                                elif entry.is_file(follow_symlinks=False):
                                    if incomplete_markers is not None and _is_incomplete_download_name(ename):
                                        _note_incomplete(child_rel, f"temporary/partial file {child_rel}")
                                        continue
                                    if folded_exclude_globs and _is_excluded_filename(ename, folded_exclude_globs):
                                        continue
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
                except OSError as exc:
                    report["error"] = f"Cannot read clone directory '{rel_dir}': {exc}"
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

    roots = list(explicit_roots) if explicit_roots is not None else resolve_scan_roots(clone_root, cfg.scan_roots)
    track_seen_dirs = len(roots) > 1
    report["roots"] = roots
    if not roots:
        if explicit_roots is None:
            report["error"] = "None of the configured scan roots exist on this clone."
            logger.log(f"[SCAN] {clone_lv}: {report['error']}")
    else:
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
            if incomplete_markers is not None and _is_incomplete_download_name(src_root.name):
                _note_incomplete(norm_single, f"temporary/partial file {norm_single}")
                continue
            if folded_exclude_globs and _is_excluded_filename(src_root.name, folded_exclude_globs):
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
            if incomplete_markers is not None and _is_incomplete_download_name(source.name):
                _note_incomplete(rel, f"temporary/partial file {rel}")
                continue
            if folded_exclude_globs and _is_excluded_filename(source.name, folded_exclude_globs):
                continue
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
                if (
                    changed
                    and dedup_identical
                    and int(src_st.st_size) == int(dst_st.st_size)
                    and _files_identical_content(source, destination, int(src_st.st_size))
                ):
                    changed = False
                if (
                    changed
                    and incomplete_markers is not None
                    and int(src_st.st_size) == 0
                    and int(dst_st.st_size) > 0
                ):
                    _note_incomplete(rel, f"0-byte truncation of {rel}")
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
    cfg_backend = getattr(cfg, "storage_backend", None)
    lv_info = nc.query_lv_info(cfg.vg, clone_lv, backend=cfg_backend)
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
        with cs.MasterIscsiQuiesce(master_cfg, logger, rtslib_mod=rtslib_mod) as master_iscsi:
            cs.verify_master_quiescent(
                master_cfg,
                allow_dry_run_lio_open=bool(getattr(master_iscsi, "dry_run_would_detach", False)),
            )
            with cs.CloneServingQuiesce(
                cfg.vg,
                clone_lv,
                logger,
                rtslib_mod=rtslib_mod,
                dry_run=cfg.dry_run,
                defer_lio_save=master_iscsi.has_detached,
                storage_backend=cfg_backend,
            ) as lease:
                if lease.skipped_reason is not None:
                    raise CloneChangesError(
                        f"Cannot scan {clone_lv} while it is in use: {lease.skipped_reason}"
                    )
                if cfg.dry_run:
                    report["dry_run"] = True
                    report["roots"] = list(cfg.scan_roots)
                    logger.log(
                        f"[DRY-RUN] Would scan {cfg.vg}/{clone_lv} against {cfg.master_lv} "
                        "(no mounts or state writes performed)."
                    )
                    return report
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
        _cleanup_empty_mount_dirs(cleanup_dirs)

    changed_records.sort(key=lambda item: item["path"])
    report["files"] = changed_records
    report["scanned_at"] = _now()
    after_info = nc.query_lv_info(cfg.vg, clone_lv, backend=cfg_backend)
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
    dir_case_cache: dict[Path, dict[str, str] | None] | None = None,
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
            if dir_case_cache is not None:
                cached_parent = dir_case_cache.get(parent_dir)
                if cached_parent is not None:
                    cached_parent[part.casefold()] = part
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
    dir_case_cache: dict[Path, dict[str, str] | None] | None = None,
) -> str | None:
    """Return an existing sibling whose name differs only by case, if any."""
    folded = name.casefold()
    if dir_case_cache is not None:
        if parent in dir_case_cache:
            cached = dir_case_cache[parent]
            if cached is not None:
                existing = cached.get(folded)
                return existing if (existing is not None and existing != name) else None
            # Sentinel None: directory exceeds cache cap; fall through to streaming scan.
        else:
            total_cached = sum(len(v) for v in dir_case_cache.values() if v is not None)
            if total_cached >= _DIR_CASE_CACHE_MAX_TOTAL_ENTRIES:
                dir_case_cache.clear()
            cached_map: dict[str, str] | None = {}
            conflict_found: str | None = None
            try:
                with os.scandir(parent) as iterator:
                    for entry in iterator:
                        ename = entry.name
                        efold = ename.casefold()
                        if efold == folded and ename != name and conflict_found is None:
                            conflict_found = ename
                        if cached_map is not None:
                            if len(cached_map) >= _DIR_CASE_CACHE_MAX_DIR_ENTRIES:
                                # Huge flat directory (e.g. PGR 1M files): abort caching to save RAM.
                                cached_map = None
                                if conflict_found is not None:
                                    break
                            else:
                                cached_map.setdefault(efold, ename)
            except OSError:
                return None
            dir_case_cache[parent] = cached_map
            return conflict_found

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
    backup_destination: Path | None = None,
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
        backed_up = False
        if backup_destination is not None and os.path.lexists(destination):
            backup_destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(destination, backup_destination)
            backed_up = True
        try:
            os.replace(tmp_path, destination)
            tmp_path = None
        except BaseException:
            if backed_up and backup_destination is not None and os.path.lexists(backup_destination):
                try:
                    os.replace(backup_destination, destination)
                except OSError:
                    pass
            raise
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
    sorted_files: list[tuple[str, Mapping[str, Any]]] = []
    for item in files:
        path = str(item.get("path") or "")
        if path:
            by_path[path] = item
            sorted_files.append((path, item))
    sorted_files.sort(key=lambda pair: pair[0])
    sorted_paths = [pair[0] for pair in sorted_files]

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
        idx = bisect.bisect_left(sorted_paths, prefix)
        while idx < len(sorted_paths) and sorted_paths[idx].startswith(prefix):
            path, item = sorted_files[idx]
            matched_any_child = True
            if item.get("status") == "eligible":
                chosen[path] = dict(item)
            idx += 1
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
    backup_root_by_path: Mapping[str, tuple[Path, str]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Copy `chosen` files from mounted RO `clone_root` into mounted RW `master_root`."""
    merged: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    verified_dest_dirs: set[Path] = set()
    verified_src_dirs: set[Path] = set()
    dir_case_cache: dict[Path, dict[str, str] | None] = {}

    wanted_folds_by_parent: dict[Path, set[str]] = {}
    for item in chosen:
        rel = str(item["path"])
        dest = master_root / rel
        wanted_folds_by_parent.setdefault(dest.parent, set()).add(dest.name.casefold())
    precomputed_conflicts: dict[Path, dict[str, str]] = {}
    for parent, wanted_folds in wanted_folds_by_parent.items():
        if not parent.is_dir() or parent.is_symlink():
            continue
        found: dict[str, str] = {}
        try:
            with os.scandir(parent) as it:
                for entry in it:
                    folded = entry.name.casefold()
                    if folded in wanted_folds:
                        found[folded] = entry.name
        except OSError:
            continue
        precomputed_conflicts[parent] = found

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
                pre_map = precomputed_conflicts.get(destination.parent)
                if pre_map is not None:
                    existing_name = pre_map.get(destination.name.casefold())
                    conflict = (
                        existing_name
                        if existing_name is not None and existing_name != destination.name
                        else None
                    )
                else:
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

            backup_spec = backup_root_by_path.get(rel) if backup_root_by_path else None
            backup_dest = (backup_spec[0] / rel) if backup_spec else None
            digest = _copy_to_master(
                source,
                destination,
                expected_sha256=(None if allow else vendor_hashes.get(rel)),
                verified_source_dirs=verified_src_dirs,
                sync_file=False,
                check_magic=True,
                before_write=_prepare_dest,
                backup_destination=backup_dest,
            )
            destination_exists = destination_state["exists"]
            backup_rel = f"{backup_spec[1]}/{rel}" if (destination_exists and backup_spec) else ""
            cached_parent = dir_case_cache.get(destination.parent)
            if cached_parent is not None:
                cached_parent[destination.name.casefold()] = destination.name
            merged.append(
                {
                    "path": rel,
                    "sha256": digest,
                    "size": int(src_st.st_size),
                    "overwritten": destination_exists,
                    "backup_rel_path": backup_rel,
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
    raw_files = report.get("files") or []
    files_list = list(raw_files) if not isinstance(raw_files, list) else raw_files
    merged_by_path = {str(entry["path"]): entry for entry in merged}
    for idx, item in enumerate(files_list):
        if not isinstance(item, Mapping):
            continue
        entry = merged_by_path.get(str(item.get("path") or ""))
        if entry is not None:
            if not isinstance(item, dict):
                item = dict(item)
                files_list[idx] = item
            item["status"] = "merged"
            item["merged_at"] = now_ts
            item["sha256"] = entry["sha256"]
    report["files"] = files_list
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
        with cs.MasterIscsiQuiesce(master_cfg, logger, rtslib_mod=rtslib_mod) as master_iscsi:
            cs.verify_master_quiescent(
                master_cfg,
                allow_dry_run_lio_open=bool(getattr(master_iscsi, "dry_run_would_detach", False)),
            )
            with cs.CloneServingQuiesce(
                cfg.vg,
                clone_lv,
                logger,
                rtslib_mod=rtslib_mod,
                defer_lio_save=master_iscsi.has_detached,
                storage_backend=getattr(cfg, "storage_backend", None),
            ) as lease:
                if lease.skipped_reason is not None:
                    raise CloneChangesError(
                        f"Cannot merge {clone_lv} while it is in use: {lease.skipped_reason}"
                    )
                for directory in cleanup_dirs:
                    directory.mkdir(parents=True, exist_ok=True)

                is_zfs = nc.is_zfs_backend(getattr(cfg, "storage_backend", None))
                if is_zfs and not cfg.dry_run:
                    import zfs_backend as zb

                    zb.create_pre_mutation_snapshot(
                        zb.zvol_dataset_name(cfg.vg, cfg.master_lv),
                        tag=f"pre-merge-{clone_lv}",
                        logger=logger,
                        dry_run=False,
                    )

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
        _cleanup_empty_mount_dirs(cleanup_dirs)

    if merged:
        new_ms = bump_master_for_paths(
            cfg.state_dir_path,
            updated_by=f"manual:{clone_lv}",
            paths=[str(m["path"]) for m in merged],
            sizes={str(m["path"]): int(m.get("size") or 0) for m in merged},
        )
        if nc.is_zfs_backend(getattr(cfg, "storage_backend", None)) and not cfg.dry_run:
            try:
                import zfs_backend as zb

                zb.ensure_master_generation_snapshot(
                    zb.zvol_dataset_name(cfg.vg, cfg.master_lv),
                    generation=int(new_ms.get("master_gen", 0)),
                    logger=logger,
                    dry_run=False,
                )
            except Exception as exc:
                logger.log(f"[ZFS][WARN] Could not snapshot master after merge: {exc}")
    return _finalize_merge_report(cfg, clone_lv, report, merged, failed, logger)


_ORIG_SCAN_CLONE = scan_clone
_ORIG_MERGE_SELECTION = merge_selection


def _is_binary_consistency_blocker(record: Mapping[str, Any]) -> bool:
    if record.get("status") != "blocked":
        return False
    rel = str(record.get("path") or "")
    ext = _extension(rel)
    if ext in _BINARY_CONSISTENCY_EXTENSIONS:
        return True
    reason = str(record.get("reason") or "").casefold()
    return "executable" in reason


def _compiled_client_local_paths(state_dir_path: Path) -> list[tuple[str, str]]:
    """Return compiled matcher entries for all enabled client-local redirect paths."""
    try:
        reg = wr.get_redirects(state_dir_path)
    except Exception:
        return []
    rels = [
        str(e.get("master_rel_path") or "")
        for e in (reg.get("entries") or [])
        if e.get("enabled", True) and e.get("master_rel_path")
    ]
    return _compile_whitelist(rels)


def _collect_ai_extra_roots(
    clone_root: Path,
    existing_roots: Sequence[str],
    state_dir_path: Path,
) -> tuple[list[str], list[str]]:
    """
    Collect targeted non-whitelisted game roots for AI Mode without scanning the
    whole disk:
      1. Any game marked ``awaiting_first_play`` in ``ai_known_games.json``.
      2. Unwhitelisted 1-level Steam/HoYo game directories when resource merge
         or local redirect detection is active.

    Returns ``(extra_roots, awaiting_scope_ids)``.
    """
    cfg = aia.get_config(state_dir_path)
    if cfg.get("mode", "off") == "off":
        return ([], [])

    existing_folded = [r.strip("/").casefold() for r in existing_roots if r.strip("/")]

    def _already_covered(rel: str) -> bool:
        rf = rel.strip("/").casefold()
        for ex in existing_folded:
            if rf == ex or rf.startswith(ex + "/"):
                return True
        return False

    extra: list[str] = []
    seen: set[str] = set()
    awaiting_scopes: list[str] = []

    def _add(rel: str) -> None:
        cleaned = rel.strip("/")
        if not cleaned:
            return
        cf = cleaned.casefold()
        if cf in seen or _already_covered(cleaned):
            return
        cand = clone_root / cleaned
        if cand.is_dir() and not cand.is_symlink():
            seen.add(cf)
            extra.append(cleaned)

    for gmeta in aia.get_awaiting_first_play_roots(state_dir_path):
        rel_p = str(gmeta.get("install_rel_path") or "").strip("/")
        sid = str(gmeta.get("scope_id") or "")
        if rel_p and (clone_root / rel_p).is_dir():
            if sid:
                awaiting_scopes.append(sid)
            _add(rel_p)

    if cfg.get("enable_resource_merge", True) or cfg.get("enable_local_folder_redirects", True):
        for container in ("SteamLibrary/steamapps/common", "hoyo"):
            cdir = clone_root / container
            if not cdir.is_dir() or cdir.is_symlink():
                continue
            try:
                with os.scandir(cdir) as it:
                    entries_sorted = sorted(it, key=lambda e: e.name.casefold())
                for entry in entries_sorted:
                    if entry.is_dir(follow_symlinks=False) and not entry.name.startswith("."):
                        _add(f"{container}/{entry.name}")
            except OSError:
                pass

    return (extra, awaiting_scopes)


def ai_triage_clone(
    cfg: CloneChangeConfig,
    clone_lv: str,
    logger: nc.RunLogger,
    *,
    defer_advisory_ai: bool = False,
) -> dict[str, Any]:
    """
    Targeted AI triage on a disconnected clone (used when per-clone auto-merge is OFF
    or triggered explicitly). Scans only new-game / game-library directories — never
    the whole disk. In ``advisory`` mode, logs decisions only (zero disk writes).
    In ``on`` mode, updates whitelist/win_redirects and merges AI-approved safe assets.
    """
    ai_cfg = aia.get_config(cfg.state_dir_path)
    ai_mode = ai_cfg.get("mode", "off")
    if ai_mode == "off":
        return {"clone": clone_lv, "mode": "off", "decisions": [], "merged": [], "failed": [], "skipped": True}

    vm_sched_block = aia.check_vm_schedule_blocks_ai(ai_cfg, cfg.state_dir_path)
    if vm_sched_block:
        logger.log(f"[AI] {clone_lv}: {vm_sched_block}")
        return {
            "clone": clone_lv,
            "mode": ai_mode,
            "decisions": [],
            "merged": [],
            "failed": [],
            "skipped": True,
            "reason": vm_sched_block,
        }

    cfg_backend = getattr(cfg, "storage_backend", None)
    lv_info = nc.query_lv_info(cfg.vg, clone_lv, backend=cfg_backend)
    if lv_info is None or not lv_info.is_active:
        raise CloneChangesError(f"Clone LV {cfg.vg}/{clone_lv} is missing or inactive.")

    master_state = get_master_state(cfg.state_dir_path)
    lineage = get_clone_lineage(clone_lv, cfg.state_dir_path)
    clone_base_gen: int | None = None
    if lineage is not None:
        uuid_ok = (
            not lineage["clone_lv_uuid"]
            or not lv_info.lv_uuid
            or lineage["clone_lv_uuid"] == lv_info.lv_uuid
        )
        if uuid_ok:
            clone_base_gen = int(lineage["base_gen"])

    # Tier 0 (ZFS): O(1) `written == 0` fast exit works even if master_gen moved ahead!
    if not cfg.dry_run and nc.is_zfs_backend(cfg_backend):
        written_b = lv_info.written_bytes
        if written_b is None:
            import zfs_backend as zb

            written_b = zb.query_zvol_written_bytes(cfg.vg, clone_lv)
        if written_b == 0:
            logger.log(
                f"[AI] {clone_lv}: ZFS written=0 bytes since origin snapshot; "
                "skipping mount and AI triage."
            )
            return {
                "clone": clone_lv,
                "mode": ai_mode,
                "decisions": [],
                "merged": [],
                "failed": [],
                "skipped": True,
                "reason": "no block writes detected (zfs written=0)",
                "master_gen_before": int(master_state["master_gen"]),
            }

    # Tier 0 (LVM): Zero-mount thin_delta fast exit when clone has no block writes vs master.
    if (
        not cfg.dry_run
        and clone_base_gen is not None
        and clone_base_gen == int(master_state["master_gen"])
        and lv_info.thin_id is not None
    ):
        master_info = nc.query_lv_info(cfg.vg, cfg.master_lv, backend=cfg_backend)
        if master_info is not None and master_info.thin_id is not None:
            changed_blocks = nc.query_thin_delta_changed_blocks(
                cfg.vg,
                cfg.thinpool_lv,
                master_info.thin_id,
                lv_info.thin_id,
            )
            if changed_blocks == 0:
                logger.log(
                    f"[AI] {clone_lv}: thin_delta reports 0 changed blocks vs "
                    f"{cfg.master_lv} (gen {clone_base_gen}); skipping mount and AI triage."
                )
                return {
                    "clone": clone_lv,
                    "mode": ai_mode,
                    "decisions": [],
                    "merged": [],
                    "failed": [],
                    "skipped": True,
                    "reason": "no block writes detected (thin_delta=0)",
                    "master_gen_before": int(master_state["master_gen"]),
                }
    wl_info = get_whitelist(cfg.state_dir_path)
    compiled_whitelist = _compile_whitelist(wl_info["entries"])
    vendor_hashes = _load_vendor_hashes(cfg.state_dir_path)
    smart_opts = dict(wl_info.get("smart_options") or default_smart_options())
    first_winner_enabled = bool(smart_opts.get("first_winner_enabled", True))
    incomplete_guard = bool(smart_opts.get("incomplete_download_guard", True))
    binary_guard = bool(smart_opts.get("binary_consistency_guard", True))
    exclude_dirs = frozenset(str(d).casefold() for d in (smart_opts.get("exclude_dirs") or ()))
    exclude_globs = tuple(str(g).casefold() for g in (smart_opts.get("exclude_globs") or ()))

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

    report: dict[str, Any] = {
        "version": 2,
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
    ai_res: dict[str, Any] = {"mode": ai_mode, "decisions": [], "merge_approved_paths": []}
    merged: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    skipped_scopes: list[dict[str, Any]] = []
    awaiting_scopes: list[str] = []
    pending_advisory_eval: dict[str, Any] | None = None

    try:
        with scan_run(clone_lv, cfg.state_dir_path) as token:
            def cancel_requested() -> bool:
                return scan_cancel_requested(clone_lv, token, cfg.state_dir_path)

            _assert_not_maintenance_mounted(cfg, clone_lv)
            with cs.MasterIscsiQuiesce(master_cfg, logger, rtslib_mod=rtslib_mod) as master_iscsi:
                cs.verify_master_quiescent(
                    master_cfg,
                    allow_dry_run_lio_open=bool(getattr(master_iscsi, "dry_run_would_detach", False)),
                )
                with cs.CloneServingQuiesce(
                    cfg.vg,
                    clone_lv,
                    logger,
                    rtslib_mod=rtslib_mod,
                    dry_run=cfg.dry_run,
                    defer_lio_save=master_iscsi.has_detached,
                    storage_backend=cfg_backend,
                ) as lease:
                    if lease.skipped_reason is not None:
                        raise CloneChangesError(
                            f"Cannot AI-triage {clone_lv} while in use: {lease.skipped_reason}"
                        )
                    if cfg.dry_run:
                        logger.log(
                            f"[DRY-RUN] Would run AI triage on {cfg.vg}/{clone_lv} "
                            "(no mounts or state writes performed)."
                        )
                        return {
                            "clone": clone_lv,
                            "mode": ai_mode,
                            "dry_run": True,
                            "decisions": [],
                            "merged": [],
                            "failed": [],
                            "skipped": True,
                            "master_gen_before": int(master_state["master_gen"]),
                        }
                    for directory in cleanup_dirs:
                        directory.mkdir(parents=True, exist_ok=True)
                    with MountClass(clone_cfg_mount, logger, read_only=True) as clone_root:
                        with MountClass(scan_master_mount, logger, read_only=True) as master_ro_root:
                            if ai_cfg.get("enable_new_game_detection", True):
                                try:
                                    aia.detect_new_games_on_mount(
                                        master_ro_root,
                                        trigger="first_play_watch",
                                        base=cfg.state_dir_path,
                                        vm_name=cfg.vm_name,
                                        run_as_user=cfg.run_as_user,
                                        logger=logger,
                                    )
                                except Exception as exc:
                                    logger.log(f"[AI][WARN] New game detection failed: {exc}")

                            extra_roots, awaiting_scopes = _collect_ai_extra_roots(
                                clone_root, (), cfg.state_dir_path
                            )
                            incomplete_markers: dict[str, list[str]] = {}
                            if incomplete_guard:
                                for gsc, reason_txt in _detect_incomplete_steam_games(clone_root).items():
                                    incomplete_markers.setdefault(gsc, []).append(reason_txt)
                            changed_records: list[dict[str, Any]] = []
                            if extra_roots:
                                scan_cfg = replace(cfg, scan_roots=tuple(extra_roots))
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
                                    allow_overwrite=False,
                                    exclude_dirs=exclude_dirs,
                                    exclude_globs=exclude_globs,
                                    dedup_identical=True,
                                    incomplete_markers=(incomplete_markers if incomplete_guard else None),
                                    explicit_roots=extra_roots,
                                )
                            report["files"] = changed_records
                            report["scanned_at"] = _now()

                        if report.get("error"):
                            raise CloneChangesError(f"AI triage scan failed: {report['error']}")
                        if changed_records and not report.get("cancelled"):
                            trigger_name = "first_play_watch" if awaiting_scopes else "auto_merge"
                            if ai_mode == "advisory":
                                fast_res = aia.resolve_fast_and_cached_advisory(
                                    changed_records,
                                    clone_lv=clone_lv,
                                    trigger=trigger_name,
                                    base=cfg.state_dir_path,
                                    logger=logger,
                                )
                                ai_res["decisions"] = list(fast_res.get("resolved_decisions") or [])
                                unrecognized = list(fast_res.get("unrecognized_records") or [])
                                if unrecognized:
                                    pending_advisory_eval = {
                                        "records": unrecognized,
                                        "trigger": trigger_name,
                                        "awaiting_scopes": list(awaiting_scopes),
                                    }
                                else:
                                    logger.log(
                                        f"[AI:ADVISORY] {clone_lv}: all {len(ai_res['decisions'])} "
                                        "changed folder(s) recognized by manifest/fast-rules/cache; "
                                        "skipping LLM triage."
                                    )
                                    if awaiting_scopes:
                                        aia.mark_games_first_play_reviewed(
                                            awaiting_scopes, cfg.state_dir_path
                                        )
                            else:
                                ai_res = aia.evaluate_clone_changes(
                                    changed_records,
                                    clone_lv=clone_lv,
                                    trigger=trigger_name,
                                    base=cfg.state_dir_path,
                                    vm_name=cfg.vm_name,
                                    run_as_user=cfg.run_as_user,
                                    allow_defer=True,
                                    logger=logger,
                                )
                                if awaiting_scopes:
                                    aia.mark_games_first_play_reviewed(awaiting_scopes, cfg.state_dir_path)

                                approved_paths = list(ai_res.get("merge_approved_paths") or [])
                                redirects_added = list(ai_res.get("redirects_added") or [])
                                merge_dec_map = dict(ai_res.get("merge_decision_id_by_path") or {})
                                guarded_scopes: set[str] = set()
                                records_by_scope: dict[str, list[dict[str, Any]]] = {}
                                for rec in changed_records:
                                    rp = str(rec.get("path") or "")
                                    esc = str(rec.get("scope") or resolve_game_scope(rp)[1])
                                    records_by_scope.setdefault(esc, []).append(rec)
                                for esc, recs in records_by_scope.items():
                                    sample_path = str(recs[0].get("path") or "")
                                    gscope = str(
                                        recs[0].get("game_scope")
                                        or resolve_game_scope(sample_path)[0]
                                    )
                                    if first_winner_enabled:
                                        eff_gen, _eff_by = scope_effective_gen(master_state, esc, sample_path)
                                        if clone_base_gen is not None and eff_gen > clone_base_gen:
                                            guarded_scopes.add(esc)
                                            continue
                                        if clone_base_gen is None and eff_gen > 0:
                                            sc_meta = (master_state.get("scopes") or {}).get(esc) or {}
                                            last_ts = sc_meta.get("last_updated_at")
                                            if isinstance(last_ts, (int, float)) and all(
                                                (int(r.get("mtime_ns") or 0) / 1e9) < float(last_ts)
                                                for r in recs
                                            ):
                                                guarded_scopes.add(esc)
                                                continue
                                    if incomplete_guard and gscope in incomplete_markers:
                                        guarded_scopes.add(esc)
                                        continue
                                    if binary_guard and any(_is_binary_consistency_blocker(r) for r in recs):
                                        guarded_scopes.add(esc)
                                        continue
                                if guarded_scopes:
                                    for gs in sorted(guarded_scopes):
                                        if not any(e.get("scope") == gs for e in skipped_scopes):
                                            skipped_scopes.append(
                                                {"scope": gs, "reason": "deferred by deterministic AI triage guard"}
                                            )
                                    filtered_approved: list[str] = []
                                    for p in approved_paths:
                                        if _is_binary_consistency_blocker(
                                            {"path": p, "status": "blocked"} if _extension(p) in _BINARY_CONSISTENCY_EXTENSIONS else {}
                                        ):
                                            continue
                                        p_scope = resolve_game_scope(p)[1]
                                        if p_scope in guarded_scopes:
                                            continue
                                        filtered_approved.append(p)
                                    removed = set(approved_paths) - set(filtered_approved)
                                    for rec in changed_records:
                                        if rec.get("path") in removed or (
                                            str(rec.get("scope") or resolve_game_scope(str(rec.get("path") or ""))[1])
                                            in guarded_scopes
                                        ):
                                            rec["status"] = "skipped"
                                            rec["reason"] = "deferred by deterministic AI triage guard"
                                    approved_paths = filtered_approved
                                if ai_mode == "on" and (approved_paths or redirects_added) and not cfg.dry_run:
                                    compiled_whitelist = _compile_whitelist(
                                        get_whitelist(cfg.state_dir_path)["entries"]
                                    )
                                    client_local_compiled = _compiled_client_local_paths(cfg.state_dir_path)
                                    approved_paths = [
                                        p for p in approved_paths
                                        if not _matches_compiled_whitelist(p, client_local_compiled)
                                    ]
                                    approved_set = set(approved_paths)
                                    for rec in changed_records:
                                        if rec.get("path") in approved_set and not _is_binary_consistency_blocker(rec):
                                            rec["status"] = "eligible"
                                            rec["reason"] = "AI ON mode approved shared resource"
                                    chosen = _expand_selection(report, approved_paths) if approved_paths else []
                                    with MountClass(merge_master_mount, logger, read_only=False) as master_rw_root:
                                        if redirects_added:
                                            wr.sync_master_manifest(
                                                master_rw_root,
                                                wr.get_redirects(cfg.state_dir_path)["entries"],
                                                logger=logger,
                                            )
                                        if chosen:
                                            backup_map = {
                                                p: (
                                                    master_rw_root / aia.AI_BACKUP_DIR_NAME / dec_id,
                                                    f"{aia.AI_BACKUP_DIR_NAME}/{dec_id}",
                                                )
                                                for p, dec_id in merge_dec_map.items()
                                                if p in approved_set and dec_id
                                            }
                                            merged, failed = _merge_mounted_selection(
                                                clone_root,
                                                master_rw_root,
                                                chosen,
                                                logger,
                                                compiled_whitelist=compiled_whitelist,
                                                vendor_hashes=vendor_hashes,
                                                allow_overwrite=True,
                                                backup_root_by_path=backup_map,
                                            )
                                            if merged and merge_dec_map:
                                                aia.attach_merged_files_to_decisions(
                                                    merged,
                                                    merge_dec_map,
                                                    base=cfg.state_dir_path,
                                                )
                        elif awaiting_scopes:
                            aia.mark_games_first_play_reviewed(awaiting_scopes, cfg.state_dir_path)
                    if master_iscsi.has_detached:
                        master_iscsi.mark_lio_save_needed()
    finally:
        _cleanup_empty_mount_dirs(cleanup_dirs)

    if pending_advisory_eval and not defer_advisory_ai:
        ai_res = aia.evaluate_clone_changes(
            pending_advisory_eval["records"],
            clone_lv=clone_lv,
            trigger=pending_advisory_eval["trigger"],
            base=cfg.state_dir_path,
            vm_name=cfg.vm_name,
            run_as_user=cfg.run_as_user,
            allow_defer=True,
            logger=logger,
        )
        if pending_advisory_eval["awaiting_scopes"]:
            aia.mark_games_first_play_reviewed(
                pending_advisory_eval["awaiting_scopes"], cfg.state_dir_path
            )
        pending_advisory_eval = None

    if merged:
        new_ms = bump_master_for_paths(
            cfg.state_dir_path,
            updated_by=f"ai:{clone_lv}",
            paths=[str(m["path"]) for m in merged],
            sizes={str(m["path"]): int(m.get("size") or 0) for m in merged},
        )
        if nc.is_zfs_backend(getattr(cfg, "storage_backend", None)) and not cfg.dry_run:
            try:
                import zfs_backend as zb

                zb.ensure_master_generation_snapshot(
                    zb.zvol_dataset_name(cfg.vg, cfg.master_lv),
                    generation=int(new_ms.get("master_gen", 0)),
                    logger=logger,
                    dry_run=False,
                )
            except Exception as exc:
                logger.log(f"[ZFS][WARN] Could not snapshot master after AI merge: {exc}")
        _finalize_merge_report(cfg, clone_lv, report, merged, failed, logger)

    out: dict[str, Any] = {
        "clone": clone_lv,
        "mode": ai_mode,
        "decisions": ai_res.get("decisions") or [],
        "merged": merged,
        "failed": failed,
        "skipped": not bool(merged),
        "skipped_scopes": skipped_scopes,
        "master_gen_before": int(master_state["master_gen"]),
    }
    if pending_advisory_eval and defer_advisory_ai:
        out["pending_advisory_ai"] = pending_advisory_eval
    return out


def auto_merge_clone(
    cfg: CloneChangeConfig,
    clone_lv: str,
    logger: nc.RunLogger,
    *,
    defer_advisory_ai: bool = False,
) -> dict[str, Any]:
    """Smart disconnect auto-merge with lineage first-winner dedup & safety guards.

    Used by the disconnect watcher whenever an opted-in clone disconnects:
      - Tier 0: Optional `thin_delta` zero-write fast exit when clone matches master gen.
      - Tier 1: O(1) per-game/per-pack scope generation gate (First-Winner dedup so
        if 2 clients update the same game, only the first clean client merges it,
        while disjoint additive voice/option packs are still both kept).
      - Tier 2: Pruned fast scan (skipping logs, configs, shader caches, temp dirs),
        content-hash dedup, incomplete-download rejection, and blocked-binary
        consistency checks.
    """
    ai_cfg = aia.get_config(cfg.state_dir_path)
    ai_mode = ai_cfg.get("mode", "off")
    ai_active = ai_mode in ("advisory", "on")
    if ai_active:
        ai_vm_sched_block = aia.check_vm_schedule_blocks_ai(ai_cfg, cfg.state_dir_path)
        if ai_vm_sched_block:
            logger.log(f"[AI] {clone_lv}: {ai_vm_sched_block}")
            ai_active = False

    wl_info = get_whitelist(cfg.state_dir_path)
    entries = list(wl_info["entries"])
    smart_opts = dict(wl_info.get("smart_options") or default_smart_options())
    if not entries and not ai_active:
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
                "skipped_scopes": [],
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
        result.setdefault("skipped_scopes", [])
        return result

    cfg_backend = getattr(cfg, "storage_backend", None)
    lv_info = nc.query_lv_info(cfg.vg, clone_lv, backend=cfg_backend)
    if lv_info is None:
        raise CloneChangesError(f"Clone LV {cfg.vg}/{clone_lv} does not exist.")
    if not lv_info.is_active:
        raise CloneChangesError(
            f"Clone LV {cfg.vg}/{clone_lv} is inactive (attr={lv_info.attr})."
        )

    master_state = get_master_state(cfg.state_dir_path)
    lineage = get_clone_lineage(clone_lv, cfg.state_dir_path)
    clone_base_gen: int | None = None
    if lineage is not None:
        uuid_ok = (
            not lineage["clone_lv_uuid"]
            or not lv_info.lv_uuid
            or lineage["clone_lv_uuid"] == lv_info.lv_uuid
        )
        if uuid_ok:
            clone_base_gen = int(lineage["base_gen"])
        else:
            logger.log(
                f"[AUTO-MERGE] {clone_lv}: snapshot UUID changed since recorded lineage; "
                "falling back to content-verified diff."
            )

    first_winner_enabled = bool(smart_opts.get("first_winner_enabled", True))
    additive_enabled = bool(smart_opts.get("additive_packs_enabled", True))
    incomplete_guard = bool(smart_opts.get("incomplete_download_guard", True))
    binary_guard = bool(smart_opts.get("binary_consistency_guard", True))
    exclude_dirs = frozenset(str(d).casefold() for d in (smart_opts.get("exclude_dirs") or ()))
    exclude_globs = tuple(str(g).casefold() for g in (smart_opts.get("exclude_globs") or ()))

    # Tier 0 (ZFS): O(1) `written == 0` fast exit works even if master_gen moved ahead!
    if nc.is_zfs_backend(cfg_backend):
        written_b = lv_info.written_bytes
        if written_b is None:
            import zfs_backend as zb

            written_b = zb.query_zvol_written_bytes(cfg.vg, clone_lv)
        if written_b == 0:
            logger.log(
                f"[AUTO-MERGE] {clone_lv}: ZFS written=0 bytes since origin snapshot; skipping mount."
            )
            summary_payload = {
                "clone": clone_lv,
                "merged_count": 0,
                "failed_count": 0,
                "skipped": True,
                "reason": "no block writes detected (zfs written=0)",
                "merged_scopes": [],
                "skipped_scopes": [],
                "clone_base_gen": clone_base_gen,
                "master_gen_after": int(master_state["master_gen"]),
            }
            save_last_auto_merge(clone_lv, summary_payload, cfg.state_dir_path)
            return {
                "clone": clone_lv,
                "merged": [],
                "failed": [],
                "report": None,
                "skipped": True,
                "reason": summary_payload["reason"],
                "merged_scopes": [],
                "skipped_scopes": [],
            }

    # Tier 0 (LVM): Zero-mount thin_delta fast exit when clone shares master's current generation.
    if (
        clone_base_gen is not None
        and clone_base_gen == int(master_state["master_gen"])
        and lv_info.thin_id is not None
    ):
        master_info = nc.query_lv_info(cfg.vg, cfg.master_lv, backend=cfg_backend)
        if master_info is not None and master_info.thin_id is not None:
            changed_blocks = nc.query_thin_delta_changed_blocks(
                cfg.vg,
                cfg.thinpool_lv,
                master_info.thin_id,
                lv_info.thin_id,
            )
            if changed_blocks == 0:
                logger.log(
                    f"[AUTO-MERGE] {clone_lv}: thin_delta reports 0 changed blocks vs "
                    f"{cfg.master_lv} (gen {clone_base_gen}); skipping mount."
                )
                summary_payload = {
                    "clone": clone_lv,
                    "merged_count": 0,
                    "failed_count": 0,
                    "skipped": True,
                    "reason": "no block writes detected (thin_delta=0)",
                    "merged_scopes": [],
                    "skipped_scopes": [],
                    "clone_base_gen": clone_base_gen,
                    "master_gen_after": int(master_state["master_gen"]),
                }
                save_last_auto_merge(clone_lv, summary_payload, cfg.state_dir_path)
                return {
                    "clone": clone_lv,
                    "merged": [],
                    "failed": [],
                    "report": None,
                    "skipped": True,
                    "reason": summary_payload["reason"],
                    "merged_scopes": [],
                    "skipped_scopes": [],
                }

    compiled_whitelist = _compile_whitelist(entries)
    vendor_hashes = _load_vendor_hashes(cfg.state_dir_path)
    report: dict[str, Any] = {
        "version": 2,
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
        "clone_base_gen": clone_base_gen,
        "master_gen_before": int(master_state["master_gen"]),
        "skipped_scopes": [],
        "merged_scopes": [],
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
    skipped_scopes: list[dict[str, Any]] = []
    skipped_scope_keys: set[str] = set()
    did_merge = False

    def _record_skipped_scope(scope_id: str, reason: str, **extra: Any) -> None:
        if scope_id in skipped_scope_keys:
            return
        skipped_scope_keys.add(scope_id)
        entry = {"scope": scope_id, "reason": reason, **extra}
        skipped_scopes.append(entry)
        logger.log(f"[AUTO-MERGE] {clone_lv}: skipped scope '{scope_id}' ({reason}).")

    try:
        with scan_run(clone_lv, cfg.state_dir_path) as token:
            def cancel_requested() -> bool:
                return scan_cancel_requested(clone_lv, token, cfg.state_dir_path)

            _assert_not_maintenance_mounted(cfg, clone_lv)
            with cs.MasterIscsiQuiesce(master_cfg, logger, rtslib_mod=rtslib_mod) as master_iscsi:
                cs.verify_master_quiescent(
                    master_cfg,
                    allow_dry_run_lio_open=bool(getattr(master_iscsi, "dry_run_would_detach", False)),
                )
                with cs.CloneServingQuiesce(
                    cfg.vg,
                    clone_lv,
                    logger,
                    rtslib_mod=rtslib_mod,
                    dry_run=cfg.dry_run,
                    defer_lio_save=master_iscsi.has_detached,
                    storage_backend=cfg_backend,
                ) as lease:
                    if lease.skipped_reason is not None:
                        raise CloneChangesError(
                            f"Cannot scan {clone_lv} while it is in use: {lease.skipped_reason}"
                        )
                    for directory in cleanup_dirs:
                        directory.mkdir(parents=True, exist_ok=True)

                    with MountClass(clone_cfg_mount, logger, read_only=True) as clone_root:
                        # Tier 1: Expand container roots & apply O(1) generation gate.
                        expanded_roots = _expand_auto_merge_roots(
                            clone_root, entries, exclude_dirs=exclude_dirs
                        )
                        roots_to_scan: list[str] = []
                        for r in expanded_roots:
                            _gscope, core_scope, is_add_root = resolve_game_scope(f"{r}/__probe__")
                            if first_winner_enabled and clone_base_gen is not None:
                                eff_gen, eff_by = scope_effective_gen(master_state, core_scope, r)
                                if eff_gen > clone_base_gen:
                                    if additive_enabled and not is_add_root and _root_may_contain_additive_subscopes(r):
                                        # Core is stale, but scan for disjoint additive packs (e.g. Lang_ko).
                                        roots_to_scan.append(r)
                                        _record_skipped_scope(
                                            core_scope,
                                            f"already updated on master by {eff_by or 'earlier update'} "
                                            f"(gen {eff_gen} > clone base gen {clone_base_gen}); "
                                            "checking additive packs only",
                                            winner=eff_by,
                                            master_gen=eff_gen,
                                            clone_base_gen=clone_base_gen,
                                        )
                                        continue
                                    _record_skipped_scope(
                                        core_scope,
                                        f"already updated on master by {eff_by or 'earlier update'} "
                                        f"(gen {eff_gen} > clone base gen {clone_base_gen})",
                                        winner=eff_by,
                                        master_gen=eff_gen,
                                        clone_base_gen=clone_base_gen,
                                        root=r,
                                    )
                                    continue
                            roots_to_scan.append(r)

                        incomplete_markers: dict[str, list[str]] = {}
                        if incomplete_guard:
                            for gsc, reason_txt in _detect_incomplete_steam_games(clone_root).items():
                                incomplete_markers.setdefault(gsc, []).append(reason_txt)

                        ai_extra_roots: list[str] = []
                        ai_awaiting_scopes: list[str] = []
                        ai_extra_records: list[dict[str, Any]] = []

                        if roots_to_scan or ai_active:
                            with MountClass(scan_master_mount, logger, read_only=True) as master_ro_root:
                                if ai_active and ai_cfg.get("enable_new_game_detection", True):
                                    try:
                                        aia.detect_new_games_on_mount(
                                            master_ro_root,
                                            trigger="auto_merge",
                                            base=cfg.state_dir_path,
                                            vm_name=cfg.vm_name,
                                            run_as_user=cfg.run_as_user,
                                            logger=logger,
                                        )
                                    except Exception as exc:
                                        logger.log(f"[AI][WARN] New game check failed: {exc}")

                                if roots_to_scan:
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
                                        exclude_dirs=exclude_dirs,
                                        exclude_globs=exclude_globs,
                                        dedup_identical=True,
                                        incomplete_markers=(incomplete_markers if incomplete_guard else None),
                                        explicit_roots=roots_to_scan,
                                    )
                                else:
                                    report["roots"] = []

                                if ai_active and not report.get("cancelled"):
                                    ai_extra_roots, ai_awaiting_scopes = _collect_ai_extra_roots(
                                        clone_root,
                                        roots_to_scan,
                                        cfg.state_dir_path,
                                    )
                                    if ai_extra_roots:
                                        ai_scan_cfg = replace(cfg, scan_roots=tuple(ai_extra_roots))
                                        ai_tmp_report = dict(report)
                                        ai_extra_records = _scan_mounted_roots(
                                            ai_scan_cfg,
                                            clone_lv,
                                            clone_root,
                                            master_ro_root,
                                            logger,
                                            ai_tmp_report,
                                            compiled_whitelist=compiled_whitelist,
                                            vendor_hashes=vendor_hashes,
                                            cancel_requested=cancel_requested,
                                            allow_overwrite=False,
                                            exclude_dirs=exclude_dirs,
                                            exclude_globs=exclude_globs,
                                            dedup_identical=True,
                                            incomplete_markers=(incomplete_markers if incomplete_guard else None),
                                            explicit_roots=ai_extra_roots,
                                        )
                                        if ai_tmp_report.get("cancelled"):
                                            report["cancelled"] = True
                                            report["cancel_requested_at"] = (
                                                ai_tmp_report.get("cancel_requested_at") or _now()
                                            )
                                        if ai_tmp_report.get("truncated"):
                                            report["truncated"] = True
                        else:
                            report["roots"] = []

                        if report.get("error"):
                            raise CloneChangesError(f"Scan failed: {report['error']}")
                        changed_records.sort(key=lambda item: item["path"])

                        # Group records by effective scope and apply smart guards.
                        records_by_scope: dict[str, list[dict[str, Any]]] = {}
                        for rec in changed_records:
                            escope = str(rec.get("scope") or resolve_game_scope(str(rec.get("path") or ""))[1])
                            records_by_scope.setdefault(escope, []).append(rec)

                        approved_paths: list[str] = []
                        for escope, recs in records_by_scope.items():
                            sample_path = str(recs[0].get("path") or "")
                            gscope = str(recs[0].get("game_scope") or resolve_game_scope(sample_path)[0])
                            is_additive = bool(recs[0].get("additive", False))
                            eligible_recs = [r for r in recs if r.get("status") == "eligible"]
                            if not eligible_recs:
                                continue

                            # Guard 1: Generation gate (core and per-pack additive scopes).
                            if first_winner_enabled:
                                eff_gen, eff_by = scope_effective_gen(master_state, escope, sample_path)
                                if clone_base_gen is not None and eff_gen > clone_base_gen:
                                    _record_skipped_scope(
                                        escope,
                                        f"already updated on master by {eff_by or 'earlier update'} "
                                        f"(gen {eff_gen} > clone base gen {clone_base_gen})",
                                        winner=eff_by,
                                        master_gen=eff_gen,
                                        clone_base_gen=clone_base_gen,
                                        additive=is_additive,
                                    )
                                    for r in eligible_recs:
                                        r["status"] = "skipped"
                                        r["reason"] = f"scope {escope} already merged on master by {eff_by or 'earlier update'}"
                                    continue
                                if clone_base_gen is None and eff_gen > 0:
                                    # No recorded lineage yet: avoid rolling back if all files are
                                    # strictly older than master's recorded update timestamp.
                                    sc_meta = (master_state.get("scopes") or {}).get(escope) or {}
                                    last_ts = sc_meta.get("last_updated_at")
                                    if isinstance(last_ts, (int, float)) and all(
                                        (int(r.get("mtime_ns") or 0) / 1e9) < float(last_ts)
                                        for r in eligible_recs
                                    ):
                                        _record_skipped_scope(
                                            escope,
                                            f"older than master update by {eff_by or 'earlier update'}",
                                            winner=eff_by,
                                            master_gen=eff_gen,
                                        )
                                        for r in eligible_recs:
                                            r["status"] = "skipped"
                                            r["reason"] = f"older than master update ({escope})"
                                        continue

                            # Guard 2: Incomplete download markers inside this game scope.
                            if incomplete_guard and gscope in incomplete_markers:
                                detail = "; ".join(incomplete_markers[gscope][:3])
                                _record_skipped_scope(
                                    escope,
                                    f"incomplete download detected ({detail})",
                                    incomplete=True,
                                )
                                for r in eligible_recs:
                                    r["status"] = "skipped"
                                    r["reason"] = f"incomplete download in {gscope}: {detail}"
                                continue

                            # Guard 3: Blocked binary (.exe/.dll) alongside data files.
                            if binary_guard:
                                binary_blockers = [r for r in recs if _is_binary_consistency_blocker(r)]
                                if binary_blockers:
                                    sample_bin = str(binary_blockers[0].get("path") or "")
                                    _record_skipped_scope(
                                        escope,
                                        f"binary update detected ({sample_bin}) alongside data changes; "
                                        "run server updater or review manually",
                                        binary_update=True,
                                    )
                                    for r in eligible_recs:
                                        r["status"] = "skipped"
                                        r["reason"] = f"deferred: binary file {sample_bin} also changed in {escope}"
                                    continue

                            for r in eligible_recs:
                                if r.get("path"):
                                    approved_paths.append(str(r["path"]))

                        # Always exclude configured client-local paths (configs/shader caches) from auto-merge
                        client_local_compiled = _compiled_client_local_paths(cfg.state_dir_path)
                        if client_local_compiled and approved_paths:
                            filtered_approved: list[str] = []
                            for p in approved_paths:
                                if _matches_compiled_whitelist(p, client_local_compiled):
                                    continue
                                filtered_approved.append(p)
                            if len(filtered_approved) != len(approved_paths):
                                excluded_local = set(approved_paths) - set(filtered_approved)
                                for r in changed_records:
                                    if r.get("path") in excluded_local:
                                        r["status"] = "skipped"
                                        r["reason"] = "excluded: client-local config/shader path (client_local_paths.txt)"
                                approved_paths = filtered_approved

                        # AI Mode evaluation (ADVISORY defers LLM calls until after mounts/clone detach release;
                        # ON runs inline so it can approve safe assets & exclude shaders/configs before merge)
                        ai_redirects_added: list[str] = []
                        ai_merge_dec_map: dict[str, str] = {}
                        pending_advisory_eval: dict[str, Any] | None = None
                        if ai_active and not report.get("cancelled"):
                            seen_whitelisted = {str(r.get("path") or "") for r in changed_records}
                            ai_eval_inputs: list[dict[str, Any]] = list(changed_records)
                            for extra_rec in ai_extra_records:
                                ep = str(extra_rec.get("path") or "")
                                if ep and ep not in seen_whitelisted:
                                    seen_whitelisted.add(ep)
                                    ai_eval_inputs.append(extra_rec)
                                    # Extra records default to skipped unless AI ON explicitly approves them
                                    extra_copy = dict(extra_rec)
                                    if extra_copy.get("status") != "blocked":
                                        extra_copy["status"] = "skipped"
                                        extra_copy["reason"] = "AI advisory scan (outside static whitelist)"
                                    changed_records.append(extra_copy)

                            if ai_mode == "advisory":
                                if ai_eval_inputs:
                                    ai_trigger = "first_play_watch" if ai_awaiting_scopes else "auto_merge"
                                    fast_res = aia.resolve_fast_and_cached_advisory(
                                        ai_eval_inputs,
                                        clone_lv=clone_lv,
                                        trigger=ai_trigger,
                                        base=cfg.state_dir_path,
                                        logger=logger,
                                    )
                                    unrecognized = list(fast_res.get("unrecognized_records") or [])
                                    if unrecognized:
                                        pending_advisory_eval = {
                                            "records": unrecognized,
                                            "trigger": ai_trigger,
                                            "awaiting_scopes": list(ai_awaiting_scopes),
                                        }
                                    else:
                                        logger.log(
                                            f"[AI:ADVISORY] {clone_lv}: all "
                                            f"{len(fast_res.get('resolved_decisions') or [])} "
                                            "changed folder(s) recognized by manifest/fast-rules/cache; "
                                            "skipping LLM triage."
                                        )
                                        if ai_awaiting_scopes:
                                            aia.mark_games_first_play_reviewed(
                                                ai_awaiting_scopes, cfg.state_dir_path
                                            )
                                elif ai_awaiting_scopes:
                                    aia.mark_games_first_play_reviewed(ai_awaiting_scopes, cfg.state_dir_path)
                            elif ai_eval_inputs:
                                ai_trigger = "first_play_watch" if ai_awaiting_scopes else "auto_merge"
                                ai_res = aia.evaluate_clone_changes(
                                    ai_eval_inputs,
                                    clone_lv=clone_lv,
                                    trigger=ai_trigger,
                                    base=cfg.state_dir_path,
                                    vm_name=cfg.vm_name,
                                    run_as_user=cfg.run_as_user,
                                    allow_defer=True,
                                    logger=logger,
                                )
                                if ai_mode == "on":
                                    ai_redirects_added = list(ai_res.get("redirects_added") or [])
                                    ai_merge_dec_map = dict(ai_res.get("merge_decision_id_by_path") or {})
                                    if ai_res.get("whitelisted_added"):
                                        compiled_whitelist = _compile_whitelist(
                                            get_whitelist(cfg.state_dir_path)["entries"]
                                        )
                                    excluded_set = set(ai_res.get("exclude_from_merge_paths") or [])
                                    if excluded_set:
                                        approved_paths = [p for p in approved_paths if p not in excluded_set]
                                        for r in changed_records:
                                            if r.get("path") in excluded_set:
                                                r["status"] = "skipped"
                                                r["reason"] = "excluded by AI ON mode (shader cache / config / junk)"
                                    ai_merge_set = set(ai_res.get("merge_approved_paths") or [])
                                    if ai_merge_set:
                                        # Re-check deterministic guards (client-local paths,
                                        # first-winner generation, incomplete downloads, and
                                        # scope-level binary blockers) before admitting AI ON paths.
                                        client_local_compiled = _compiled_client_local_paths(cfg.state_dir_path)
                                        ai_merge_scopes: set[str] = set()
                                        for r in changed_records:
                                            rp = str(r.get("path") or "")
                                            if rp in ai_merge_set:
                                                ai_merge_scopes.add(
                                                    str(r.get("scope") or resolve_game_scope(rp)[1])
                                                )
                                        extra_by_scope: dict[str, list[dict[str, Any]]] = {}
                                        seen_extra_paths: set[str] = set()
                                        for er in ai_extra_records:
                                            ep = str(er.get("path") or "")
                                            if ep:
                                                seen_extra_paths.add(ep)
                                            esc = str(er.get("scope") or resolve_game_scope(ep)[1])
                                            extra_by_scope.setdefault(esc, []).append(er)
                                        for er in ai_eval_inputs:
                                            ep = str(er.get("path") or "")
                                            if ep and ep in seen_extra_paths:
                                                continue
                                            esc = str(er.get("scope") or resolve_game_scope(ep)[1])
                                            if esc in ai_merge_scopes:
                                                extra_by_scope.setdefault(esc, []).append(er)

                                        blocked_ai_scopes: set[str] = set()
                                        for esc, erecs in extra_by_scope.items():
                                            sample_p = str(erecs[0].get("path") or "")
                                            gsc = str(erecs[0].get("game_scope") or resolve_game_scope(sample_p)[0])
                                            if first_winner_enabled:
                                                eff_gen, eff_by = scope_effective_gen(master_state, esc, sample_p)
                                                if clone_base_gen is not None and eff_gen > clone_base_gen:
                                                    blocked_ai_scopes.add(esc)
                                                    _record_skipped_scope(
                                                        esc,
                                                        f"already updated on master by {eff_by or 'earlier update'} "
                                                        f"(gen {eff_gen} > clone base gen {clone_base_gen})",
                                                        winner=eff_by,
                                                        master_gen=eff_gen,
                                                        clone_base_gen=clone_base_gen,
                                                    )
                                                    continue
                                                if clone_base_gen is None and eff_gen > 0:
                                                    sc_meta = (master_state.get("scopes") or {}).get(esc) or {}
                                                    last_ts = sc_meta.get("last_updated_at")
                                                    if isinstance(last_ts, (int, float)) and all(
                                                        (int(r.get("mtime_ns") or 0) / 1e9) < float(last_ts)
                                                        for r in erecs
                                                    ):
                                                        blocked_ai_scopes.add(esc)
                                                        _record_skipped_scope(
                                                            esc,
                                                            f"older than master update by {eff_by or 'earlier update'}",
                                                            winner=eff_by,
                                                            master_gen=eff_gen,
                                                        )
                                                        continue
                                            if incomplete_guard and gsc in incomplete_markers:
                                                blocked_ai_scopes.add(esc)
                                                detail = "; ".join(incomplete_markers[gsc][:3])
                                                _record_skipped_scope(
                                                    esc,
                                                    f"incomplete download detected ({detail})",
                                                    incomplete=True,
                                                )
                                                continue
                                            if binary_guard and any(_is_binary_consistency_blocker(r) for r in erecs):
                                                blocked_ai_scopes.add(esc)
                                                sample_bin = str(
                                                    next(r.get("path") for r in erecs if _is_binary_consistency_blocker(r))
                                                )
                                                _record_skipped_scope(
                                                    esc,
                                                    f"binary update detected ({sample_bin}) alongside data changes; "
                                                    "run server updater or review manually",
                                                    binary_update=True,
                                                )

                                        approved_set = set(approved_paths)
                                        for r in changed_records:
                                            rp = str(r.get("path") or "")
                                            if rp not in ai_merge_set or _is_binary_consistency_blocker(r):
                                                continue
                                            r_scope = str(r.get("scope") or resolve_game_scope(rp)[1])
                                            if r_scope in blocked_ai_scopes or r_scope in skipped_scope_keys:
                                                r["status"] = "skipped"
                                                r["reason"] = f"deferred by deterministic guard ({r_scope})"
                                                continue
                                            if client_local_compiled and _matches_compiled_whitelist(rp, client_local_compiled):
                                                r["status"] = "skipped"
                                                r["reason"] = "excluded: client-local config/shader path (client_local_paths.txt)"
                                                continue
                                            r["status"] = "eligible"
                                            r["reason"] = "approved by AI ON mode (shared resource)"
                                            if rp not in approved_set:
                                                approved_paths.append(rp)
                                                approved_set.add(rp)
                                    elif ai_redirects_added and approved_paths:
                                        client_local_compiled = _compiled_client_local_paths(cfg.state_dir_path)
                                        if client_local_compiled:
                                            filtered_after_ai = [
                                                p for p in approved_paths
                                                if not _matches_compiled_whitelist(p, client_local_compiled)
                                            ]
                                            if len(filtered_after_ai) != len(approved_paths):
                                                excl_after = set(approved_paths) - set(filtered_after_ai)
                                                for r in changed_records:
                                                    if r.get("path") in excl_after:
                                                        r["status"] = "skipped"
                                                        r["reason"] = "excluded: client-local config/shader path (client_local_paths.txt)"
                                                approved_paths = filtered_after_ai
                            if ai_mode != "advisory" and ai_awaiting_scopes:
                                aia.mark_games_first_play_reviewed(ai_awaiting_scopes, cfg.state_dir_path)
                            ai_extra_records.clear()

                        report["files"] = changed_records
                        report["skipped_scopes"] = skipped_scopes
                        report["scanned_at"] = _now()
                        after_info = nc.query_lv_info(cfg.vg, clone_lv, backend=cfg_backend)
                        report["data_percent_after"] = (
                            after_info.data_percent if after_info else None
                        )
                        eligible_count = len(approved_paths)
                        blocked_count = sum(1 for item in changed_records if item["status"] == "blocked")
                        skipped_count = sum(1 for item in changed_records if item["status"] == "skipped")
                        logger.log(
                            f"[SCAN] {clone_lv}: {len(changed_records)} changed file(s), "
                            f"{eligible_count} mergeable, {blocked_count} blocked, {skipped_count} skipped"
                            + (" (scan stopped early)." if report["cancelled"] else ".")
                        )

                        if not report.get("cancelled") and (approved_paths or ai_redirects_added):
                            did_merge = bool(approved_paths)
                            save_report(clone_lv, report, cfg.state_dir_path)
                            chosen = _expand_selection(report, approved_paths) if approved_paths else []
                            if chosen:
                                logger.log(
                                    f"[AUTO-MERGE] {clone_lv}: merging {len(chosen)} whitelisted change(s)."
                                )
                            with MountClass(merge_master_mount, logger, read_only=False) as master_rw_root:
                                if ai_redirects_added:
                                    wr.sync_master_manifest(
                                        master_rw_root,
                                        wr.get_redirects(cfg.state_dir_path)["entries"],
                                        logger=logger,
                                    )
                                if chosen:
                                    chosen_paths = {str(c.get("path") or "") for c in chosen}
                                    backup_map = {
                                        p: (
                                            master_rw_root / aia.AI_BACKUP_DIR_NAME / dec_id,
                                            f"{aia.AI_BACKUP_DIR_NAME}/{dec_id}",
                                        )
                                        for p, dec_id in ai_merge_dec_map.items()
                                        if p in chosen_paths and dec_id
                                    }
                                    merged, failed = _merge_mounted_selection(
                                        clone_root,
                                        master_rw_root,
                                        chosen,
                                        logger,
                                        compiled_whitelist=compiled_whitelist,
                                        vendor_hashes=vendor_hashes,
                                        allow_overwrite=True,
                                        backup_root_by_path=backup_map,
                                    )
                                    if merged and ai_merge_dec_map:
                                        aia.attach_merged_files_to_decisions(
                                            merged,
                                            ai_merge_dec_map,
                                            base=cfg.state_dir_path,
                                        )
                    if master_iscsi.has_detached:
                        master_iscsi.mark_lio_save_needed()
    finally:
        _cleanup_empty_mount_dirs(cleanup_dirs)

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

    if pending_advisory_eval and not defer_advisory_ai:
        aia.evaluate_clone_changes(
            pending_advisory_eval["records"],
            clone_lv=clone_lv,
            trigger=pending_advisory_eval["trigger"],
            base=cfg.state_dir_path,
            vm_name=cfg.vm_name,
            run_as_user=cfg.run_as_user,
            logger=logger,
        )
        if pending_advisory_eval["awaiting_scopes"]:
            aia.mark_games_first_play_reviewed(
                pending_advisory_eval["awaiting_scopes"], cfg.state_dir_path
            )
        pending_advisory_eval = None

    merged_scopes: list[str] = []
    master_gen_after = int(master_state["master_gen"])
    if merged:
        new_master_state = bump_master_for_paths(
            cfg.state_dir_path,
            updated_by=clone_lv,
            paths=[str(m["path"]) for m in merged],
            sizes={str(m["path"]): int(m.get("size") or 0) for m in merged},
        )
        master_gen_after = int(new_master_state["master_gen"])
        merged_scopes = sorted(
            {resolve_game_scope(str(m["path"]))[1] for m in merged}
        )
        report["merged_scopes"] = merged_scopes
        report["master_gen_after"] = master_gen_after
        logger.log(
            f"[AUTO-MERGE] {clone_lv}: advanced master generation to gen {master_gen_after} "
            f"for scope(s): {', '.join(merged_scopes)}."
        )
        if nc.is_zfs_backend(getattr(cfg, "storage_backend", None)) and not cfg.dry_run:
            try:
                import zfs_backend as zb

                zb.ensure_master_generation_snapshot(
                    zb.zvol_dataset_name(cfg.vg, cfg.master_lv),
                    generation=master_gen_after,
                    logger=logger,
                    dry_run=False,
                )
            except Exception as exc:
                logger.log(f"[ZFS][WARN] Could not snapshot master after auto-merge: {exc}")

    if not did_merge:
        reason = (
            f"skipped {len(skipped_scopes)} scope(s) ({skipped_scopes[0]['reason']})"
            if skipped_scopes
            else "no eligible whitelist changes"
        )
        report["master_gen_after"] = master_gen_after
        save_report(clone_lv, report, cfg.state_dir_path)
        save_last_auto_merge(
            clone_lv,
            {
                "clone": clone_lv,
                "merged_count": 0,
                "failed_count": 0,
                "skipped": True,
                "reason": reason,
                "merged_scopes": [],
                "skipped_scopes": skipped_scopes,
                "clone_base_gen": clone_base_gen,
                "master_gen_after": master_gen_after,
            },
            cfg.state_dir_path,
        )
        if protection_enabled(clone_lv, cfg.state_dir_path):
            extend_hold(clone_lv, cfg.hold_seconds, base=cfg.state_dir_path)
        logger.log(f"[AUTO-MERGE] {clone_lv}: {reason}.")
        skipped_out: dict[str, Any] = {
            "clone": clone_lv,
            "merged": [],
            "failed": [],
            "report": report,
            "skipped": True,
            "reason": reason,
            "merged_scopes": [],
            "skipped_scopes": skipped_scopes,
        }
        if pending_advisory_eval and defer_advisory_ai:
            skipped_out["pending_advisory_ai"] = pending_advisory_eval
        return skipped_out

    result = _finalize_merge_report(cfg, clone_lv, report, merged, failed, logger)
    save_last_auto_merge(
        clone_lv,
        {
            "clone": clone_lv,
            "merged_count": len(merged),
            "failed_count": len(failed),
            "skipped": False,
            "reason": "",
            "merged_scopes": merged_scopes,
            "skipped_scopes": skipped_scopes,
            "clone_base_gen": clone_base_gen,
            "master_gen_after": master_gen_after,
        },
        cfg.state_dir_path,
    )
    result["skipped"] = False
    result["merged_scopes"] = merged_scopes
    result["skipped_scopes"] = skipped_scopes
    if pending_advisory_eval and defer_advisory_ai:
        result["pending_advisory_ai"] = pending_advisory_eval
    return result



# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_config(args: Any) -> CloneChangeConfig:
    raw_maint_dir = getattr(args, "maintenance_state_dir", None)
    raw_backend = getattr(args, "storage_backend", None)
    storage_backend = (
        nc.normalize_storage_backend(raw_backend)
        if raw_backend
        else nc.resolve_default_storage_backend()
    )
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
        storage_backend=storage_backend,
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
            f"[INFO] Another nas-game-updater run holds {lock.active_path}. Skipping overlapping run ({action})."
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


def build_arg_parser():
    import argparse

    parser = argparse.ArgumentParser(
        description=(
            "Scan thin-clone changes, manage the review hold, and merge "
            "selected game assets back into lv_game_master safely."
        )
    )
    parser.add_argument(
        "--storage-backend",
        choices=("lvm", "zfs"),
        default=None,
        help=(
            "Storage backend: lvm or zfs "
            f"(default: NAS_STORAGE_BACKEND or {nc.DEFAULT_STORAGE_BACKEND})"
        ),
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

    p_ai = sub.add_parser(
        "ai-triage",
        help="Run targeted AI triage on new/changed game folders (ADVISORY logs; ON applies)",
    )
    p_ai.add_argument("--clone", required=True)

    p_cancel = sub.add_parser("cancel-scan", help="Ask a running scan to stop")
    p_cancel.add_argument("--clone", required=True)

    p_hold = sub.add_parser("hold", help="Create or extend the review hold")
    p_hold.add_argument("--clone", required=True)

    p_clear = sub.add_parser("clear-hold", help="Clear the review hold")
    p_clear.add_argument("--clone", required=True)

    sub.add_parser("master-state", help="Print master generation and per-scope watermarks as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    cfg = _build_config(args)

    if args.command == "master-state":
        print(
            json.dumps(
                {
                    "ok": True,
                    "master_state": get_master_state(cfg.state_dir_path),
                },
                indent=2,
            )
        )
        return 0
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
        args.command in {"scan", "merge", "auto-merge", "ai-triage"}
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

    deferred_advisory: list[dict[str, Any]] = []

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
            result = auto_merge_clone(cfg, args.clone, logger, defer_advisory_ai=not cfg.dry_run)
            if isinstance(result, Mapping) and result.get("pending_advisory_ai"):
                deferred_advisory.append(dict(result["pending_advisory_ai"]))
            if isinstance(result, Mapping) and result.get("skipped_scopes"):
                return False
            return not result.get("failed")
        if args.command == "ai-triage":
            result = ai_triage_clone(cfg, args.clone, logger, defer_advisory_ai=not cfg.dry_run)
            if isinstance(result, Mapping) and result.get("pending_advisory_ai"):
                deferred_advisory.append(dict(result["pending_advisory_ai"]))
            if isinstance(result, Mapping) and result.get("skipped_scopes"):
                return False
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
        rc = _run_with_lock(cfg, args.command, args.clone, logger, operation)
        # Lock is now released and the clone is reattached; launch detached
        # advisory AI evaluation without blocking refresh or scheduled updaters.
        for item in deferred_advisory:
            recs = item.get("records") or []
            if not recs:
                continue
            vm_sched_block = aia.check_vm_schedule_blocks_ai(base=cfg.state_dir_path)
            if vm_sched_block:
                logger.log(f"[AI:ADVISORY] {args.clone}: {vm_sched_block}")
                continue
            try:
                payload_path = aia.spawn_background_advisory_triage(
                    recs,
                    clone_lv=args.clone,
                    trigger=str(item.get("trigger") or "auto_merge"),
                    awaiting_scopes=item.get("awaiting_scopes") or (),
                    base=cfg.state_dir_path,
                    vm_name=cfg.vm_name,
                    run_as_user=cfg.run_as_user,
                    log_dir=cfg.log_dir,
                )
                if payload_path is not None:
                    logger.log(
                        f"[AI:ADVISORY] Queued detached background triage for {args.clone} "
                        f"({len(recs)} changed file(s)) after releasing lock & clone."
                    )
            except OSError as exc:
                logger.log(f"[AI][WARN] Failed to spawn background advisory triage: {exc}")
        return rc
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        if install_sighup and prev_sighup is not None:
            signal.signal(signal.SIGHUP, prev_sighup)
        logger.close()


if __name__ == "__main__":
    sys.exit(main())
