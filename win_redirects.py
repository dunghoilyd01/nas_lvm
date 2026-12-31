#!/usr/bin/env python3
r"""
Windows Junction (`mklink /J`) <-> Linux Symlink Swapper (`win_redirects.py`)
=============================================================================
Manages per-PC config and shader-cache directory redirects on `lv_game_master`
so heterogeneous gaming PCs keep hardware-specific shader caches and user game
configs on their own local SSD (`C:\GameData\...` on Windows, local SSD on
Linux clients) without polluting `lv_game_master` or triggering clone merges.

CRITICAL NTFS SAFETY DESIGN (Rename-Stash, Never Delete & Recreate):
  Linux kernel `ntfs3` cannot reliably reconstruct a Windows directory junction
  (`IO_REPARSE_TAG_MOUNT_POINT` + `FILE_ATTRIBUTE_DIRECTORY`) via `os.symlink`.
  Instead, on Linux RW mount (`update_all_games.py`, `manage_games.py`,
  `maintenance_mount.py`):
    1. Same-volume `os.rename()` moves each original Windows junction inode
       into `<mount>/.nas_winlinks/<id>`, leaving its MFT record and raw
       UTF-16LE reparse payload 100% untouched, bit-for-bit intact.
    2. A temporary Linux symlink pointing to an ext4 directory on the NAS host
       is placed at the original path so SteamCMD / HoYo updaters see a normal
       writable directory.
    3. On unmount (in `finally:`), the temporary Linux symlink is removed and
       `os.rename()` atomically restores the exact original Windows junction.
  Crash recovery:
    A host sentinel `<state_dir>/win_links_swapped.json` plus on-volume
    `<mount>/.nas_winlinks/state.json` allow automatic recovery before serving
    clones, refreshing snapshots, or booting the Windows VM if power was lost
    mid-mount.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tempfile
import time
from typing import Any

if os.geteuid() == 0:
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import nas_common as nc

DEFAULT_STATE_DIR = Path("/var/lib/nas-game-updater")
REDIRECTS_FILENAME = "win_redirects.json"
CLIENT_LOCAL_PATHS_FILENAME = "client_local_paths.txt"
HOST_SENTINEL_FILENAME = "win_links_swapped.json"
LINUX_REDIRECTS_SUBDIR = "linux_redirects"
STASH_DIR_NAME = ".nas_winlinks"
STASH_STATE_NAME = "state.json"
MASTER_MANIFEST_NAME = ".nas_redirects.json"
MASTER_CLIENT_LOCAL_FILENAME = ".nas_client_local_paths.txt"
DEFAULTS_DIR_NAME = ".nas_defaults"
AI_BACKUP_DIR_NAME = ".nas_ai_backups"

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WIN_PATH_RE = re.compile(r"^[A-Za-z]:\\[^<>\"|?*\x00-\x1f]+$")
_FORBIDDEN_REL_RE = re.compile(r"[\x00-\x1f\x7f\\:]")
_VALID_KINDS = frozenset({"config", "shader_cache", "client_only"})
_SLUG_RE = re.compile(r"[^a-z0-9]+")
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
_BLOCKED_TOP_LEVEL = frozenset(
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
        ".git",
        STASH_DIR_NAME,
        DEFAULTS_DIR_NAME,
        AI_BACKUP_DIR_NAME,
        MASTER_MANIFEST_NAME,
        MASTER_CLIENT_LOCAL_FILENAME,
    }
)
_FORBIDDEN_LINUX_TARGET_EXACT = frozenset(
    {
        "/",
        "/etc",
        "/root",
        "/usr",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/boot",
        "/proc",
        "/sys",
        "/dev",
        "/run",
        "/var",
        "/tmp",
        "/home",
        "/opt",
        "/mnt",
        "/media",
        "/srv",
    }
)
_FORBIDDEN_LINUX_TARGET_PREFIXES = (
    "/etc/",
    "/root/",
    "/usr/",
    "/bin/",
    "/sbin/",
    "/lib/",
    "/lib64/",
    "/boot/",
    "/proc/",
    "/sys/",
    "/dev/",
    "/run/",
    "/var/spool/",
)

# Seeded default redirects for common per-PC configs & shader caches on NTFS.
# Swap-in ONLY touches paths that are already Windows symlinks/junctions on
# `lv_game_master`, so having defaults registered never mutates regular dirs.
DEFAULT_WIN_REDIRECTS: tuple[dict[str, Any], ...] = (
    {
        "id": "wuwa_config",
        "kind": "config",
        "master_rel_path": "SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/Config",
        "windows_target": r"C:\GameData\WuWa\Config",
        "seed_defaults": True,
        "enabled": True,
    },
    {
        "id": "wuwa_pso",
        "kind": "shader_cache",
        "master_rel_path": "SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/PSO",
        "windows_target": r"C:\GameData\WuWa\PSO",
        "seed_defaults": False,
        "enabled": True,
    },
    {
        "id": "wuwa_localstorage",
        "kind": "config",
        "master_rel_path": "SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/LocalStorage",
        "windows_target": r"C:\GameData\WuWa\LocalStorage",
        "seed_defaults": False,
        "enabled": True,
    },
    {
        "id": "steam_shadercache",
        "kind": "shader_cache",
        "master_rel_path": "SteamLibrary/steamapps/shadercache",
        "windows_target": r"C:\GameData\Steam\shadercache",
        "seed_defaults": False,
        "enabled": True,
    },
)


class WinRedirectError(RuntimeError):
    """Raised for invalid redirect definitions or unsafe link swap states."""


def state_dir(explicit: Path | str | None = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    raw = nc.resolve_env_value("NAS_CLONE_STATE_DIR", str(DEFAULT_STATE_DIR))
    return Path(raw).expanduser()


def redirects_path(base: Path | str | None = None) -> Path:
    return state_dir(base) / REDIRECTS_FILENAME


def client_local_paths_file(base: Path | str | None = None) -> Path:
    return state_dir(base) / CLIENT_LOCAL_PATHS_FILENAME


def _atomic_write_text(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fp:
            fp.write(text)
            fp.flush()
            try:
                os.fsync(fp.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def host_sentinel_path(base: Path | str | None = None) -> Path:
    return state_dir(base) / HOST_SENTINEL_FILENAME


def default_linux_target(entry_id: str, base: Path | str | None = None) -> str:
    return str(state_dir(base) / LINUX_REDIRECTS_SUBDIR / entry_id)


def _now() -> float:
    return time.time()


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch)).astimezone().isoformat(timespec="seconds")


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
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
            try:
                os.fsync(fp.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _state_lock_fd(base: Path) -> Any | None:
    lock_path = base / ".win-redirects.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fp = lock_path.open("a+")
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        return fp
    except OSError:
        return None


def _release_lock(fp: Any | None) -> None:
    if fp is None:
        return
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
    finally:
        fp.close()


# ---------------------------------------------------------------------------
# Validation & Registry Persistence
# ---------------------------------------------------------------------------


def normalize_master_rel_path(raw: str) -> str:
    if not isinstance(raw, str):
        raise WinRedirectError("master_rel_path must be a string")
    text = raw.strip()
    if not text:
        raise WinRedirectError("master_rel_path is empty")
    if text.startswith("/") or "\\" in text or ":" in text:
        raise WinRedirectError(
            f"master_rel_path must be a relative POSIX path without backslashes/drive letters: {raw!r}"
        )
    if _FORBIDDEN_REL_RE.search(text):
        raise WinRedirectError(f"master_rel_path contains forbidden characters: {raw!r}")
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise WinRedirectError("parent-directory traversal is not allowed in master_rel_path")
        if part != part.strip() or part.endswith((".", " ")):
            raise WinRedirectError(f"invalid Windows path component {part!r}")
        if part.split(".", 1)[0].upper() in _RESERVED_WINDOWS_NAMES:
            raise WinRedirectError(f"reserved Windows device name {part!r}")
        parts.append(part)
    if not parts:
        raise WinRedirectError("master_rel_path has no components")
    if parts[0].casefold() in _BLOCKED_TOP_LEVEL:
        raise WinRedirectError(f"system/reserved path {parts[0]!r} cannot be redirected")
    folded = [p.casefold() for p in parts]
    if len(folded) == 1:
        raise WinRedirectError(
            f"cannot redirect top-level directory {parts[0]!r}; specify a subfolder or file inside a game"
        )
    if folded[0] == "steamlibrary":
        if len(folded) == 2 and folded[1] == "steamapps":
            raise WinRedirectError("cannot redirect Steam library root 'SteamLibrary/steamapps'")
        if len(folded) >= 3 and folded[1] == "steamapps" and folded[2] == "common":
            if len(folded) <= 4:
                raise WinRedirectError(
                    f"cannot redirect Steam game install root {'/'.join(parts)!r}; specify a subfolder or file inside the game"
                )
    elif folded[0] == "hoyo" and len(folded) <= 2:
        raise WinRedirectError(
            f"cannot redirect HoYo game install root {'/'.join(parts)!r}; specify a subfolder or file inside the game"
        )
    return "/".join(parts)


def normalize_windows_target(raw: str) -> str:
    if not isinstance(raw, str):
        raise WinRedirectError("windows_target must be a string")
    text = raw.strip().replace("/", "\\")
    while text.endswith("\\") and len(text) > 3:
        text = text[:-1]
    if not _WIN_PATH_RE.fullmatch(text):
        raise WinRedirectError(
            f"windows_target must be a valid Windows drive path like C:\\GameData\\...: {raw!r}"
        )
    # Disallow traversal components or shell metacharacters.
    for seg in text[3:].split("\\"):
        if not seg or seg in (".", ".."):
            raise WinRedirectError(f"invalid segment {seg!r} in windows_target {raw!r}")
        if any(ch in seg for ch in ("`", "$", ";", "&", "'", "\r", "\n")):
            raise WinRedirectError(f"forbidden character in windows_target {raw!r}")
    return text[0].upper() + text[1:]


def normalize_linux_target(raw: str | None, entry_id: str, base: Path) -> str:
    if raw is None or not str(raw).strip():
        return default_linux_target(entry_id, base)
    text = str(raw).strip()
    if any(ch in text for ch in ("\x00", "\n", "\r")):
        raise WinRedirectError(f"linux_target contains forbidden control characters: {raw!r}")
    if not text.startswith("/"):
        raise WinRedirectError(f"linux_target must be an absolute POSIX path: {raw!r}")
    p = PurePosixPath(text)
    if ".." in p.parts or len(p.parts) < 2:
        raise WinRedirectError(f"unsafe linux_target path: {raw!r}")
    norm = os.path.normpath(str(p))
    if norm in _FORBIDDEN_LINUX_TARGET_EXACT or norm.startswith(_FORBIDDEN_LINUX_TARGET_PREFIXES):
        raise WinRedirectError(f"refusing system path as linux_target: {raw!r}")
    return norm


def normalize_redirect_entry(raw: Mapping[str, Any], base: Path) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise WinRedirectError("redirect entry must be an object")
    entry_id = str(raw.get("id") or "").strip()
    if not _ID_RE.fullmatch(entry_id):
        raise WinRedirectError(
            f"invalid redirect id {entry_id!r} (use 1-64 alphanumeric/._- characters)"
        )
    kind = str(raw.get("kind") or "config").strip().lower()
    if kind not in _VALID_KINDS:
        raise WinRedirectError(
            f"invalid redirect kind {kind!r} (expected 'config', 'shader_cache', or 'client_only')"
        )
    master_rel = normalize_master_rel_path(str(raw.get("master_rel_path") or ""))
    win_target = normalize_windows_target(str(raw.get("windows_target") or ""))
    linux_target = normalize_linux_target(raw.get("linux_target"), entry_id, base)
    out = {
        "id": entry_id,
        "kind": kind,
        "master_rel_path": master_rel,
        "windows_target": win_target,
        "linux_target": linux_target,
        "seed_defaults": bool(raw.get("seed_defaults", kind == "config")),
        "enabled": bool(raw.get("enabled", True)),
    }
    raw_src = str(raw.get("source") or "").strip()
    if raw_src:
        out["source"] = raw_src[:64]
    return out


def normalize_redirects(entries: Sequence[Mapping[str, Any]], base: Path) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    seen_paths: list[str] = []
    out: list[dict[str, Any]] = []
    for raw in entries:
        entry = normalize_redirect_entry(raw, base)
        id_fold = entry["id"].casefold()
        if id_fold in seen_ids:
            raise WinRedirectError(f"duplicate redirect id {entry['id']!r}")
        seen_ids.add(id_fold)

        rel_fold = entry["master_rel_path"].casefold()
        for prev in seen_paths:
            if rel_fold == prev:
                raise WinRedirectError(
                    f"duplicate master_rel_path {entry['master_rel_path']!r}"
                )
            if rel_fold.startswith(prev + "/") or prev.startswith(rel_fold + "/"):
                raise WinRedirectError(
                    f"nested redirects are not allowed: {entry['master_rel_path']!r} conflicts with {prev!r}"
                )
        seen_paths.append(rel_fold)
        out.append(entry)
    return out


def get_redirects(base: Path | str | None = None) -> dict[str, Any]:
    root = state_dir(base)
    raw = _read_json(redirects_path(root))
    if not raw or not isinstance(raw.get("entries"), list):
        entries = normalize_redirects(DEFAULT_WIN_REDIRECTS, root)
        return {
            "entries": entries,
            "updated_at": None,
            "updated_at_iso": None,
            "source": "default",
            "swapped": get_swap_sentinel(root),
        }
    entries: list[dict[str, Any]] = []
    for item in raw["entries"]:
        try:
            entries.append(normalize_redirect_entry(item, root))
        except WinRedirectError:
            continue
    return {
        "entries": entries,
        "updated_at": raw.get("updated_at"),
        "updated_at_iso": _iso(raw.get("updated_at")),
        "source": "custom",
        "swapped": get_swap_sentinel(root),
    }


def _derive_id_and_win_target(master_rel: str, kind: str) -> tuple[str, str]:
    """Derive a deterministic safe redirect ID and C:\\GameData\\... path from `master_rel`."""
    parts = [p for p in master_rel.split("/") if p]
    folded = [p.casefold() for p in parts]
    if len(folded) >= 4 and folded[0] == "steamlibrary" and folded[1] == "steamapps" and folded[2] == "common":
        game_part = parts[3]
    elif len(folded) >= 2 and folded[0] == "hoyo":
        game_part = parts[1]
    else:
        game_part = parts[0]
    leaf_part = parts[-1]
    game_slug = _SLUG_RE.sub("-", game_part.lower()).strip("-")[:24] or "game"
    leaf_slug = _SLUG_RE.sub("-", leaf_part.lower()).strip("-")[:20] or kind
    short_hash = hashlib.sha1(master_rel.casefold().encode("utf-8")).hexdigest()[:6]
    rec_id = f"{game_slug}-{leaf_slug}-{short_hash}"[:60].strip("-")
    win_game = re.sub(r"[^A-Za-z0-9._ -]+", "_", game_part).strip(" ._") or "Game"
    win_leaf = re.sub(r"[^A-Za-z0-9._ -]+", "_", leaf_part).strip(" ._") or kind
    if win_game.casefold() == win_leaf.casefold():
        win_target = f"C:\\GameData\\{win_game}"
    else:
        win_target = f"C:\\GameData\\{win_game}\\{win_leaf}"
    return (rec_id, win_target)


def format_client_local_paths_text(entries: Sequence[Mapping[str, Any]]) -> str:
    """
    Format active client-local paths into a human-readable plain-text file.

    Clients (Windows logon task & Linux OpenRC mount) fetch this list from
    `/.nas_client_local_paths.txt` on every login/boot and redirect every path
    onto their own local SSD.
    """
    header = [
        "# NAS Game Updater — Client-Local Paths (Config, Shader Cache, Per-PC Only)",
        "# Lines starting with '#' and blank lines are ignored.",
        "# Format:",
        "#   kind | master_rel_path | windows_target | seed_defaults | id | source",
        "#",
        "# Kinds: config | shader_cache | client_only",
        "# Shorthand accepted when editing manually:",
        "#   kind | master_rel_path",
        "#",
        "# Client PCs read /.nas_client_local_paths.txt on every login/boot and",
        "# redirect listed paths onto local storage. Never merged to master.",
        "",
    ]
    rows: list[tuple[str, str, str, str, str, str]] = []
    for e in entries:
        if not e.get("enabled", True):
            continue
        rows.append(
            (
                str(e.get("kind") or "config"),
                str(e.get("master_rel_path") or ""),
                str(e.get("windows_target") or ""),
                "true" if e.get("seed_defaults") else "false",
                str(e.get("id") or ""),
                str(e.get("source") or "default"),
            )
        )
    if rows:
        w_kind = max(len(r[0]) for r in rows)
        w_rel = max(len(r[1]) for r in rows)
        w_win = max(len(r[2]) for r in rows)
        w_seed = 5
        w_id = max(len(r[4]) for r in rows)
        for kind, rel, win_t, seed, eid, src in rows:
            header.append(
                f"{kind:<{w_kind}} | {rel:<{w_rel}} | {win_t:<{w_win}} | {seed:<{w_seed}} | {eid:<{w_id}} | {src}"
            )
    return "\n".join(header) + "\n"


def parse_client_local_paths_text(raw_text: str, base: Path | str | None = None) -> list[dict[str, Any]]:
    """Parse `client_local_paths.txt` lines into validated redirect entry dicts."""
    root = state_dir(base)
    parsed: list[dict[str, Any]] = []
    for lineno, raw_line in enumerate(str(raw_text or "").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        cols = [c.strip() for c in line.split("|")]
        if len(cols) < 2:
            raise WinRedirectError(
                f"Line {lineno}: expected 'kind | master_rel_path [| windows_target | seed_defaults | id | source]'"
            )
        kind = cols[0].lower()
        if kind not in _VALID_KINDS:
            raise WinRedirectError(
                f"Line {lineno}: invalid kind {kind!r} (expected config, shader_cache, or client_only)"
            )
        rel = normalize_master_rel_path(cols[1])
        auto_id, auto_win = _derive_id_and_win_target(rel, kind)
        win_target = cols[2] if len(cols) >= 3 and cols[2] else auto_win
        if len(cols) >= 4 and cols[3]:
            seed_raw = cols[3].lower()
            if seed_raw in ("true", "1", "yes"):
                seed_defaults = True
            elif seed_raw in ("false", "0", "no"):
                seed_defaults = False
            else:
                raise WinRedirectError(
                    f"Line {lineno}: invalid seed_defaults {cols[3]!r} (expected true or false)"
                )
        else:
            seed_defaults = kind == "config"
        entry_id = cols[4] if len(cols) >= 5 and cols[4] else auto_id
        source = cols[5] if len(cols) >= 6 and cols[5] else "manual"
        parsed.append(
            {
                "id": entry_id,
                "kind": kind,
                "master_rel_path": rel,
                "windows_target": win_target,
                "seed_defaults": seed_defaults,
                "enabled": True,
                "source": source,
            }
        )
    return normalize_redirects(parsed, root)


def get_client_local_paths_text(base: Path | str | None = None) -> dict[str, Any]:
    """Return the plain-text client-local paths list plus its parsed entries."""
    root = state_dir(base)
    txt_path = client_local_paths_file(root)
    reg = get_redirects(root)
    if txt_path.is_file():
        try:
            text = txt_path.read_text(encoding="utf-8-sig")
            return {
                "path": str(txt_path),
                "master_filename": MASTER_CLIENT_LOCAL_FILENAME,
                "text": text,
                "entries": reg["entries"],
                "updated_at": reg.get("updated_at"),
                "updated_at_iso": reg.get("updated_at_iso"),
                "source": reg.get("source") or "custom",
            }
        except OSError:
            pass
    return {
        "path": str(txt_path),
        "master_filename": MASTER_CLIENT_LOCAL_FILENAME,
        "text": format_client_local_paths_text(reg["entries"]),
        "entries": reg["entries"],
        "updated_at": reg.get("updated_at"),
        "updated_at_iso": reg.get("updated_at_iso"),
        "source": reg.get("source") or "default",
    }


def set_client_local_paths_text(
    raw_text: str,
    base: Path | str | None = None,
) -> dict[str, Any]:
    """Validate and save plain-text `client_local_paths.txt` (kept in sync with `win_redirects.json`)."""
    root = state_dir(base)
    entries = parse_client_local_paths_text(raw_text, root)
    set_redirects(entries, root)
    return get_client_local_paths_text(root)


def set_redirects(
    entries: Sequence[Mapping[str, Any]],
    base: Path | str | None = None,
) -> dict[str, Any]:
    root = state_dir(base)
    normalized = normalize_redirects(entries, root)
    fp = _state_lock_fd(root)
    try:
        payload = {
            "version": 1,
            "entries": normalized,
            "updated_at": _now(),
        }
        _atomic_write_json(redirects_path(root), payload)
        _atomic_write_text(client_local_paths_file(root), format_client_local_paths_text(normalized))
    finally:
        _release_lock(fp)
    return get_redirects(root)


def reset_redirects(base: Path | str | None = None) -> dict[str, Any]:
    root = state_dir(base)
    fp = _state_lock_fd(root)
    try:
        redirects_path(root).unlink(missing_ok=True)
        client_local_paths_file(root).unlink(missing_ok=True)
    finally:
        _release_lock(fp)
    return get_redirects(root)


def get_swap_sentinel(base: Path | str | None = None) -> dict[str, Any] | None:
    return _read_json(host_sentinel_path(state_dir(base)))


def needs_recovery(base: Path | str | None = None) -> bool:
    return host_sentinel_path(state_dir(base)).is_file()


# ---------------------------------------------------------------------------
# Rename-Stash Swapper (Mount / Unmount / Crash Recovery)
# ---------------------------------------------------------------------------


def _log(logger: Any, msg: str) -> None:
    if logger is None:
        return
    fn = getattr(logger, "log", None)
    if callable(fn):
        fn(msg)


def _resolve_existing_ci(mount_root: Path, rel_path: str) -> Path:
    """Resolve `mount_root / rel_path` component-by-component without following intermediate symlinks."""
    current = mount_root
    parts = [p for p in rel_path.split("/") if p]
    for idx, part in enumerate(parts):
        if part in (".", ".."):
            raise WinRedirectError(f"unsafe relative path component {part!r} in {rel_path!r}")
        if idx > 0 and current.is_symlink():
            raise WinRedirectError(f"refusing to traverse symlinked directory {current}")
        cand = current / part
        if os.path.lexists(cand):
            if idx < len(parts) - 1 and cand.is_symlink():
                raise WinRedirectError(f"refusing to traverse symlinked directory {cand}")
            current = cand
            continue
        matched = None
        if current.is_dir() and not current.is_symlink():
            want = part.casefold()
            try:
                for entry in os.scandir(current):
                    if entry.name.casefold() == want:
                        matched = Path(entry.path)
                        break
            except OSError:
                pass
        if matched is None:
            return current.joinpath(*parts[idx:])
        if idx < len(parts) - 1 and matched.is_symlink():
            raise WinRedirectError(f"refusing to traverse symlinked directory {matched}")
        current = matched
    return current


def _verify_safe_under_mount(mount_root: Path, rel_path: str) -> Path:
    """Validate `rel_path` and verify no parent directory under `mount_root` is a symlink."""
    norm_rel = normalize_master_rel_path(rel_path)
    parts = norm_rel.split("/")
    current = mount_root
    for part in parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise WinRedirectError(f"refusing symlinked parent directory {current}")
    mount_resolved = mount_root.resolve()
    target = mount_root / norm_rel
    if target.parent.exists():
        parent_resolved = target.parent.resolve()
        if parent_resolved != mount_resolved and mount_resolved not in parent_resolved.parents:
            raise WinRedirectError(f"path {rel_path!r} escapes mount root {mount_root}")
    return target


def _is_seedable_default_file(name: str) -> bool:
    folded = name.casefold()
    if folded.endswith((".log", ".tmp", ".dmp", ".part", ".lock", ".bak", ".old")):
        return False
    return True


def _copy_defaults_best_effort(src_dir: Path, dst_dir: Path, logger: Any) -> int:
    """Copy non-ephemeral files from `src_dir` into `dst_dir` for first-boot Windows seeding."""
    if not src_dir.is_dir() or src_dir.is_symlink():
        return 0
    copied = 0
    try:
        for root_str, dirs, files in os.walk(src_dir):
            dirs[:] = [
                d
                for d in dirs
                if d.casefold() not in {"logs", "crashes", "temp", "tmp", "cache", "webcache"}
                and not (Path(root_str) / d).is_symlink()
            ]
            rel_root = Path(root_str).relative_to(src_dir)
            for fname in files:
                if not _is_seedable_default_file(fname):
                    continue
                src_file = Path(root_str) / fname
                if src_file.is_symlink():
                    continue
                try:
                    st = src_file.lstat()
                    if not stat.S_ISREG(st.st_mode) or st.st_size > 32 * 1024 * 1024:
                        continue
                except OSError:
                    continue
                target_file = dst_dir / rel_root / fname
                try:
                    if target_file.is_file():
                        dst_st = target_file.lstat()
                        if dst_st.st_size == st.st_size and dst_st.st_mtime_ns == st.st_mtime_ns:
                            continue
                    target_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_file, target_file)
                    copied += 1
                except OSError:
                    continue
    except OSError as exc:
        _log(logger, f"[WINLINK] Could not archive seed defaults from {src_dir}: {exc}")
    return copied


def sync_master_manifest(
    mount_root: Path,
    entries: Sequence[Mapping[str, Any]],
    logger: Any = None,
) -> bool:
    """
    Mirror active client-local redirects onto `lv_game_master` as BOTH:
      - `/.nas_redirects.json` (structured JSON manifest)
      - `/.nas_client_local_paths.txt` (human-readable plain-text list)

    Client PCs fetch `/.nas_client_local_paths.txt` on every Windows login and
    Linux boot to keep per-PC config/shader-cache redirects updated automatically.
    """
    enabled = [
        {
            "id": e["id"],
            "kind": e["kind"],
            "master_rel_path": e["master_rel_path"],
            "windows_target": e["windows_target"],
            "seed_defaults": bool(e.get("seed_defaults", False)),
        }
        for e in entries
        if e.get("enabled", True)
    ]
    changed = False
    manifest_path = mount_root / MASTER_MANIFEST_NAME
    existing = _read_json(manifest_path)
    if not existing or existing.get("redirects") != enabled:
        payload = {
            "version": 1,
            "redirects": enabled,
        }
        try:
            _atomic_write_json(manifest_path, payload)
            _log(logger, f"[WINLINK] Synced {manifest_path} ({len(enabled)} redirect(s)).")
            changed = True
        except OSError as exc:
            _log(logger, f"[WINLINK] Could not write {manifest_path}: {exc}")

    txt_path = mount_root / MASTER_CLIENT_LOCAL_FILENAME
    txt_content = format_client_local_paths_text(entries)
    existing_txt = ""
    if txt_path.is_file():
        try:
            existing_txt = txt_path.read_text(encoding="utf-8-sig")
        except OSError:
            existing_txt = ""
    if existing_txt != txt_content:
        try:
            _atomic_write_text(txt_path, txt_content)
            _log(logger, f"[WINLINK] Synced {txt_path} ({len(enabled)} client-local path(s)).")
            changed = True
        except OSError as exc:
            _log(logger, f"[WINLINK] Could not write {txt_path}: {exc}")

    return changed


def _ensure_linux_target_dir(target_dir: Path, run_as_user: str) -> None:
    if target_dir.is_symlink():
        raise WinRedirectError(f"refusing symlinked linux_target directory {target_dir}")
    target_dir.mkdir(parents=True, exist_ok=True)
    if target_dir.is_symlink():
        raise WinRedirectError(f"refusing symlinked linux_target directory {target_dir}")
    if os.geteuid() == 0 and run_as_user and run_as_user != "root":
        try:
            uid, gid, _home = nc.lookup_user_info(run_as_user)
            dir_flags = (
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            fd = os.open(target_dir, dir_flags)
            try:
                os.fchown(fd, uid, gid)
            finally:
                os.close(fd)
        except (KeyError, OSError):
            pass


def swap_in_mounted(
    mount_root: Path,
    *,
    base: Path | str | None = None,
    run_as_user: str = "",
    logger: Any = None,
    write_manifest: bool = True,
    track_host_sentinel: bool = True,
) -> dict[str, Any]:
    """
    Stash Windows `mklink` junctions on RW-mounted `mount_root` into
    `<mount_root>/.nas_winlinks/<id>` via same-volume `os.rename()` and place
    temporary Linux symlinks pointing to local host ext4 directories.
    """
    root = state_dir(base)
    stash_dir = mount_root / STASH_DIR_NAME
    stash_state_file = stash_dir / STASH_STATE_NAME

    # If a prior RW mount crashed before restore_out, restore cleanly first.
    if stash_state_file.is_file():
        _log(logger, f"[WINLINK] Found leftover swap state at {stash_state_file}; restoring first...")
        restore_out_mounted(mount_root, base=root, logger=logger)

    reg = get_redirects(root)
    entries = [e for e in reg["entries"] if e.get("enabled", True)]

    # Sort shallowest-first.
    ordered = sorted(entries, key=lambda e: (len(e["master_rel_path"].split("/")), e["id"]))
    swapped: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    has_game_content = any(
        _resolve_existing_ci(mount_root, top).is_dir()
        for top in ("SteamLibrary", "hoyo")
    )
    if write_manifest and entries and has_game_content:
        sync_master_manifest(mount_root, entries, logger=logger)

    stash_state: dict[str, Any] = {
        "version": 1,
        "mount_root": str(mount_root),
        "swapped_at": _now(),
        "entries": {},
    }

    try:
        for entry in ordered:
            entry_id = entry["id"]
            rel_path = entry["master_rel_path"]
            linux_target = Path(entry["linux_target"])
            link_path = _resolve_existing_ci(mount_root, rel_path)
            actual_rel = str(link_path.relative_to(mount_root).as_posix())

            if not os.path.lexists(link_path):
                skipped.append({"id": entry_id, "path": actual_rel, "reason": "missing"})
                continue
            if not os.path.islink(link_path):
                _log(
                    logger,
                    f"[WINLINK] {actual_rel} is a regular directory/file (not a Windows link yet); leaving untouched.",
                )
                skipped.append({"id": entry_id, "path": actual_rel, "reason": "not a symlink"})
                continue

            try:
                existing_target = os.readlink(link_path)
            except OSError:
                existing_target = ""
            if existing_target == str(linux_target):
                skipped.append({"id": entry_id, "path": actual_rel, "reason": "already Linux symlink"})
                continue

            _ensure_linux_target_dir(linux_target, run_as_user)
            stash_dir.mkdir(parents=True, exist_ok=True)
            stash_path = stash_dir / entry_id
            if os.path.lexists(stash_path):
                raise WinRedirectError(
                    f"Refusing to overwrite existing stashed Windows link {stash_path}"
                )

            rec = {
                "id": entry_id,
                "kind": entry["kind"],
                "master_rel_path": actual_rel,
                "windows_target": entry["windows_target"],
                "linux_target": str(linux_target),
                "seed_defaults": bool(entry.get("seed_defaults", False)),
                "original_readlink": existing_target,
                "status": "stashing",
            }
            stash_state["entries"][entry_id] = rec
            # Write-ahead journal on BOTH NTFS volume and host state dir before rename.
            _atomic_write_json(stash_state_file, stash_state)
            if track_host_sentinel:
                _atomic_write_json(host_sentinel_path(root), stash_state)

            os.rename(link_path, stash_path)
            os.symlink(str(linux_target), link_path)

            rec["status"] = "swapped"
            _atomic_write_json(stash_state_file, stash_state)
            if track_host_sentinel:
                _atomic_write_json(host_sentinel_path(root), stash_state)

            swapped.append(rec)
            _log(
                logger,
                f"[WINLINK] Swapped Windows link '{actual_rel}' -> Linux '{linux_target}' "
                f"(stashed original in {STASH_DIR_NAME}/{entry_id}).",
            )
    except BaseException:
        if stash_state["entries"]:
            try:
                restore_out_mounted(mount_root, base=root, logger=logger)
            except Exception as exc:
                _log(logger, f"[WINLINK] Rollback restore failed: {exc}")
        raise

    return {
        "swapped": swapped,
        "skipped": skipped,
    }


def restore_out_mounted(
    mount_root: Path,
    *,
    base: Path | str | None = None,
    logger: Any = None,
    track_host_sentinel: bool = True,
) -> dict[str, Any]:
    """
    Remove temporary Linux symlinks and atomically `os.rename()` the stashed
    original Windows `mklink` inodes back into place before unmount.
    """
    root = state_dir(base)
    stash_dir = mount_root / STASH_DIR_NAME
    stash_state_file = stash_dir / STASH_STATE_NAME
    if stash_dir.is_symlink() or stash_state_file.is_symlink():
        raise WinRedirectError(f"Refusing symlinked stash directory or state file under {mount_root}")
    state = _read_json(stash_state_file)
    if not state or not isinstance(state.get("entries"), Mapping):
        # Clear stale host sentinel if stash is already gone.
        if track_host_sentinel:
            sentinel = get_swap_sentinel(root)
            if sentinel and not stash_state_file.exists():
                host_sentinel_path(root).unlink(missing_ok=True)
        return {"restored": [], "cleaned": [], "errors": []}

    # Build a host-trusted lookup of allowed linux_target directories from the host registry
    # and host sentinel so tampered on-volume state.json cannot direct root to copy from
    # arbitrary host paths (e.g. /root/.ssh) or delete arbitrary host directories.
    trusted_linux_targets: dict[str, str] = {}
    trusted_seed_flags: dict[str, bool] = {}
    for reg_entry in get_redirects(root).get("entries", []):
        eid = str(reg_entry.get("id") or "")
        if _ID_RE.fullmatch(eid):
            trusted_linux_targets[eid] = str(reg_entry.get("linux_target") or "")
            trusted_seed_flags[eid] = bool(reg_entry.get("seed_defaults", False))
    host_sentinel = get_swap_sentinel(root)
    if isinstance(host_sentinel, Mapping) and isinstance(host_sentinel.get("entries"), Mapping):
        for s_id, s_rec in host_sentinel["entries"].items():
            if isinstance(s_rec, Mapping) and _ID_RE.fullmatch(str(s_id)):
                raw_lt = str(s_rec.get("linux_target") or "")
                try:
                    norm_lt = normalize_linux_target(raw_lt, str(s_id), root)
                except WinRedirectError:
                    continue
                trusted_linux_targets.setdefault(str(s_id), norm_lt)
                trusted_seed_flags.setdefault(str(s_id), bool(s_rec.get("seed_defaults", False)))

    entries = list(state["entries"].values())
    # Restore deepest-first.
    entries.sort(key=lambda e: (len(str(e.get("master_rel_path", "")).split("/")), str(e.get("id", ""))), reverse=True)

    restored: list[str] = []
    cleaned: list[str] = []
    errors: list[str] = []
    remaining: dict[str, Any] = {}

    for rec in entries:
        if not isinstance(rec, Mapping):
            continue
        entry_id = str(rec.get("id") or "").strip()
        rel_path = str(rec.get("master_rel_path") or "").strip()
        if not entry_id or not rel_path:
            continue
        if not _ID_RE.fullmatch(entry_id):
            err_msg = f"Refusing unsafe stash entry id {entry_id!r}"
            errors.append(err_msg)
            remaining[entry_id or f"invalid:{len(remaining)}"] = dict(rec)
            _log(logger, f"[WINLINK] ERROR: {err_msg}")
            continue
        try:
            link_path = _verify_safe_under_mount(mount_root, rel_path)
        except WinRedirectError as exc:
            err_msg = f"{entry_id} ({rel_path}): {exc}"
            errors.append(err_msg)
            remaining[entry_id] = dict(rec)
            _log(logger, f"[WINLINK] ERROR: {err_msg}")
            continue

        trusted_lt_str = trusted_linux_targets.get(entry_id, "")
        linux_target = Path(trusted_lt_str) if trusted_lt_str else None
        seed_defaults = bool(trusted_seed_flags.get(entry_id, False)) and bool(
            rec.get("seed_defaults", False)
        )
        stash_path = stash_dir / entry_id
        defaults_root = mount_root / DEFAULTS_DIR_NAME
        defaults_dst = defaults_root / entry_id

        try:
            # 1. Remove temporary Linux symlink or updater-recreated dir/file.
            if os.path.islink(link_path):
                link_dest = ""
                try:
                    link_dest = os.readlink(link_path)
                except OSError:
                    pass
                # Only archive defaults from a host-trusted, non-symlink linux_target.
                if (
                    seed_defaults
                    and linux_target is not None
                    and link_dest == str(linux_target)
                    and not linux_target.is_symlink()
                    and linux_target.is_dir()
                    and not defaults_root.is_symlink()
                    and not defaults_dst.is_symlink()
                ):
                    _copy_defaults_best_effort(linux_target, defaults_dst, logger)
                # Guard: if crash happened BEFORE rename (status=="stashing" and stash absent),
                # link_path IS still the original Windows link — do not unlink it!
                if os.path.lexists(stash_path):
                    os.unlink(link_path)
                elif linux_target is not None and link_dest == str(linux_target):
                    os.unlink(link_path)
            elif os.path.lexists(link_path):
                # Updater (e.g. SteamCMD validate) replaced symlink with real dir/file.
                if os.path.lexists(stash_path):
                    if (
                        seed_defaults
                        and link_path.is_dir()
                        and not link_path.is_symlink()
                        and not defaults_root.is_symlink()
                        and not defaults_dst.is_symlink()
                    ):
                        _copy_defaults_best_effort(link_path, defaults_dst, logger)
                    if link_path.is_dir() and not link_path.is_symlink():
                        shutil.rmtree(link_path)
                    else:
                        link_path.unlink()

            # 2. Restore original Windows junction inode from stash.
            if os.path.lexists(stash_path):
                if link_path.parent.is_dir() and not link_path.parent.is_symlink():
                    os.rename(stash_path, link_path)
                    restored.append(rel_path)
                    _log(logger, f"[WINLINK] Restored original Windows link '{rel_path}'.")
                else:
                    # Game folder was uninstalled while mounted; clean up orphaned stash.
                    if os.path.islink(stash_path) or stash_path.is_file():
                        stash_path.unlink(missing_ok=True)
                    else:
                        shutil.rmtree(stash_path, ignore_errors=True)
                    cleaned.append(entry_id)
                    _log(
                        logger,
                        f"[WINLINK] Parent missing for '{rel_path}' (game uninstalled); "
                        f"removed orphaned stash '{entry_id}'.",
                    )
            else:
                cleaned.append(entry_id)
        except Exception as exc:
            errors.append(f"{entry_id} ({rel_path}): {exc}")
            remaining[entry_id] = rec
            _log(logger, f"[WINLINK] ERROR restoring '{rel_path}': {exc}")

    if remaining:
        state["entries"] = remaining
        try:
            _atomic_write_json(stash_state_file, state)
            if track_host_sentinel:
                _atomic_write_json(host_sentinel_path(root), state)
        except OSError:
            pass
    else:
        stash_state_file.unlink(missing_ok=True)
        try:
            if stash_dir.is_dir() and not any(stash_dir.iterdir()):
                stash_dir.rmdir()
        except OSError:
            pass
        if track_host_sentinel:
            host_sentinel_path(root).unlink(missing_ok=True)

    return {"restored": restored, "cleaned": cleaned, "errors": errors}


def recover_swapped_links_if_needed(
    cfg: Any,
    logger: Any,
    *,
    base: Path | str | None = None,
) -> bool:
    """
    If a previous RW mount crashed while Windows links were swapped, briefly
    mount `lv_game_master` RW (with swapping disabled) and restore them before
    clones are refreshed, master is exposed, or `tiny10` boots.
    """
    root = state_dir(base)
    if not needs_recovery(root):
        return False
    if bool(getattr(cfg, "dry_run", False)):
        _log(logger, "[DRY-RUN] Would recover un-restored Windows link swap on master LV.")
        return True

    _log(
        logger,
        "[WINLINK] Un-restored Windows link swap detected (prior crash/power loss); "
        "mounting master briefly to restore original Windows junctions...",
    )
    import update_all_games as uag

    backend = getattr(cfg, "storage_backend", None) or nc.resolve_default_storage_backend()
    mount_cfg = type(
        "RecoverMountCfg",
        (),
        {
            "vg": cfg.vg,
            "master_lv": cfg.master_lv,
            "mount_dir": Path(getattr(cfg, "mount_dir", nc.DEFAULT_MOUNT_DIR)),
            "run_as_user": getattr(cfg, "run_as_user", nc.resolve_default_run_as()),
            "vm_name": getattr(cfg, "vm_name", nc.DEFAULT_VM_NAME),
            "run_fstrim": False,
            "dry_run": False,
            "swap_win_links": False,
            "storage_backend": backend,
            "master_dev_path": property(
                lambda _self: nc.volume_dev_path(cfg.vg, cfg.master_lv, backend=backend)
            ),
        },
    )()
    with uag.MasterVolumeMount(mount_cfg, logger, read_only=False) as mnt:
        result = restore_out_mounted(mnt, base=root, logger=logger)
        if result["errors"]:
            raise WinRedirectError(
                "Windows link crash recovery had error(s): " + "; ".join(result["errors"])
            )
    _log(logger, "[WINLINK] Windows link crash recovery completed cleanly.")
    return True


# ---------------------------------------------------------------------------
# Windows Helper Script Generators
# ---------------------------------------------------------------------------


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def generate_windows_master_setup_ps1(
    entries: Sequence[Mapping[str, Any]],
    *,
    drive_letter: str = "E:",
) -> str:
    """
    Generate an idempotent PowerShell script to run ONCE on `tiny10` (or an
    admin Windows PC with `lv_game_master` attached) to convert configured
    config/shader folders into Windows NTFS junctions (`mklink /J`) pointing to
    `C:\\GameData\\...`.
    """
    drv = drive_letter.strip().rstrip("\\").rstrip(":") + ":"
    enabled = [
        e for e in entries
        if e.get("enabled", True) and str(e.get("kind") or "").strip().lower() != "client_only"
    ]
    lines = [
        "#Requires -Version 5.1",
        "<#",
        "  NAS Game Master — One-Time Windows Junction Setup (mklink /J)",
        "  Run ONCE on tiny10 (or an admin Windows PC with lv_game_master mounted)",
        f"  Target game drive: {drv}",
        "#>",
        "param(",
        f"    [string]$GameDrive = {_ps_quote(drv)}",
        ")",
        "$ErrorActionPreference = 'Stop'",
        "$GameDrive = $GameDrive.TrimEnd('\\')",
        "if ($GameDrive -notmatch '^[A-Za-z]:$') {",
        "    throw \"Invalid GameDrive '$GameDrive'. Expected a drive letter like E:.\"",
        "}",
        "$GameDriveRoot = \"$GameDrive\\\"",
        "if (-not (Test-Path -LiteralPath $GameDriveRoot)) {",
        "    throw \"Game drive $GameDrive not found. Pass -GameDrive D: (or mount master first).\"",
        "}",
        "",
        "$Redirects = @(",
    ]
    for e in enabled:
        win_rel = str(e["master_rel_path"]).replace("/", "\\")
        lines.append(
            "    @{ "
            f"Id = {_ps_quote(e['id'])}; "
            f"Kind = {_ps_quote(e['kind'])}; "
            f"RelPath = {_ps_quote(win_rel)}; "
            f"Target = {_ps_quote(e['windows_target'])}; "
            f"SeedDefaults = ${'true' if e.get('seed_defaults') else 'false'} "
            "}"
        )
    lines.extend(
        [
            ")",
            "",
            "foreach ($r in $Redirects) {",
            "    $linkPath = Join-Path $GameDriveRoot $r.RelPath",
            "    $parentDir = Split-Path -Parent $linkPath",
            "    $targetDir = $r.Target",
            "    if (-not (Test-Path -LiteralPath $parentDir)) {",
            "        Write-Host \"[SKIP] Parent missing (game not installed yet): $parentDir\" -ForegroundColor Yellow",
            "        continue",
            "    }",
            "    if (Test-Path -LiteralPath $linkPath -PathType Leaf) {",
            "        Write-Warning \"[SKIP] Regular file (not a directory); client script handles single-file redirects: $linkPath\"",
            "        continue",
            "    }",
            "    New-Item -ItemType Directory -Force -Path $targetDir | Out-Null",
            "    $item = Get-Item -LiteralPath $linkPath -Force -ErrorAction SilentlyContinue",
            "    if ($null -ne $item) {",
            "        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {",
            "            Write-Host \"[OK]   Already a Windows link: $linkPath\" -ForegroundColor Green",
            "            continue",
            "        }",
            "        if ($r.SeedDefaults) {",
            f"            $defDir = Join-Path $GameDriveRoot '{DEFAULTS_DIR_NAME}'",
            "            $defDir = Join-Path $defDir $r.Id",
            "            New-Item -ItemType Directory -Force -Path $defDir | Out-Null",
            "            Get-ChildItem -LiteralPath $linkPath -Force -ErrorAction SilentlyContinue | ForEach-Object {",
            "                Copy-Item -LiteralPath $_.FullName -Destination $defDir -Recurse -Force -ErrorAction SilentlyContinue",
            "            }",
            "        }",
            "        if (-not (Get-ChildItem -LiteralPath $targetDir -Force -ErrorAction SilentlyContinue)) {",
            "            Get-ChildItem -LiteralPath $linkPath -Force -ErrorAction SilentlyContinue | ForEach-Object {",
            "                Copy-Item -LiteralPath $_.FullName -Destination $targetDir -Recurse -Force -ErrorAction SilentlyContinue",
            "            }",
            "        }",
            "        Remove-Item -LiteralPath $linkPath -Recurse -Force",
            "    }",
            "    Write-Host \"[LINK] $linkPath -> $targetDir (NTFS Junction / mklink /J)\" -ForegroundColor Cyan",
            "    New-Item -ItemType Junction -Path $linkPath -Target $targetDir | Out-Null",
            "}",
            "",
            "# Write BOM-less UTF-8 .nas_redirects.json on the master drive for Windows & Linux clients.",
            "$manifest = @{",
            "    version = 1",
            "    redirects = @($Redirects | ForEach-Object {",
            "        @{",
            "            id = $_.Id",
            "            kind = $_.Kind",
            "            master_rel_path = ($_.RelPath -replace '\\\\', '/')",
            "            windows_target = $_.Target",
            "            seed_defaults = $_.SeedDefaults",
            "        }",
            "    })",
            "}",
            f"$manifestPath = Join-Path $GameDriveRoot '{MASTER_MANIFEST_NAME}'",
            "$utf8NoBom = New-Object System.Text.UTF8Encoding($false)",
            "[System.IO.File]::WriteAllText($manifestPath, ($manifest | ConvertTo-Json -Depth 5) + \"`n\", $utf8NoBom)",
            "Write-Host \"Done. Manifest written to $manifestPath\" -ForegroundColor Green",
        ]
    )
    return "\n".join(lines) + "\n"


def generate_windows_client_bootstrap_ps1(
    entries: Sequence[Mapping[str, Any]],
    *,
    drive_letter: str = "E:",
) -> str:
    """
    Generate the one-time-installed PowerShell client script for Windows PCs
    (`pc2`, `pc3`, and `tiny10`).

    Supports both:
      - Explicit non-interactive invocation (old behavior):
          `.\\setup-windows-client.ps1 -GameDrive E: -InstallTask`
          `.\\setup-windows-client.ps1 -GameDrive D: -InstallDir D:\\GameData -InstallTask`
      - Interactive invocation when `-GameDrive` (or `-InstallDir` with `-InstallTask`)
        is omitted: auto-detects the mounted NAS game drive as a suggested default
        and opens the native Windows File Explorer folder picker (falling back to
        WinForms / `Read-Host` when headless or over SSH).

    On every Windows logon (via `NAS-GameData-Bootstrap` Scheduled Task), it:
      1. Waits briefly for the iSCSI game drive to come online.
      2. Fetches the live client-local list from `<GameDrive>\\.nas_client_local_paths.txt`
         (falling back to `<GameDrive>\\.nas_redirects.json` and embedded defaults).
      3. Creates each local GameData folder and seeds defaults if empty.
      4. Automatically creates NTFS directory junctions (`mklink /J`) on the
         client's thin clone for any newly listed folder (so AI-added shader
         caches and config folders work with zero script edits!).
    """
    drv = drive_letter.strip().rstrip("\\").rstrip(":") + ":"
    enabled = [
        e for e in entries
        if e.get("enabled", True) and str(e.get("kind") or "").strip().lower() != "client_only"
    ]
    lines = [
        "#Requires -Version 5.1",
        "<#",
        "  NAS Game Client — Dynamic Local C:\\GameData Redirect & Junction Sync (Windows)",
        "  Runs automatically on every logon once installed with -InstallTask.",
        "  Reads <GameDrive>\\.nas_client_local_paths.txt (plain-text list updated by NAS / AI Mode)",
        "  and ensures every listed config & shader-cache folder redirects to local storage",
        "  on this PC's thin clone without ever editing this script again.",
        "",
        "  Usage:",
        "    .\\setup-windows-client.ps1 -InstallTask                               # Interactive File Explorer picker",
        "    .\\setup-windows-client.ps1 -GameDrive E: -InstallTask                 # Explicit game drive",
        "    .\\setup-windows-client.ps1 -GameDrive D: -InstallDir D:\\GameData -InstallTask",
        "#>",
        "param(",
        "    [string]$GameDrive = '',",
        "    [string]$InstallDir = '',",
        "    [int]$WaitDriveSeconds = 20,",
        "    [switch]$InstallTask",
        ")",
        "$ErrorActionPreference = 'Stop'",
        f"$DefaultGameDrive = {_ps_quote(drv)}",
        "$DefaultInstallDir = 'C:\\GameData'",
        "",
        "function Test-NasVolumeMounted([string]$RootPath) {",
        "    if (-not (Test-Path -LiteralPath $RootPath -PathType Container)) { return $false }",
        f"    if ((Test-Path -LiteralPath (Join-Path $RootPath '{MASTER_CLIENT_LOCAL_FILENAME}')) -or",
        f"        (Test-Path -LiteralPath (Join-Path $RootPath '{MASTER_MANIFEST_NAME}')) -or",
        "        (Test-Path -LiteralPath (Join-Path $RootPath 'SteamLibrary')) -or",
        "        (Test-Path -LiteralPath (Join-Path $RootPath 'hoyo'))) {",
        "        return $true",
        "    }",
        "    return $false",
        "}",
        "",
        "function Find-MountedNasGameDrive {",
        "    $candidates = @()",
        "    try {",
        "        $drives = Get-PSDrive -PSProvider FileSystem | Where-Object {",
        "            $_.Name -match '^[A-Za-z]$' -and $_.Name.ToUpperInvariant() -ne 'C'",
        "        }",
        "        foreach ($d in $drives) {",
        "            $candidates += \"$($d.Name.ToUpperInvariant()):\\\"",
        "        }",
        "    } catch {}",
        "    # Also discover NTFS mounted folder volumes (e.g. C:\\NasGames) that have no drive letter.",
        "    try {",
        "        $vols = Get-CimInstance -ClassName Win32_Volume -ErrorAction SilentlyContinue | Where-Object {",
        "            (-not $_.DriveLetter) -and $_.Name -and ($_.Name -match '^[A-Za-z]:\\\\.+')",
        "        }",
        "        foreach ($v in $vols) {",
        "            $candidates += [string]$v.Name",
        "        }",
        "    } catch {}",
        "    foreach ($root in $candidates) {",
        f"        if ((Test-Path -LiteralPath (Join-Path $root '{MASTER_CLIENT_LOCAL_FILENAME}')) -or",
        f"            (Test-Path -LiteralPath (Join-Path $root '{MASTER_MANIFEST_NAME}'))) {{",
        "            $clean = $root.TrimEnd('\\')",
        "            return $(if ($clean -match '^[A-Za-z]:$') { $clean } else { $clean })",
        "        }",
        "    }",
        "    foreach ($root in $candidates) {",
        "        if ((Test-Path -LiteralPath (Join-Path $root 'SteamLibrary')) -or",
        "            (Test-Path -LiteralPath (Join-Path $root 'hoyo'))) {",
        "            return $root.TrimEnd('\\')",
        "        }",
        "    }",
        "    return $null",
        "}",
        "",
        "function Test-PathsOverlap([string]$PathA, [string]$PathB) {",
        "    $a = $PathA.TrimEnd('\\').ToLowerInvariant()",
        "    $b = $PathB.TrimEnd('\\').ToLowerInvariant()",
        "    return ($a -eq $b) -or $a.StartsWith(\"$b\\\") -or $b.StartsWith(\"$a\\\")",
        "}",
        "",
        "function Normalize-WindowsMountPath([string]$Raw, [string]$Label) {",
        "    $val = [string]$Raw",
        "    $val = $val.Trim().Replace('/', '\\')",
        "    if ($val -match '^[A-Za-z]$') { $val = \"$($val.ToUpperInvariant()):\" }",
        "    while ($val.Length -gt 2 -and $val.EndsWith('\\')) { $val = $val.Substring(0, $val.Length - 1) }",
        "    if ($val -match '^[A-Za-z]:$') {",
        "        return $val.ToUpperInvariant()",
        "    }",
        "    if ($val -notmatch '^[A-Za-z]:\\\\[^<>:\"/|?*]+$') {",
        "        throw \"Invalid ${Label} '$Raw'. Expected a drive letter (e.g. E:) or absolute path (e.g. C:\\GameData).\"",
        "    }",
        "    if ($val -match '[`$;\\&''\"\\r\\n]') {",
        "        throw \"Invalid ${Label} '$Raw': contains forbidden characters.\"",
        "    }",
        "    foreach ($seg in $val.Substring(3).Split('\\')) {",
        "        if (-not $seg -or $seg -eq '.' -or $seg -eq '..') {",
        "            throw \"Invalid ${Label} '$Raw': path traversal is not allowed.\"",
        "        }",
        "    }",
        "    return $val.Substring(0, 1).ToUpperInvariant() + $val.Substring(1)",
        "}",
        "",
        "function Show-ExplorerFolderPicker([string]$Title, [string]$InitialPath) {",
        "    if (-not [Environment]::UserInteractive) { return @{ Supported = $false; Cancelled = $false; Path = $null } }",
        "    if ($env:SSH_CONNECTION -or $env:SSH_TTY) { return @{ Supported = $false; Cancelled = $false; Path = $null } }",
        "",
        "    # Primary: native Windows File Explorer folder picker (IFileOpenDialog + FOS_PICKFOLDERS).",
        "    try {",
        "        if (-not ('NasClientUi.ExplorerFolderPicker' -as [type])) {",
        "            $pickerCs = @'",
        r"using System;",
        r"using System.IO;",
        r"using System.Runtime.InteropServices;",
        r"using System.Threading;",
        r"",
        r"namespace NasClientUi",
        r"{",
        r"    [ComImport]",
        r'    [Guid("DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7")]',
        r"    internal class FileOpenDialogRCW { }",
        r"",
        r"    [ComImport]",
        r'    [Guid("42f85136-db7e-439c-85f1-e4075d135fc8")]',
        r"    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]",
        r"    internal interface IFileDialog",
        r"    {",
        r"        [PreserveSig] int Show([In] IntPtr hwndOwner);",
        r"        void SetFileTypes([In] uint cFileTypes, [In] IntPtr rgFilterSpec);",
        r"        void SetFileTypeIndex([In] uint iFileType);",
        r"        void GetFileTypeIndex(out uint piFileType);",
        r"        void Advise([In] IntPtr pfde, out uint pdwCookie);",
        r"        void Unadvise([In] uint dwCookie);",
        r"        void SetOptions([In] uint fos);",
        r"        void GetOptions(out uint pfos);",
        r"        void SetDefaultFolder([In, MarshalAs(UnmanagedType.Interface)] IShellItem psi);",
        r"        void SetFolder([In, MarshalAs(UnmanagedType.Interface)] IShellItem psi);",
        r"        void GetFolder([MarshalAs(UnmanagedType.Interface)] out IShellItem ppsi);",
        r"        void GetCurrentSelection([MarshalAs(UnmanagedType.Interface)] out IShellItem ppsi);",
        r"        void SetFileName([In, MarshalAs(UnmanagedType.LPWStr)] string pszName);",
        r"        void GetFileName([MarshalAs(UnmanagedType.LPWStr)] out string pszName);",
        r"        void SetTitle([In, MarshalAs(UnmanagedType.LPWStr)] string pszTitle);",
        r"        void SetOkButtonLabel([In, MarshalAs(UnmanagedType.LPWStr)] string pszText);",
        r"        void SetFileNameLabel([In, MarshalAs(UnmanagedType.LPWStr)] string pszLabel);",
        r"        void GetResult([MarshalAs(UnmanagedType.Interface)] out IShellItem ppsi);",
        r"        void AddPlace([In, MarshalAs(UnmanagedType.Interface)] IShellItem psi, [In] int fdap);",
        r"        void SetDefaultExtension([In, MarshalAs(UnmanagedType.LPWStr)] string pszDefaultExtension);",
        r"        void Close([In] int hr);",
        r"        void SetClientGuid([In] ref Guid guid);",
        r"        void ClearClientData();",
        r"        void SetFilter([In] IntPtr pFilter);",
        r"    }",
        r"",
        r"    [ComImport]",
        r'    [Guid("43826d1e-e718-42ee-bc55-a1e261c37bfe")]',
        r"    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]",
        r"    internal interface IShellItem",
        r"    {",
        r"        void BindToHandler([In] IntPtr pbc, [In] ref Guid bhid, [In] ref Guid riid, out IntPtr ppv);",
        r"        void GetParent([MarshalAs(UnmanagedType.Interface)] out IShellItem ppsi);",
        r"        void GetDisplayName([In] uint sigdnName, out IntPtr ppszName);",
        r"        void GetAttributes([In] uint sfgaoMask, out uint psfgaoAttribs);",
        r"        void Compare([In, MarshalAs(UnmanagedType.Interface)] IShellItem psi, [In] uint hint, out int piOrder);",
        r"    }",
        r"",
        r"    public static class ExplorerFolderPicker",
        r"    {",
        r'        [DllImport("user32.dll")]',
        r"        private static extern IntPtr GetForegroundWindow();",
        r"",
        r'        [DllImport("kernel32.dll")]',
        r"        private static extern IntPtr GetConsoleWindow();",
        r"",
        r'        [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = true)]',
        r"        private static extern int SHCreateItemFromParsingName(",
        r"            [MarshalAs(UnmanagedType.LPWStr)] string pszPath,",
        r"            IntPtr pbc,",
        r"            [In] ref Guid riid,",
        r"            [MarshalAs(UnmanagedType.Interface)] out IShellItem ppv);",
        r"",
        r"        private const uint FOS_NOCHANGEDIR = 0x00000008;",
        r"        private const uint FOS_PICKFOLDERS = 0x00000020;",
        r"        private const uint FOS_FORCEFILESYSTEM = 0x00000040;",
        r"        private const uint FOS_PATHMUSTEXIST = 0x00000800;",
        r"        private const uint SIGDN_FILESYSPATH = 0x80058000;",
        r"        private const int ERROR_CANCELLED = unchecked((int)0x800704C7);",
        r"",
        r"        private static string ResolveExistingFolder(string initialPath)",
        r"        {",
        r"            if (string.IsNullOrWhiteSpace(initialPath)) return null;",
        r"            string p = initialPath.Trim();",
        r'            if (p.Length == 2 && p[1] == ' + "':') p = p + \"\\\\\";",
        r"            try",
        r"            {",
        r"                while (!string.IsNullOrEmpty(p))",
        r"                {",
        r"                    if (Directory.Exists(p)) return p;",
        r"                    string parent = Path.GetDirectoryName(p);",
        r"                    if (string.IsNullOrEmpty(parent) || string.Equals(parent, p, StringComparison.OrdinalIgnoreCase)) break;",
        r"                    p = parent;",
        r"                }",
        r"            }",
        r"            catch { }",
        r"            return null;",
        r"        }",
        r"",
        r"        private static string ShowOnCurrentThread(string title, string initialPath)",
        r"        {",
        r"            IFileDialog dialog = (IFileDialog)new FileOpenDialogRCW();",
        r"            IShellItem initItem = null;",
        r"            IShellItem resultItem = null;",
        r"            try",
        r"            {",
        r"                uint options;",
        r"                dialog.GetOptions(out options);",
        r"                dialog.SetOptions(options | FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST | FOS_NOCHANGEDIR);",
        r"                if (!string.IsNullOrEmpty(title)) dialog.SetTitle(title);",
        r'                dialog.SetOkButtonLabel("Select Folder");',
        r"",
        r"                string startDir = ResolveExistingFolder(initialPath);",
        r"                if (!string.IsNullOrEmpty(startDir))",
        r"                {",
        r'                    Guid shellItemIid = new Guid("43826d1e-e718-42ee-bc55-a1e261c37bfe");',
        r"                    if (SHCreateItemFromParsingName(startDir, IntPtr.Zero, ref shellItemIid, out initItem) == 0 && initItem != null)",
        r"                    {",
        r"                        dialog.SetFolder(initItem);",
        r"                    }",
        r"                }",
        r"",
        r"                IntPtr owner = GetForegroundWindow();",
        r"                if (owner == IntPtr.Zero) owner = GetConsoleWindow();",
        r"                int hr = dialog.Show(owner);",
        r"                if (hr == ERROR_CANCELLED) return null;",
        r"                if (hr != 0) Marshal.ThrowExceptionForHR(hr);",
        r"",
        r"                dialog.GetResult(out resultItem);",
        r"                if (resultItem == null) return null;",
        r"                IntPtr pszPath;",
        r"                resultItem.GetDisplayName(SIGDN_FILESYSPATH, out pszPath);",
        r"                try",
        r"                {",
        r"                    return Marshal.PtrToStringUni(pszPath);",
        r"                }",
        r"                finally",
        r"                {",
        r"                    if (pszPath != IntPtr.Zero) Marshal.FreeCoTaskMem(pszPath);",
        r"                }",
        r"            }",
        r"            finally",
        r"            {",
        r"                if (resultItem != null) Marshal.ReleaseComObject(resultItem);",
        r"                if (initItem != null) Marshal.ReleaseComObject(initItem);",
        r"                if (dialog != null) Marshal.ReleaseComObject(dialog);",
        r"            }",
        r"        }",
        r"",
        r"        public static string PickFolder(string title, string initialPath)",
        r"        {",
        r"            if (Thread.CurrentThread.GetApartmentState() == ApartmentState.STA)",
        r"            {",
        r"                return ShowOnCurrentThread(title, initialPath);",
        r"            }",
        r"            string picked = null;",
        r"            Exception err = null;",
        r"            Thread t = new Thread(delegate()",
        r"            {",
        r"                try { picked = ShowOnCurrentThread(title, initialPath); }",
        r"                catch (Exception ex) { err = ex; }",
        r"            });",
        r"            t.SetApartmentState(ApartmentState.STA);",
        r"            t.Start();",
        r"            t.Join();",
        r"            if (err != null) throw err;",
        r"            return picked;",
        r"        }",
        r"    }",
        r"}",
        "'@",
        "            Add-Type -TypeDefinition $pickerCs -Language CSharp -ErrorAction Stop",
        "        }",
        "        $picked = [NasClientUi.ExplorerFolderPicker]::PickFolder($Title, $InitialPath)",
        "        return @{ Supported = $true; Cancelled = ([string]::IsNullOrWhiteSpace($picked)); Path = $picked }",
        "    } catch {",
        "        # Fall back to WinForms FolderBrowserDialog if C# Add-Type or COM dialog is unavailable.",
        "    }",
        "",
        "    if ([Threading.Thread]::CurrentThread.ApartmentState -ne 'STA') {",
        "        return @{ Supported = $false; Cancelled = $false; Path = $null }",
        "    }",
        "    try {",
        "        Add-Type -AssemblyName System.Windows.Forms -ErrorAction Stop",
        "        $dlg = New-Object System.Windows.Forms.FolderBrowserDialog",
        "        $dlg.Description = $Title",
        "        $dlg.ShowNewFolderButton = $true",
        "        $seed = $InitialPath",
        "        if ($seed -match '^[A-Za-z]:$') { $seed = \"$seed\\\" }",
        "        while ($seed -and -not (Test-Path -LiteralPath $seed -PathType Container)) {",
        "            $parent = Split-Path -Parent $seed",
        "            if (-not $parent -or $parent -eq $seed) { $seed = ''; break }",
        "            $seed = $parent",
        "        }",
        "        if ($seed) { $dlg.SelectedPath = $seed }",
        "        $owner = New-Object System.Windows.Forms.Form",
        "        $owner.TopMost = $true",
        "        try {",
        "            $res = $dlg.ShowDialog($owner)",
        "            if ($res -eq [System.Windows.Forms.DialogResult]::OK -and -not [string]::IsNullOrWhiteSpace($dlg.SelectedPath)) {",
        "                return @{ Supported = $true; Cancelled = $false; Path = $dlg.SelectedPath }",
        "            }",
        "            return @{ Supported = $true; Cancelled = $true; Path = $null }",
        "        } finally {",
        "            $owner.Dispose()",
        "            $dlg.Dispose()",
        "        }",
        "    } catch {",
        "        return @{ Supported = $false; Cancelled = $false; Path = $null }",
        "    }",
        "}",
        "",
        "function Request-InteractiveFolderPath(",
        "    [string]$Label,",
        "    [string]$DialogTitle,",
        "    [string]$SuggestedPath,",
        "    [string]$HintText,",
        "    [switch]$DisallowDriveRoot,",
        "    [string]$NoOverlapWith = ''",
        ") {",
        "    $canUseGui = [Environment]::UserInteractive -and (-not $env:SSH_CONNECTION) -and (-not $env:SSH_TTY)",
        "    while ($true) {",
        "        if ($canUseGui) {",
        "            Write-Host \"Opening Windows File Explorer: $DialogTitle [$HintText]\" -ForegroundColor Cyan",
        "        }",
        "        $pick = Show-ExplorerFolderPicker $DialogTitle $SuggestedPath",
        "        $candidate = $null",
        "        if ($pick -and $pick.Supported) {",
        "            if (-not $pick.Cancelled -and $pick.Path) {",
        "                $candidate = $pick.Path",
        "            } else {",
        "                $entered = Read-Host \"File Explorer cancelled. Enter $Label [$HintText] (press Enter to accept, or Ctrl+C to abort)\"",
        "                $candidate = if ([string]::IsNullOrWhiteSpace($entered)) { $SuggestedPath } else { $entered }",
        "            }",
        "        } else {",
        "            $entered = Read-Host \"Enter $Label [$HintText] (press Enter to accept)\"",
        "            $candidate = if ([string]::IsNullOrWhiteSpace($entered)) { $SuggestedPath } else { $entered }",
        "        }",
        "        try {",
        "            $norm = Normalize-WindowsMountPath $candidate $Label",
        "            if ($DisallowDriveRoot -and ($norm -match '^[A-Za-z]:$')) {",
        "                throw \"Invalid $Label '$norm'. Please choose a subfolder (e.g. C:\\GameData), not a drive root.\"",
        "            }",
        "            if ($NoOverlapWith -and (Test-PathsOverlap $NoOverlapWith $norm)) {",
        "                throw \"$Label ('$norm') cannot be the same as or inside the mounted NAS game path ('$NoOverlapWith'). Pick a separate local SSD folder (e.g. C:\\LocalGameData).\"",
        "            }",
        "            Write-Host \"Selected ${Label}: $norm\" -ForegroundColor Green",
        "            return $norm",
        "        } catch {",
        "            Write-Warning \"$_\"",
        "            Write-Host \"Please choose a valid folder (or press Ctrl+C to abort).\" -ForegroundColor Yellow",
        "        }",
        "    }",
        "}",
        "",
        "# Prompt for mounted NAS game drive/path if caller did not pass -GameDrive.",
        "$driveWasPassed = $PSBoundParameters.ContainsKey('GameDrive') -and (-not [string]::IsNullOrWhiteSpace($GameDrive))",
        "if (-not $driveWasPassed) {",
        "    $detectedDrive = Find-MountedNasGameDrive",
        "    $suggestedDrive = if ($detectedDrive) { $detectedDrive } else { $DefaultGameDrive }",
        "    if ([Environment]::UserInteractive) {",
        "        $hint = if ($detectedDrive) { \"auto-detected: $detectedDrive\" } else { \"default: $suggestedDrive\" }",
        "        $GameDrive = Request-InteractiveFolderPath -Label 'GameDrive' -DialogTitle \"Select mounted NAS game drive or folder ($hint)\" -SuggestedPath $suggestedDrive -HintText $hint",
        "    } else {",
        "        $GameDrive = $suggestedDrive",
        "    }",
        "}",
        "$GameDrive = Normalize-WindowsMountPath $GameDrive 'GameDrive'",
        "$GameDriveRoot = if ($GameDrive -match '^[A-Za-z]:$') { \"$GameDrive\\\" } else { $GameDrive }",
        "",
        "# Prompt for local install / GameData folder during -InstallTask if -InstallDir was not passed.",
        "$installDirWasPassed = $PSBoundParameters.ContainsKey('InstallDir') -and (-not [string]::IsNullOrWhiteSpace($InstallDir))",
        "if (-not $installDirWasPassed) {",
        "    if ($InstallTask -and [Environment]::UserInteractive) {",
        "        $InstallDir = Request-InteractiveFolderPath -Label 'InstallDir' -DialogTitle \"Select local SSD folder for script & GameData (default: $DefaultInstallDir)\" -SuggestedPath $DefaultInstallDir -HintText \"default: $DefaultInstallDir\" -DisallowDriveRoot -NoOverlapWith $GameDriveRoot",
        "    } else {",
        "        $InstallDir = $DefaultInstallDir",
        "    }",
        "}",
        "$InstallDir = Normalize-WindowsMountPath $InstallDir 'InstallDir'",
        "if ($InstallDir -match '^[A-Za-z]:$') {",
        "    throw \"Invalid InstallDir '$InstallDir'. Expected a folder path like C:\\GameData.\"",
        "}",
        "if (Test-PathsOverlap $GameDriveRoot $InstallDir) {",
        "    throw \"InstallDir ('$InstallDir') cannot be the same as or inside the mounted NAS game path ('$GameDrive'). Pick a separate local SSD folder (e.g. C:\\LocalGameData) so local configs and the logon script are not wiped when the NAS thin clone refreshes.\"",
        "}",
        "",
        "if ($InstallTask) {",
        "    $scriptPath = Join-Path $InstallDir 'sync-nas-gamedata.ps1'",
        "    $vbsPath = Join-Path $InstallDir 'sync-nas-gamedata.vbs'",
        "    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null",
        "    if ($PSCommandPath -and ([IO.Path]::GetFullPath($PSCommandPath) -ne [IO.Path]::GetFullPath($scriptPath))) {",
        "        Copy-Item -LiteralPath $PSCommandPath -Destination $scriptPath -Force",
        "    }",
        "    $vbsContent = 'CreateObject(\"WScript.Shell\").Run \"powershell.exe -NoProfile -ExecutionPolicy Bypass -File \"\"' + $scriptPath + '\"\" -GameDrive \"\"' + $GameDrive + '\"\" -InstallDir \"\"' + $InstallDir + '\"\"\", 0, False'",
        "    Set-Content -LiteralPath $vbsPath -Value $vbsContent -Encoding Unicode",
        "    $action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument \"//B //Nologo `\"$vbsPath`\"\"",
        "    $trigger = New-ScheduledTaskTrigger -AtLogOn",
        "    Register-ScheduledTask -TaskName 'NAS-GameData-Bootstrap' -Action $action -Trigger $trigger -Force | Out-Null",
        "    Write-Host \"Installed silent logon Scheduled Task: NAS-GameData-Bootstrap (GameDrive=$GameDrive, InstallDir=$InstallDir)\" -ForegroundColor Green",
        "}",
        "",
        "# Wait briefly for iSCSI volume to finish mounting after Windows logon.",
        "# For NTFS folder mounts (e.g. C:\\NasGames), the empty mountpoint folder already exists",
        "# before iSCSI connects, so wait until NAS markers (SteamLibrary / hoyo / manifest) appear.",
        "for ($w = 0; $w -lt $WaitDriveSeconds -and -not (Test-NasVolumeMounted $GameDriveRoot); $w++) {",
        "    Start-Sleep -Seconds 1",
        "}",
        "",
        "$Fallback = @(",
    ]
    for e in enabled:
        lines.append(
            "    @{ "
            f"id = {_ps_quote(e['id'])}; "
            f"kind = {_ps_quote(e['kind'])}; "
            f"master_rel_path = {_ps_quote(e['master_rel_path'])}; "
            f"windows_target = {_ps_quote(e['windows_target'])}; "
            f"seed_defaults = ${'true' if e.get('seed_defaults') else 'false'} "
            "}"
        )
    lines.extend(
        [
            ")",
            "",
            "function Parse-ClientLocalPathsFile([string]$Path, [string]$BaseLocalDir) {",
            "    $out = @()",
            "    if (-not (Test-Path -LiteralPath $Path)) { return $out }",
            "    foreach ($rawLine in (Get-Content -LiteralPath $Path -Encoding UTF8)) {",
            "        $line = [string]$rawLine",
            "        if (-not $line) { continue }",
            "        $trimmed = $line.Trim()",
            "        if (-not $trimmed -or $trimmed.StartsWith('#')) { continue }",
            "        $cols = @($trimmed.Split('|') | ForEach-Object { $_.Trim() })",
            "        if ($cols.Count -lt 2) { continue }",
            "        $kind = $cols[0].ToLowerInvariant()",
            "        if ($kind -notin @('config', 'shader_cache', 'client_only')) { continue }",
            "        $rel = ($cols[1] -replace '\\\\', '/').Trim('/')",
            "        if (-not $rel) { continue }",
            "        $winTarget = if ($cols.Count -ge 3 -and $cols[2]) { $cols[2] } else { '' }",
            "        $seedDef = if ($cols.Count -ge 4 -and $cols[3]) { $cols[3].ToLowerInvariant() -in @('true', '1', 'yes') } else { $kind -eq 'config' }",
            "        $eid = if ($cols.Count -ge 5 -and $cols[4]) { $cols[4] } else { '' }",
            "        if (-not $eid) {",
            "            $slug = (($rel.ToLowerInvariant()) -replace '[^a-z0-9]+', '-').Trim('-')",
            "            if ($slug.Length -gt 48) {",
            "                $sha1 = [System.Security.Cryptography.SHA1]::Create()",
            "                try {",
            "                    $hashBytes = $sha1.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($rel))",
            "                    $h6 = ([System.BitConverter]::ToString($hashBytes) -replace '-', '').ToLowerInvariant().Substring(0, 6)",
            "                } finally {",
            "                    $sha1.Dispose()",
            "                }",
            "                $tail = $slug.Substring($slug.Length - 41).Trim('-')",
            "                $slug = if ($tail) { \"$tail-$h6\" } else { \"item-$h6\" }",
            "            }",
            "            $eid = if ($slug) { $slug } else { 'client-item' }",
            "        }",
            "        if (-not $winTarget) { $winTarget = Join-Path $BaseLocalDir $eid }",
            "        $out += @{",
            "            id = $eid",
            "            kind = $kind",
            "            master_rel_path = $rel",
            "            windows_target = $winTarget",
            "            seed_defaults = $seedDef",
            "        }",
            "    }",
            "    return $out",
            "}",
            "",
            "$Items = @()",
            f"$txtListPath = Join-Path $GameDriveRoot '{MASTER_CLIENT_LOCAL_FILENAME}'",
            "if (Test-Path -LiteralPath $txtListPath) {",
            "    try {",
            "        $Items = @(Parse-ClientLocalPathsFile $txtListPath $InstallDir)",
            "    } catch {",
            "        Write-Warning \"Could not parse ${txtListPath}: $_\"",
            "    }",
            "}",
            "",
            f"$manifestPath = Join-Path $GameDriveRoot '{MASTER_MANIFEST_NAME}'",
            "if ($Items.Count -eq 0 -and (Test-Path -LiteralPath $manifestPath)) {",
            "    try {",
            "        $parsed = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json",
            "        if ($parsed.redirects) { $Items = @($parsed.redirects) }",
            "    } catch {",
            "        Write-Warning \"Could not parse $manifestPath; using embedded redirect list.\"",
            "    }",
            "}",
            "if ($Items.Count -eq 0) { $Items = $Fallback }",
            "",
            "$BlockedTop = @('windows', 'program files', 'program files (x86)', 'programdata', '$recycle.bin', 'system volume information', 'boot', 'efi', 'recovery', '.git', '.nas_winlinks', '.nas_winlinks_client', '.nas_defaults', '.nas_ai_backups')",
            "$AllowedTargets = @{}",
            "foreach ($fb in $Fallback) { $AllowedTargets[$fb.windows_target.ToLowerInvariant()] = $true }",
            "$InstallDirPrefix = ($InstallDir.TrimEnd('\\') + '\\').ToLowerInvariant()",
            "$DriveReady = Test-NasVolumeMounted $GameDriveRoot",
            "$ConfigFileExtensions = @(",
            "    '.ini', '.cfg', '.conf', '.json', '.xml', '.yaml', '.yml',",
            "    '.toml', '.properties', '.sav', '.save', '.dat', '.db',",
            "    '.sqlite', '.sqlite3', '.vdf', '.prefs', '.plist', '.bin',",
            "    '.reg', '.inf', '.txt', '.config', '.settings', '.options',",
            "    '.profile', '.lua', '.sol'",
            ")",
            "function Normalize-JunctionComparePath([string]$Path) {",
            "    $p = ([string]$Path).Trim().Replace('/', '\\')",
            "    if ($p.StartsWith('\\??\\') -or $p.StartsWith('\\\\?\\')) { $p = $p.Substring(4) }",
            "    while ($p.Length -gt 3 -and $p.EndsWith('\\')) { $p = $p.Substring(0, $p.Length - 1) }",
            "    return $p.ToLowerInvariant()",
            "}",
            "",
            "foreach ($r in $Items) {",
            "    $entryId = [string]$r.id",
            "    if ($entryId -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$') {",
            "        Write-Warning \"Skipping invalid redirect id '$entryId'.\"",
            "        continue",
            "    }",
            "    $target = ([string]$r.windows_target).Trim().Replace('/', '\\')",
            "    if (-not $target) { continue }",
            "    if ($InstallDir.ToLowerInvariant() -ne $DefaultInstallDir.ToLowerInvariant() -and $target.ToLowerInvariant().StartsWith('c:\\gamedata\\')) {",
            "        $target = Join-Path $InstallDir $target.Substring(12)",
            "    }",
            "    $segments = $target.Substring([Math]::Min(3, $target.Length)).Split('\\')",
            "    $hasBadSeg = $false",
            "    foreach ($seg in $segments) { if ($seg -eq '..' -or $seg -eq '.') { $hasBadSeg = $true; break } }",
            "    $isAllowed = $AllowedTargets.ContainsKey($target.ToLowerInvariant()) -or ($target -match '^[A-Za-z]:\\\\GameData\\\\[^<>:\"/|?*]+$') -or $target.ToLowerInvariant().StartsWith($InstallDirPrefix)",
            "    if ($hasBadSeg -or -not $isAllowed -or (Test-PathsOverlap $GameDriveRoot $target)) {",
            "        Write-Warning \"Skipping untrusted or overlapping redirect target '$target' (must be on local SSD under $InstallDir, outside $GameDrive).\"",
            "        continue",
            "    }",
            "",
            "    $relPath = ([string]$r.master_rel_path).Trim().Replace('\\', '/').Trim('/')",
            "    $relOk = $false",
            "    if ($relPath -and ($relPath -notmatch '[:<>\"|?*]') -and ($relPath -notmatch '^/')) {",
            "        $relParts = @($relPath.Split('/') | Where-Object { $_ -and $_ -ne '.' })",
            "        if ($relParts.Count -gt 0 -and -not ($relParts -contains '..') -and ($BlockedTop -notcontains $relParts[0].ToLowerInvariant())) {",
            "            $relOk = $true",
            "            $relWin = ($relParts -join '\\')",
            "        }",
            "    }",
            "",
            "    if (-not $DriveReady) {",
            "        continue",
            "    }",
            "    if (-not $relOk) {",
            "        continue",
            "    }",
            "",
            "    $linkPath = Join-Path $GameDriveRoot $relWin",
            "    $parentDir = Split-Path -Parent $linkPath",
            "    $linkItem = Get-Item -LiteralPath $linkPath -Force -ErrorAction SilentlyContinue",
            "    $linkExists = ($null -ne $linkItem) -or (Test-Path -LiteralPath $linkPath)",
            "    $linkIsLeaf = Test-Path -LiteralPath $linkPath -PathType Leaf",
            "    $linkIsContainer = Test-Path -LiteralPath $linkPath -PathType Container",
            "    $targetExists = Test-Path -LiteralPath $target",
            "    $targetIsLeaf = Test-Path -LiteralPath $target -PathType Leaf",
            "    $targetIsContainer = Test-Path -LiteralPath $target -PathType Container",
            "    $relExt = [System.IO.Path]::GetExtension($relWin)",
            "    $relExtLower = if ($relExt) { $relExt.ToLowerInvariant() } else { '' }",
            "    $targetExt = [System.IO.Path]::GetExtension($target)",
            "    $targetExtLower = if ($targetExt) { $targetExt.ToLowerInvariant() } else { '' }",
            "    $looksLikeSingleFile = ($ConfigFileExtensions -contains $relExtLower) -or ($ConfigFileExtensions -contains $targetExtLower)",
            "",
            "    if ($linkIsLeaf -or $targetIsLeaf -or ((-not $linkExists) -and (-not $targetExists) -and $looksLikeSingleFile)) {",
            "        # Single-file client-local config: keep local copy under $InstallDir (avoid brittle file symlinks).",
            "        if ($targetIsContainer) {",
            "            Write-Warning \"Skipping single-file redirect '$relPath': local target '$target' is an existing directory.\"",
            "            continue",
            "        }",
            "        if ($linkIsContainer -and (-not $linkIsLeaf)) {",
            "            Write-Warning \"Skipping single-file redirect '$relPath': volume path '$linkPath' is an existing directory.\"",
            "            continue",
            "        }",
            "        if ($linkIsLeaf) {",
            "            $targetParent = Split-Path -Parent $target",
            "            if ($targetParent -and -not (Test-Path -LiteralPath $targetParent)) {",
            "                New-Item -ItemType Directory -Force -Path $targetParent | Out-Null",
            "            }",
            "            if ($targetIsLeaf) {",
            "                Copy-Item -LiteralPath $target -Destination $linkPath -Force -ErrorAction SilentlyContinue",
            "                Write-Host \"[FILE]  $target -> $linkPath\" -ForegroundColor Cyan",
            "            } else {",
            "                Copy-Item -LiteralPath $linkPath -Destination $target -Force -ErrorAction SilentlyContinue",
            "                Write-Host \"[SEED]  $linkPath -> $target\" -ForegroundColor Green",
            "            }",
            "        } elseif ($targetIsLeaf) {",
            "            if ($parentDir -and (Test-Path -LiteralPath $parentDir -PathType Container)) {",
            "                Copy-Item -LiteralPath $target -Destination $linkPath -Force -ErrorAction SilentlyContinue",
            "                Write-Host \"[FILE]  $target -> $linkPath\" -ForegroundColor Cyan",
            "            }",
            "        }",
            "        continue",
            "    }",
            "",
            "    if (-not (Test-Path -LiteralPath $target)) {",
            "        New-Item -ItemType Directory -Force -Path $target | Out-Null",
            "        Write-Host \"[MKDIR] $target\" -ForegroundColor Cyan",
            "    }",
            "    if ($r.seed_defaults -and $DriveReady) {",
            f"        $defDir = Join-Path (Join-Path $GameDriveRoot '{DEFAULTS_DIR_NAME}') $entryId",
            "        $hasFiles = Get-ChildItem -LiteralPath $target -Force -ErrorAction SilentlyContinue",
            "        if ((-not $hasFiles) -and (Test-Path -LiteralPath $defDir)) {",
            "            Get-ChildItem -LiteralPath $defDir -Force -ErrorAction SilentlyContinue | ForEach-Object {",
            "                Copy-Item -LiteralPath $_.FullName -Destination $target -Recurse -Force -ErrorAction SilentlyContinue",
            "            }",
            "            Write-Host \"[SEED]  $defDir -> $target\" -ForegroundColor Green",
            "        }",
            "    }",
            "",
            "    # Automatically wire NTFS directory junction on this PC's thin clone for any new entry.",
            "    if (-not (Test-Path -LiteralPath $parentDir -PathType Container)) {",
            "        continue",
            "    }",
            "    $item = Get-Item -LiteralPath $linkPath -Force -ErrorAction SilentlyContinue",
            "    if ($null -ne $item) {",
            "        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {",
            "            $rawTargets = @($item.Target | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) })",
            "            if ($rawTargets.Count -eq 0) {",
            "                continue",
            "            }",
            "            $curTargetNorm = Normalize-JunctionComparePath ([string]$rawTargets[0])",
            "            $wantTargetNorm = Normalize-JunctionComparePath $target",
            "            if ($curTargetNorm -eq $wantTargetNorm) {",
            "                continue",
            "            }",
            "            Write-Host \"[RELINK] $linkPath ($($rawTargets[0]) -> $target)\" -ForegroundColor Yellow",
            "            if ($item.PSIsContainer) {",
            "                [System.IO.Directory]::Delete($linkPath)",
            "            } else {",
            "                [System.IO.File]::Delete($linkPath)",
            "            }",
            "        } else {",
            "            $hasLocal = Get-ChildItem -LiteralPath $target -Force -ErrorAction SilentlyContinue",
            "            if ($r.seed_defaults -and (-not $hasLocal)) {",
            "                Get-ChildItem -LiteralPath $linkPath -Force -ErrorAction SilentlyContinue | ForEach-Object {",
            "                    Copy-Item -LiteralPath $_.FullName -Destination $target -Recurse -Force -ErrorAction SilentlyContinue",
            "                }",
            "            }",
            "            Remove-Item -LiteralPath $linkPath -Recurse -Force",
            "        }",
            "    }",
            "    try {",
            "        New-Item -ItemType Junction -Path $linkPath -Target $target | Out-Null",
            "        Write-Host \"[LINK]  $linkPath -> $target\" -ForegroundColor Cyan",
            "    } catch {",
            "        Write-Warning \"Could not create junction $linkPath -> ${target}: $_\"",
            "    }",
            "}",
            "Write-Host \"$InstallDir & clone redirects are ready.\" -ForegroundColor Green",
        ]
    )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage Windows mklink /J config & shader-cache redirects on lv_game_master."
    )
    parser.add_argument("--state-dir", default=str(state_dir()))
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="Show configured Windows redirects as JSON")

    p_add = sub.add_parser("add", help="Add or update one redirect entry")
    p_add.add_argument("--id", required=True)
    p_add.add_argument("--kind", choices=["config", "shader_cache"], default="config")
    p_add.add_argument("--master-path", required=True)
    p_add.add_argument("--windows-target", required=True)
    p_add.add_argument("--linux-target", default=None)
    p_add.add_argument("--seed-defaults", default="auto")
    p_add.add_argument("--enabled", default="true")

    p_rm = sub.add_parser("remove", help="Remove one redirect entry by id")
    p_rm.add_argument("--id", required=True)

    sub.add_parser("reset", help="Reset redirects to built-in defaults")

    p_ws = sub.add_parser("windows-setup-script", help="Print PowerShell mklink /J master setup script")
    p_ws.add_argument("--drive", default="E:")

    p_wc = sub.add_parser("windows-client-script", help="Print PowerShell client C:\\GameData bootstrap script")
    p_wc.add_argument("--drive", default="E:")

    p_rec = sub.add_parser("recover", help="Recover un-restored Windows link swap after crash")
    p_rec.add_argument("--vg", default=nc.resolve_default_vg())
    p_rec.add_argument("--master-lv", default=nc.resolve_default_master_lv())
    p_rec.add_argument("--mount-dir", default=nc.resolve_default_mount_dir())
    p_rec.add_argument("--vm-name", default=nc.resolve_default_vm_name())
    p_rec.add_argument("--run-as", default=nc.resolve_default_run_as())
    p_rec.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    base = Path(args.state_dir)

    try:
        if args.command == "list":
            print(json.dumps({"ok": True, "redirects": get_redirects(base)}, indent=2))
            return 0
        if args.command == "reset":
            print(json.dumps({"ok": True, "redirects": reset_redirects(base)}, indent=2))
            return 0
        if args.command == "add":
            cur = [e for e in get_redirects(base)["entries"] if e["id"].casefold() != args.id.strip().casefold()]
            seed = (
                args.kind == "config"
                if str(args.seed_defaults).strip().lower() == "auto"
                else nc.parse_bool_flag(args.seed_defaults, name="seed-defaults")
            )
            enabled = nc.parse_bool_flag(args.enabled, name="enabled")
            cur.append(
                {
                    "id": args.id,
                    "kind": args.kind,
                    "master_rel_path": args.master_path,
                    "windows_target": args.windows_target,
                    "linux_target": args.linux_target,
                    "seed_defaults": seed,
                    "enabled": enabled,
                }
            )
            print(json.dumps({"ok": True, "redirects": set_redirects(cur, base)}, indent=2))
            return 0
        if args.command == "remove":
            cur = [e for e in get_redirects(base)["entries"] if e["id"].casefold() != args.id.strip().casefold()]
            print(json.dumps({"ok": True, "redirects": set_redirects(cur, base)}, indent=2))
            return 0
        if args.command == "windows-setup-script":
            reg = get_redirects(base)
            sys.stdout.write(generate_windows_master_setup_ps1(reg["entries"], drive_letter=args.drive))
            return 0
        if args.command == "windows-client-script":
            reg = get_redirects(base)
            sys.stdout.write(generate_windows_client_bootstrap_ps1(reg["entries"], drive_letter=args.drive))
            return 0
        if args.command == "recover":
            logger = nc.RunLogger(SCRIPT_DIR / "logs", file_prefix="winlink-recover")
            cfg = type(
                "RecoverCfg",
                (),
                {
                    "vg": args.vg,
                    "master_lv": args.master_lv,
                    "mount_dir": Path(args.mount_dir),
                    "vm_name": args.vm_name,
                    "run_as_user": args.run_as,
                    "dry_run": args.dry_run,
                },
            )()
            recovered = recover_swapped_links_if_needed(cfg, logger, base=base)
            print(json.dumps({"ok": True, "recovered": recovered}, indent=2))
            return 0
    except (WinRedirectError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
