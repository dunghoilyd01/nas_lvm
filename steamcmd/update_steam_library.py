#!/usr/bin/env python3
"""
SteamLibrary Auto-Checker & Updater for Linux NAS (Windows Target Clients)

Scans all installed Steam games (appmanifest_*.acf) inside a SteamLibrary folder,
compares each game's local buildid & StateFlags against the latest remote buildid
on Steam (respecting per-game beta branches), and updates only outdated/incomplete
games in-place via SteamCMD forced to the Windows platform.

Zero external Python dependencies (uses Python 3 standard library only).
"""

from __future__ import annotations

import argparse
import codecs
from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import fcntl
import gzip
import http.client
import json
import os
from pathlib import Path
import pty
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zlib
from typing import Any, Iterable

_MAX_VDF_DEPTH = 64
_MAX_STEAM_API_RAW_BYTES = 16 * 1024 * 1024
_MAX_STEAM_API_DECOMPRESSED_BYTES = 64 * 1024 * 1024
_SAFE_STEAM_BRANCH_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SAFE_STEAM_USER_RE = re.compile(r"^[A-Za-z0-9._@-]{1,64}$")
_STEAMCMD_INTERACTIVE_PROMPT_MARKERS = (
    "Steam Guard code:",
    "Two-factor code:",
    "Enter the current code from your Steam Guard",
)


def _is_safe_installdir(installdir: str) -> bool:
    cleaned = str(installdir or "").strip()
    if not cleaned:
        return True
    if (
        "/" in cleaned
        or "\\" in cleaned
        or ":" in cleaned
        or cleaned in {".", ".."}
        or ".." in Path(cleaned).parts
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
    ):
        return False
    return True


def _decompress_gzip_bounded(
    raw_bytes: bytes, max_bytes: int = _MAX_STEAM_API_DECOMPRESSED_BYTES
) -> bytes:
    decomp = zlib.decompressobj(zlib.MAX_WBITS | 16)
    out = decomp.decompress(raw_bytes, max_bytes + 1)
    if len(out) > max_bytes or decomp.unconsumed_tail:
        raise ValueError(f"Gzip payload exceeds {max_bytes} bytes")
    tail = decomp.flush(max_bytes - len(out) + 1)
    if len(out) + len(tail) > max_bytes:
        raise ValueError(f"Gzip payload exceeds {max_bytes} bytes")
    return out + tail


def _atomic_write_bytes_secure(target: Path, payload: bytes) -> None:
    if target.is_symlink():
        raise ValueError(f"Refusing to overwrite symlinked file: {target}")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(payload)
            fp.flush()
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

# Exit codes
EXIT_OK_NO_UPDATES = 0
EXIT_OK_UPDATED = 0
EXIT_ERROR = 1
EXIT_OUTDATED_CHECK_ONLY = 10  # Returned only when --check-only --fail-on-outdated is used

ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]"
)
PLATFORM_OVERRIDE_LINE_RE = re.compile(
    r'^[ \t]*"platform_override_(?:dest|source)"[ \t]+"[^"]*"[ \t]*\r?\n?',
    re.IGNORECASE | re.MULTILINE,
)

# Steamworks Common Redistributables (Shared Only depot container) automatically
# created by SteamCMD; skipped in default library scans unless explicitly targeted.
SHARED_REDIST_APPIDS = frozenset({"228980"})

# Valve EAppState bitmask flags
APP_STATE_FULLY_INSTALLED = 4
APP_STATE_SHARED_ONLY = 64

_ENV_LINE_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")

DOWNLOAD_STAGING_ENV = "STEAM_DOWNLOAD_STAGING"


def _read_dotenv_var(key: str, default: str = "") -> str:
    """Read a config value from `os.environ` first, then `.env` files, then `default`."""
    env_val = os.environ.get(key, "").strip()
    if env_val:
        return env_val

    if "NAS_ENV_FILE" in os.environ:
        raw = os.environ.get("NAS_ENV_FILE", "").strip()
        candidates = [Path(raw).expanduser()] if raw else []
    else:
        here = Path(__file__).resolve().parent
        candidates = [here.parent / ".env", here / ".env"]

    for path in candidates:
        if not path.is_file():
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in content.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            match = _ENV_LINE_RE.match(line.rstrip("\r"))
            if not match or match.group(1) != key:
                continue
            val = match.group(2).strip()
            if len(val) >= 2 and (
                (val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")
            ):
                val = val[1:-1]
            val = val.strip()
            if val:
                return val
    return default


def is_clean_installed_state(state_flags: str) -> bool:
    """
    Return True when Steam `StateFlags` indicates a clean completed installation
    with no pending/running update bits set (`4` = FullyInstalled, `68` = SharedOnly|FullyInstalled).
    """
    cleaned = state_flags.strip()
    if not cleaned.isdigit():
        return False
    val = int(cleaned)
    return (val & APP_STATE_FULLY_INSTALLED) != 0 and (
        val & ~(APP_STATE_FULLY_INSTALLED | APP_STATE_SHARED_ONLY)
    ) == 0


@dataclass
class InstalledApp:
    appid: str
    name: str
    installdir: str
    local_buildid: str
    state_flags: str
    branch: str
    manifest_path: Path
    had_platform_override: bool
    user_optional_dlcs: tuple[str, ...] = ()
    mounted_optional_dlcs: tuple[str, ...] = ()
    disabled_dlcs: tuple[str, ...] = ()
    installed_depots: frozenset[str] = frozenset()
    installed_dlc_appids: frozenset[str] = frozenset()
    size_on_disk: int = 0
    installed_branch: str | None = None
    beta_password: str = ""
    language: str = ""
    target_language: str = ""
    explicit_language: str = ""
    has_explicit_zero_size: bool = False


@dataclass
class DlcInstallRequest:
    appid: str
    name: str
    parent_appid: str
    is_optional_dlc: bool
    expected_depots: frozenset[str] = frozenset()
    oslist: tuple[str, ...] = ()


@dataclass
class RemoteAppInfo:
    appid: str
    name: str
    app_type: str
    buildid: str | None
    parent_appid: str | None
    is_optional_dlc: bool
    oslist: tuple[str, ...] = ()
    dlc_depots_by_dlc: dict[str, frozenset[str]] = field(default_factory=dict)
    source: str = ""
    branches: tuple[dict[str, Any], ...] = ()
    baselanguages: tuple[str, ...] = ()
    platform_depot_languages: tuple[str, ...] = ()
    has_untagged_platform_depot: bool = False
    platform_depots: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def is_dlc(self) -> bool:
        if self.app_type.lower() == "dlc":
            return True
        return bool(self.parent_appid and self.buildid is None)

    @property
    def requires_language(self) -> bool:
        return bool(self.platform_depot_languages and not self.has_untagged_platform_depot)

    def available_languages(self) -> tuple[str, ...]:
        return merge_ordered_languages(self.platform_depot_languages, self.baselanguages)

    def _branch_manifest_bytes(self, depot_meta: dict[str, Any], branch: str) -> int:
        manifests = depot_meta.get("manifests")
        if not isinstance(manifests, dict) or not manifests:
            return 0
        branch_key = (branch or "public").strip().lower()
        chosen = None
        for k, v in manifests.items():
            if str(k).strip().lower() == branch_key and isinstance(v, dict):
                chosen = v
                break
        if chosen is None and branch_key != "public":
            for k, v in manifests.items():
                if str(k).strip().lower() == "public" and isinstance(v, dict):
                    chosen = v
                    break
        if not isinstance(chosen, dict):
            return 0
        size_val = chosen.get("size")
        if isinstance(size_val, int) and size_val > 0:
            return size_val
        dl_val = chosen.get("download")
        if isinstance(dl_val, int) and dl_val > 0:
            return dl_val
        return 0

    def expected_download_bytes(self, branch: str, language: str = "") -> int:
        """Return total manifest bytes across base platform depots matching `branch` and `language`."""
        lang_norm = (language or "").strip().lower()
        total = 0
        for meta in self.platform_depots.values():
            if meta.get("dlcappid"):
                continue
            depot_lang = str(meta.get("language") or "").strip().lower()
            if depot_lang and (not lang_norm or depot_lang != lang_norm):
                continue
            total += self._branch_manifest_bytes(meta, branch)
        return total

    def has_any_platform_depot_bytes(self, branch: str) -> bool:
        """Return True if any non-DLC platform depot has non-zero manifest bytes on `branch`."""
        for meta in self.platform_depots.values():
            if meta.get("dlcappid"):
                continue
            if self._branch_manifest_bytes(meta, branch) > 0:
                return True
        return False


@dataclass
class CheckResult:
    app: InstalledApp
    remote_buildid: str | None
    source: str
    needs_update: bool
    reason: str
    requested_dlcs: tuple[DlcInstallRequest, ...] = ()
    expected_content: bool = False
    had_manifest_before: bool = False
    remote_info: RemoteAppInfo | None = None


def merge_ordered_languages(*groups: Any) -> tuple[str, ...]:
    """Merge iterable language sequences into a normalized deduplicated tuple."""
    ordered: list[str] = []
    seen: set[str] = set()
    for group in groups:
        if not group:
            continue
        for lang in group:
            cleaned = str(lang or "").strip().lower()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                ordered.append(cleaned)
    return tuple(ordered)


def _parse_appid_csv_tuple(raw: Any) -> tuple[str, ...]:
    """Parse a comma-separated list of numeric Steam AppIDs, preserving order."""
    if not isinstance(raw, str):
        return ()
    seen: set[str] = set()
    out: list[str] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned.isdigit() and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out)


def _merge_ordered_ids(*groups: Any) -> list[str]:
    """Merge one or more iterables of numeric AppIDs, deduplicating while preserving order."""
    seen: set[str] = set()
    merged: list[str] = []
    for group in groups:
        for raw in group:
            cleaned = str(raw).strip()
            if cleaned.isdigit() and cleaned not in seen:
                seen.add(cleaned)
                merged.append(cleaned)
    return merged


# ---------------------------------------------------------------------------
# Valve Data Format (VDF / ACF) Parser
# ---------------------------------------------------------------------------


def strip_ansi(text: str) -> str:
    """Remove terminal ANSI escape sequences and normalize CRLF -> LF."""
    cleaned = ANSI_ESCAPE_RE.sub("", text)
    return cleaned.replace("\r\n", "\n").replace("\r", "\n")


def _tokenize_vdf_typed(text: str) -> list[tuple[str, str]]:
    """Tokenize Valve KeyValues (VDF/ACF) into (kind, value) tuples preserving brace vs string distinction."""
    tokens: list[tuple[str, str]] = []
    n = len(text)
    i = 0

    while i < n:
        ch = text[i]

        # Skip whitespace
        if ch in " \t\r\n":
            i += 1
            continue

        # Skip // comments
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            if nl == -1:
                break
            i = nl + 1
            continue

        # Structural braces
        if ch == "{":
            tokens.append(("LBRACE", "{"))
            i += 1
            continue
        if ch == "}":
            tokens.append(("RBRACE", "}"))
            i += 1
            continue

        # Quoted string
        if ch == '"':
            i += 1
            buf: list[str] = []
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    nxt = text[i + 1]
                    if nxt in ('"', "\\"):
                        buf.append(nxt)
                        i += 2
                        continue
                    if nxt == "n":
                        buf.append("\n")
                        i += 2
                        continue
                    if nxt == "t":
                        buf.append("\t")
                        i += 2
                        continue
                if c == '"':
                    i += 1
                    break
                buf.append(c)
                i += 1
            tokens.append(("STR", "".join(buf)))
            continue

        # Unquoted token
        start = i
        while i < n and text[i] not in ' \t\r\n{}"':
            if text[i] == "/" and i + 1 < n and text[i + 1] == "/":
                break
            i += 1
        tokens.append(("STR", text[start:i]))

    return tokens


def tokenize_vdf(text: str) -> list[str]:
    """Tokenize Valve KeyValues (VDF/ACF) text, handling escapes and comments."""
    return [val for _kind, val in _tokenize_vdf_typed(text)]


def _deep_merge_dicts(dst: dict[str, Any], src: dict[str, Any]) -> None:
    """Recursively merge src dict into dst dict."""
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _deep_merge_dicts(dst[k], v)
        else:
            dst[k] = v


def parse_vdf(text: str) -> dict[str, Any]:
    """Parse Valve KeyValues (VDF/ACF) text into nested Python dictionaries."""
    tokens = _tokenize_vdf_typed(text)
    pos = 0
    total = len(tokens)

    def parse_mapping(stop_on_brace: bool, depth: int = 0) -> dict[str, Any]:
        nonlocal pos
        if depth > _MAX_VDF_DEPTH:
            raise ValueError(f"VDF nesting exceeds maximum safe depth ({_MAX_VDF_DEPTH})")
        result: dict[str, Any] = {}
        while pos < total:
            kind, key = tokens[pos]
            if kind == "RBRACE":
                pos += 1
                if stop_on_brace:
                    return result
                continue
            if kind == "LBRACE":
                # Unexpected anonymous block; consume safely
                pos += 1
                parse_mapping(stop_on_brace=True, depth=depth + 1)
                continue

            pos += 1
            if pos >= total:
                break

            nxt_kind, nxt_val = tokens[pos]
            if nxt_kind == "LBRACE":
                pos += 1
                sub = parse_mapping(stop_on_brace=True, depth=depth + 1)
                if isinstance(result.get(key), dict):
                    _deep_merge_dicts(result[key], sub)
                else:
                    result[key] = sub
            elif nxt_kind == "RBRACE":
                # Malformed key without value right before '}'
                result[key] = ""
            else:
                result[key] = nxt_val
                pos += 1
        return result

    return parse_mapping(stop_on_brace=False, depth=0)


def get_ci(mapping: dict[str, Any] | None, key: str, default: Any = None) -> Any:
    """Case-insensitive dictionary lookup."""
    if not isinstance(mapping, dict):
        return default
    if key in mapping:
        return mapping[key]
    target = key.lower()
    for k, v in mapping.items():
        if k.lower() == target:
            return v
    return default


def extract_app_vdf_blocks(
    raw_output: str,
    target_appids: set[str],
    *,
    already_stripped: bool = False,
) -> dict[str, str]:
    """
    Extract top-level `"<appid>" { ... }` VDF blocks from SteamCMD's `app_info_print` output.
    Uses column-0 anchoring and quote-aware balanced brace matching so nested depot/DLC
    sub-blocks matching another appid and braces inside strings never break parsing.
    """
    text = raw_output if already_stripped else strip_ansi(raw_output)
    blocks: dict[str, str] = {}
    n = len(text)

    # Top-level app_info_print blocks always begin at column 0 (nested depot keys are indented)
    header_re = re.compile(r'(?:^|\n)"(\d+)"[ \t]*\n\{')

    search_pos = 0
    while search_pos < n:
        match = header_re.search(text, search_pos)
        if not match:
            break

        appid = match.group(1)
        brace_start = text.rfind("{", match.start(), match.end())
        depth = 0
        in_quotes = False
        i = brace_start
        closed = False

        while i < n:
            ch = text[i]
            if in_quotes:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == '"':
                    in_quotes = False
            else:
                if ch == "/" and i + 1 < n and text[i + 1] == "/":
                    nl = text.find("\n", i + 2)
                    if nl == -1:
                        i = n
                        break
                    i = nl + 1
                    continue
                if ch == '"':
                    in_quotes = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        closed = True
                        if appid in target_appids:
                            block_str = f'"{appid}"\n' + text[brace_start : i + 1]
                            prev = blocks.get(appid)
                            # Keep the latest complete block, unless an earlier block already had
                            # depots and the newer one is empty/smaller
                            if (
                                prev is None
                                or '"depots"' in block_str.lower()
                                or ('"depots"' not in prev.lower() and len(block_str) >= len(prev))
                            ):
                                blocks[appid] = block_str
                        break
            i += 1

        # Advance past the entire top-level block so nothing inside it can be re-matched
        search_pos = (i + 1) if closed else match.end()

    return blocks


# ---------------------------------------------------------------------------
# SteamLibrary Discovery & Manifest Inspection
# ---------------------------------------------------------------------------


def resolve_steamapps_dir(library_path: Path, create_if_missing: bool = False) -> Path:
    """Locate the `steamapps` directory inside a SteamLibrary path (case-insensitive)."""
    if not library_path.exists():
        if create_if_missing:
            library_path.mkdir(parents=True, exist_ok=True)
        else:
            raise FileNotFoundError(f"SteamLibrary path does not exist: {library_path}")

    if library_path.name.lower() == "steamapps" and library_path.is_dir():
        return library_path.resolve()

    matches = sorted(
        (
            entry
            for entry in library_path.iterdir()
            if entry.is_dir() and entry.name.lower() == "steamapps"
        ),
        key=lambda p: p.name,
    )
    if not matches:
        if create_if_missing:
            steamapps = library_path / "steamapps"
            (steamapps / "common").mkdir(parents=True, exist_ok=True)
            return steamapps.resolve()
        raise FileNotFoundError(
            f"Could not find 'steamapps' folder inside {library_path}. "
            "Verify that game_master is mounted and points to SteamLibrary."
        )
    if len(matches) > 1:
        print(
            f"[WARN] Multiple case-variant steamapps folders found in {library_path}: "
            f"{[m.name for m in matches]}. Using {matches[0]}",
            file=sys.stderr,
        )
    return matches[0].resolve()


def parse_manifest_file(acf_path: Path) -> InstalledApp | None:
    """Read and parse a single appmanifest_<appid>.acf file."""
    try:
        raw = acf_path.read_text(encoding="utf-8", errors="replace")
        data = parse_vdf(raw)
    except (OSError, ValueError) as exc:
        print(f"[WARN] Skipping unreadable/corrupted manifest {acf_path}: {exc}", file=sys.stderr)
        return None
    app_state = get_ci(data, "AppState")
    if not isinstance(app_state, dict):
        print(f"[WARN] Skipping malformed manifest (missing AppState): {acf_path}", file=sys.stderr)
        return None

    def _as_str(val: Any, fallback: str = "") -> str:
        return val.strip() if isinstance(val, str) else fallback

    appid = _as_str(get_ci(app_state, "appid", ""))
    if not appid.isdigit():
        m = re.search(r"appmanifest_(\d+)\.acf$", acf_path.name, re.IGNORECASE)
        if m:
            appid = m.group(1)
        else:
            print(f"[WARN] Skipping manifest without numeric appid: {acf_path}", file=sys.stderr)
            return None

    name = _as_str(get_ci(app_state, "name")) or f"App {appid}"
    installdir = _as_str(get_ci(app_state, "installdir"))
    buildid = _as_str(get_ci(app_state, "buildid")) or "0"
    state_flags = _as_str(get_ci(app_state, "StateFlags")) or "0"
    raw_size = _as_str(get_ci(app_state, "SizeOnDisk"))
    size_on_disk = int(raw_size) if raw_size.isdigit() else 0
    has_explicit_zero_size = raw_size == "0"

    user_cfg = get_ci(app_state, "UserConfig", {})
    mounted_cfg = get_ci(app_state, "MountedConfig", {})
    branch = (
        _as_str(get_ci(user_cfg, "BetaKey"))
        or _as_str(get_ci(mounted_cfg, "BetaKey"))
        or "public"
    )
    language = (
        _as_str(get_ci(user_cfg, "language"))
        or _as_str(get_ci(mounted_cfg, "language"))
    ).lower()

    had_override = bool(
        get_ci(user_cfg, "platform_override_dest")
        or get_ci(user_cfg, "platform_override_source")
        or get_ci(mounted_cfg, "platform_override_dest")
        or get_ci(mounted_cfg, "platform_override_source")
    )

    user_optional_dlcs = _parse_appid_csv_tuple(get_ci(user_cfg, "optionaldlc"))
    mounted_optional_dlcs = _parse_appid_csv_tuple(get_ci(mounted_cfg, "optionaldlc"))
    raw_disabled = get_ci(user_cfg, "DisabledDLC")
    if raw_disabled is None:
        raw_disabled = get_ci(mounted_cfg, "DisabledDLC")
    disabled_dlcs = _parse_appid_csv_tuple(raw_disabled)

    installed_depots_set: set[str] = set()
    installed_dlc_ids_set: set[str] = set()
    installed_depots_node = get_ci(app_state, "InstalledDepots")
    if isinstance(installed_depots_node, dict):
        for depot_key, depot_val in installed_depots_node.items():
            depot_id = str(depot_key).strip()
            if depot_id.isdigit():
                installed_depots_set.add(depot_id)
            if isinstance(depot_val, dict):
                dlc_id = _as_str(get_ci(depot_val, "dlcappid"))
                if dlc_id.isdigit():
                    installed_dlc_ids_set.add(dlc_id)

    return InstalledApp(
        appid=appid,
        name=name,
        installdir=installdir,
        local_buildid=buildid,
        state_flags=state_flags,
        branch=branch,
        manifest_path=acf_path,
        had_platform_override=had_override,
        user_optional_dlcs=user_optional_dlcs,
        mounted_optional_dlcs=mounted_optional_dlcs,
        disabled_dlcs=disabled_dlcs,
        installed_depots=frozenset(installed_depots_set),
        installed_dlc_appids=frozenset(installed_dlc_ids_set),
        size_on_disk=size_on_disk,
        installed_branch=branch,
        language=language,
        has_explicit_zero_size=has_explicit_zero_size,
    )


def scan_installed_apps(
    steamapps_dir: Path,
    include_appids: set[str] | None = None,
    exclude_appids: set[str] | None = None,
) -> list[InstalledApp]:
    """Scan all appmanifest_*.acf files in steamapps_dir."""
    manifests = sorted(
        p
        for p in steamapps_dir.iterdir()
        if p.is_file() and re.match(r"^appmanifest_\d+\.acf$", p.name, re.IGNORECASE)
    )

    apps: list[InstalledApp] = []
    for acf_path in manifests:
        app = parse_manifest_file(acf_path)
        if app is None:
            continue
        if include_appids is not None:
            if app.appid not in include_appids:
                continue
        elif app.appid in SHARED_REDIST_APPIDS:
            continue
        if exclude_appids and app.appid in exclude_appids:
            continue
        apps.append(app)

    apps.sort(key=lambda a: int(a.appid))
    return apps


def _find_child_ci(parent: Path, name: str) -> Path | None:
    """Locate a direct child of `parent` matching `name` (exact first, then case-insensitive)."""
    if not _is_safe_installdir(name):
        return None
    direct = parent / name
    if direct.exists() or direct.is_symlink():
        return direct
    target = name.lower()
    try:
        for entry in sorted(parent.iterdir(), key=lambda p: p.name):
            if entry.name.lower() == target:
                return entry
    except OSError:
        pass
    return None


def _resolve_managed_subdir(
    steamapps_dir: Path,
    name: str,
    *,
    staging_root: Path | None = None,
) -> Path | None:
    """Locate a staging/temp subdir, following a symlink only inside `staging_root`."""
    path = _find_child_ci(steamapps_dir, name)
    if path is None:
        return None
    if path.is_symlink():
        if staging_root is None:
            return None
        try:
            resolved = path.resolve()
            base = steamapps_dir.resolve()
            allowed = staging_root.expanduser().resolve()
        except OSError:
            return None
        if resolved == base or not resolved.is_dir() or allowed not in resolved.parents:
            return None
        return resolved
    if path.is_dir():
        return path
    return None


def _safe_remove_inside(root: Path, target: Path, removed_paths: list[str]) -> bool:
    """Remove a file or directory only if it is not a symlink and resolves strictly inside `root`."""
    if target.is_symlink() or not target.exists():
        return False
    root_resolved = root.resolve()
    target_resolved = target.resolve()
    if target_resolved == root_resolved or root_resolved not in target_resolved.parents:
        raise ValueError(f"Refusing to remove path outside {root_resolved}: {target_resolved}")
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    removed_paths.append(str(target))
    return True


def uninstall_app(
    steamapps_dir: Path,
    appid: str,
    *,
    allow_shared_redist: bool = False,
    staging_root: Path | None = None,
) -> dict[str, Any]:
    """
    Safely uninstall an installed Steam AppID from `steamapps_dir`.

    Removes `common/<installdir>` only when not shared by another installed app, cleans up
    per-AppID staging/workshop cache, and deletes `appmanifest_<appid>.acf` last so a
    validation or removal failure never unregisters an app whose files remain on disk.
    """
    cleaned_id = str(appid).strip()
    if not cleaned_id.isdigit():
        raise ValueError(f"Steam AppID must be numeric, got: {appid!r}")
    if cleaned_id in SHARED_REDIST_APPIDS and not allow_shared_redist:
        raise ValueError(
            f"Refusing to uninstall Steamworks Common Redistributables (AppID {cleaned_id})."
        )

    manifest_path = _find_child_ci(steamapps_dir, f"appmanifest_{cleaned_id}.acf")
    if manifest_path is None or not manifest_path.is_file():
        raise FileNotFoundError(
            f"Steam AppID {cleaned_id} is not installed in {steamapps_dir}."
        )
    if manifest_path.is_symlink():
        raise ValueError(f"Refusing to remove symlinked manifest: {manifest_path}")

    parsed = parse_manifest_file(manifest_path)
    name = parsed.name if parsed else f"App {cleaned_id}"
    installdir = parsed.installdir.strip() if parsed else ""

    if installdir:
        if (
            "/" in installdir
            or "\\" in installdir
            or installdir in {".", ".."}
            or ".." in Path(installdir).parts
        ):
            raise ValueError(
                f"Refusing unsafe installdir {installdir!r} in {manifest_path.name}."
            )

    manifest_resolved = manifest_path.resolve()
    shared_installdir = False
    if installdir:
        target_dir_lower = installdir.lower()
        for entry in sorted(steamapps_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_file() or not re.match(r"^appmanifest_\d+\.acf$", entry.name, re.IGNORECASE):
                continue
            if entry.resolve() == manifest_resolved:
                continue
            other = parse_manifest_file(entry)
            if other and other.installdir.strip().lower() == target_dir_lower:
                shared_installdir = True
                break

    removed_paths: list[str] = []

    removed_game_dir = False
    if installdir and not shared_installdir:
        common_dir = _find_child_ci(steamapps_dir, "common")
        if common_dir is not None and common_dir.is_dir() and not common_dir.is_symlink():
            game_dir = _find_child_ci(common_dir, installdir)
            if game_dir is not None:
                if game_dir.is_symlink():
                    raise ValueError(f"Refusing to remove symlinked game directory: {game_dir}")
                if game_dir.is_dir():
                    removed_game_dir = _safe_remove_inside(common_dir, game_dir, removed_paths)

    # Clean per-AppID staging / temp / shadercache / workshop artifacts inside steamapps_dir.
    # `downloading`/`temp` may be symlinks into a fast filesystem (STEAM_DOWNLOAD_STAGING).
    downloading_dir = _resolve_managed_subdir(
        steamapps_dir, "downloading", staging_root=staging_root
    )
    if downloading_dir is not None:
        app_dl = downloading_dir / cleaned_id
        if app_dl.is_dir():
            _safe_remove_inside(downloading_dir, app_dl, removed_paths)
        patch_re = re.compile(rf"^state_{re.escape(cleaned_id)}_.*\.patch$", re.IGNORECASE)
        for child in list(downloading_dir.iterdir()):
            if child.is_file() and patch_re.match(child.name):
                _safe_remove_inside(downloading_dir, child, removed_paths)

    for folder_name in ("temp", "shadercache"):
        sub_dir = _resolve_managed_subdir(
            steamapps_dir, folder_name, staging_root=staging_root
        )
        if sub_dir is not None:
            target = sub_dir / cleaned_id
            if target.is_dir():
                _safe_remove_inside(sub_dir, target, removed_paths)

    workshop_dir = _find_child_ci(steamapps_dir, "workshop")
    if workshop_dir is not None and workshop_dir.is_dir() and not workshop_dir.is_symlink():
        content_dir = _find_child_ci(workshop_dir, "content")
        if content_dir is not None and content_dir.is_dir() and not content_dir.is_symlink():
            ws_app = content_dir / cleaned_id
            if ws_app.is_dir():
                _safe_remove_inside(steamapps_dir, ws_app, removed_paths)
        ws_acf = _find_child_ci(workshop_dir, f"appworkshop_{cleaned_id}.acf")
        if ws_acf is not None and ws_acf.is_file():
            _safe_remove_inside(steamapps_dir, ws_acf, removed_paths)

    manifest_path.unlink()
    removed_paths.append(str(manifest_path))

    return {
        "appid": cleaned_id,
        "name": name,
        "installdir": installdir,
        "removed_game_dir": removed_game_dir,
        "shared_installdir": shared_installdir,
        "removed_paths": removed_paths,
    }


# ---------------------------------------------------------------------------
# SteamCMD Execution & Symlink Management
# ---------------------------------------------------------------------------


def find_steamcmd_binary(explicit_path: str | None) -> Path:
    """Locate steamcmd or steamcmd.sh on the Linux NAS."""
    if explicit_path:
        p = Path(explicit_path).expanduser()
        if p.is_file():
            return p
        found = shutil.which(explicit_path)
        if found:
            return Path(found)
        raise FileNotFoundError(f"SteamCMD binary not found at: {explicit_path}")

    for name in ("steamcmd", "steamcmd.sh"):
        found = shutil.which(name)
        if found:
            return Path(found)

    candidates = [
        Path("/opt/steamcmd/steamcmd.sh"),
        Path("/usr/games/steamcmd"),
        Path.home() / "steamcmd" / "steamcmd.sh",
        Path.home() / ".local" / "share" / "Steam" / "steamcmd.sh",
        Path("/srv/steamcmd/steamcmd.sh"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate

    raise FileNotFoundError(
        "Could not find 'steamcmd' or 'steamcmd.sh'. Install steamcmd or pass --steamcmd /path/to/steamcmd.sh"
    )


def resolve_steamcmd_root(steamcmd_bin: Path, explicit_root: str | None) -> Path:
    """
    Determine the runtime root directory where SteamCMD looks for its `steamapps/` folder.
    - Standalone tarball (`/opt/steamcmd/steamcmd.sh`): uses `/opt/steamcmd`
    - Distro wrapper (`/usr/games/steamcmd`, `/usr/bin/steamcmd`): uses `~/.local/share/Steam`
    """
    if explicit_root:
        return Path(explicit_root).expanduser().resolve()

    resolved_bin = steamcmd_bin.resolve()
    parent = resolved_bin.parent
    if (parent / "linux32" / "steamcmd").exists() and os.access(parent, os.W_OK):
        return parent

    return (Path.home() / ".local" / "share" / "Steam").resolve()


def _parse_loginusers_ranking(loginusers_path: Path) -> dict[str, tuple[int, int]]:
    """Return {account_name_lower: (most_recent_flag, timestamp)} from loginusers.vdf."""
    if not loginusers_path.is_file():
        return {}
    try:
        parsed = parse_vdf(loginusers_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    users = get_ci(parsed, "users")
    if not isinstance(users, dict):
        return {}

    ranking: dict[str, tuple[int, int]] = {}
    for entry in users.values():
        if not isinstance(entry, dict):
            continue
        acct = str(get_ci(entry, "AccountName", "")).strip()
        if not acct or acct.lower() == "anonymous":
            continue
        most_recent = 1 if str(get_ci(entry, "MostRecent", "0")).strip() == "1" else 0
        try:
            ts = int(str(get_ci(entry, "Timestamp", "0")).strip())
        except ValueError:
            ts = 0
        prev = ranking.get(acct.lower())
        cand = (most_recent, ts)
        if prev is None or cand > prev:
            ranking[acct.lower()] = cand
    return ranking


def detect_cached_steam_user(
    steamcmd_root: Path | None = None,
    extra_config_dirs: list[Path] | None = None,
) -> tuple[str, Path] | None:
    """
    Auto-detect a cached SteamCMD login username from Steam's config/config.vdf
    (InstallConfigStore -> Software -> Valve -> Steam -> Accounts) or config/loginusers.vdf.
    Returns (username, source_vdf_path) if found, otherwise None.
    """
    candidates: list[Path] = []
    if steamcmd_root is not None:
        candidates.append(steamcmd_root / "config")
    if extra_config_dirs is not None:
        candidates.extend(extra_config_dirs)
    else:
        home = Path.home()
        candidates.extend(
            [
                home / ".local" / "share" / "Steam" / "config",
                home / ".steam" / "steam" / "config",
                home / ".steam" / "root" / "config",
                home / "Steam" / "config",
                home / "steamcmd" / "config",
                Path("/opt/steamcmd/config"),
            ]
        )

    seen_dirs: set[Path] = set()
    ordered_dirs: list[Path] = []
    for cfg_dir in candidates:
        try:
            resolved = cfg_dir.expanduser().resolve()
        except OSError:
            resolved = cfg_dir.expanduser()
        if resolved not in seen_dirs:
            seen_dirs.add(resolved)
            ordered_dirs.append(resolved)

    for cfg_dir in ordered_dirs:
        if not cfg_dir.is_dir():
            continue
        loginusers_path = cfg_dir / "loginusers.vdf"
        login_rank = _parse_loginusers_ranking(loginusers_path)

        config_vdf = cfg_dir / "config.vdf"
        if config_vdf.is_file():
            try:
                parsed = parse_vdf(config_vdf.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError):
                parsed = {}
            store = get_ci(parsed, "InstallConfigStore")
            software = get_ci(store, "Software")
            valve = get_ci(software, "Valve")
            steam = get_ci(valve, "Steam")
            accounts = get_ci(steam, "Accounts")
            if isinstance(accounts, dict):
                names = [
                    str(name).strip()
                    for name in accounts.keys()
                    if str(name).strip() and str(name).strip().lower() != "anonymous"
                ]
                if names:
                    names.sort(
                        key=lambda n: login_rank.get(n.lower(), (0, 0)),
                        reverse=True,
                    )
                    return names[0], config_vdf

        if login_rank:
            # Recover original-case AccountName from loginusers.vdf
            try:
                parsed_lu = parse_vdf(
                    loginusers_path.read_text(encoding="utf-8", errors="replace")
                )
                users = get_ci(parsed_lu, "users")
            except (OSError, ValueError):
                users = None
            if isinstance(users, dict):
                best_name: str | None = None
                best_score = (-1, -1)
                for entry in users.values():
                    if not isinstance(entry, dict):
                        continue
                    acct = str(get_ci(entry, "AccountName", "")).strip()
                    if not acct or acct.lower() == "anonymous":
                        continue
                    score = login_rank.get(acct.lower(), (0, 0))
                    if score > best_score:
                        best_score = score
                        best_name = acct
                if best_name:
                    return best_name, loginusers_path

    return None


def _terminate_process_group(proc: subprocess.Popen[bytes]) -> None:
    """Force-stop SteamCMD and any child processes in its session/process group."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _validate_runscript_arg(value: str, field_name: str) -> str:
    """Reject control/newline characters that would inject extra commands into a SteamCMD runscript."""
    if any(ch in value for ch in ("\n", "\r", "\x00", "\t")):
        raise ValueError(f"Invalid {field_name}: contains forbidden control character")
    return value


def _validate_steam_branch_token(branch: str, field_name: str = "branch") -> str:
    cleaned = _validate_runscript_arg(str(branch or "").strip(), field_name)
    if not _SAFE_STEAM_BRANCH_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid {field_name} {branch!r}: must match [A-Za-z0-9._-] (1-64 chars)"
        )
    return cleaned


def _validate_steam_user_token(steam_user: str) -> str:
    cleaned = _validate_runscript_arg(str(steam_user or "").strip(), "steam_user")
    if not _SAFE_STEAM_USER_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid Steam username {steam_user!r}: contains disallowed characters"
        )
    return cleaned


STEAMCMD_LOGIN_ERROR_MARKERS = (
    "Invalid Password",
    "Steam Guard code",
    "Enter the current code from your Steam Guard",
    "Two-factor code",
    "Cached credentials not found",
    "Login Failure",
    "FAILED login with result code",
    "FAILED (Invalid Password)",
    "FAILED (Rate Limit Exceeded)",
    "FAILED (Account Logon Denied)",
    "FAILED (Two-factor code mismatch)",
    "FAILED (No Connection)",
    "FAILED (Service Unavailable)",
    "FAILED (Timeout)",
    "Not logged on",
)
_STEAMCMD_LOGIN_FAILED_RE = re.compile(
    r"Logging in user\b[^\r\n]*\bFAILED(?:\s*\([^)\r\n]+\))?",
    re.IGNORECASE,
)
_STEAMCMD_NOT_LOGGED_ON_RE = re.compile(r"\bnot logged on\b", re.IGNORECASE)


def _detect_login_error(cleaned_output: str) -> str | None:
    """Detect SteamCMD login errors in non-VDF console output."""
    first_block = re.search(r'(?:^|\n)"\d+"[ \t]*\n\{', cleaned_output)
    prefix = cleaned_output[: first_block.start()] if first_block else cleaned_output
    for marker in STEAMCMD_LOGIN_ERROR_MARKERS:
        if marker in prefix:
            return marker
    m_failed = _STEAMCMD_LOGIN_FAILED_RE.search(prefix)
    if m_failed:
        return m_failed.group(0).strip()
    if _STEAMCMD_NOT_LOGGED_ON_RE.search(prefix):
        return "Not logged on"
    return None


def _redact_text(text: str, secrets: list[str] | tuple[str, ...]) -> str:
    cleaned = text
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "***")
    return cleaned


_STEAMCMD_PROGRESS_LINE_RE = re.compile(
    r"^\s*Update state\s*\(0x[0-9a-fA-F]+\)\s*([a-zA-Z ]+?),\s*progress:\s*(\d+(?:\.\d+)?)\s*\((\d+)\s*/\s*(\d+)\)",
    re.IGNORECASE,
)
_STEAMCMD_SELF_UPDATE_LINE_RE = re.compile(
    r"^\s*Downloading update\s*\(\s*([\d,]+)\s*/\s*([\d,]+)\s*KB\s*\)",
    re.IGNORECASE,
)


class _PtyStreamLineRelay:
    """Normalize PTY \\r/\\n progress updates into throttled \\n-terminated lines for log pipes."""

    def __init__(self, redact_patterns: tuple[str, ...] | list[str] = ()) -> None:
        self.redact_patterns = redact_patterns
        self._buf = ""
        self._last_stage = ""
        self._last_pct = -1.0
        self._last_emit_ts = 0.0

    def _emit_line(self, raw_line: str) -> None:
        cleaned = ANSI_ESCAPE_RE.sub("", raw_line).strip()
        if not cleaned:
            return
        if self.redact_patterns:
            cleaned = _redact_text(cleaned, self.redact_patterns)

        m_prog = _STEAMCMD_PROGRESS_LINE_RE.match(cleaned)
        if m_prog:
            stage = m_prog.group(1).strip().lower()
            pct = float(m_prog.group(2))
            now = time.monotonic()
            should_emit = (
                stage != self._last_stage
                or abs(pct - self._last_pct) >= 1.0
                or (pct >= 100.0 and self._last_pct < 100.0)
                or (now - self._last_emit_ts) >= 0.5
            )
            if not should_emit:
                return
            self._last_stage = stage
            self._last_pct = pct
            self._last_emit_ts = now
        else:
            m_self = _STEAMCMD_SELF_UPDATE_LINE_RE.match(cleaned)
            if m_self:
                done_kb = int(m_self.group(1).replace(",", ""))
                total_kb = int(m_self.group(2).replace(",", ""))
                pct = (done_kb * 100.0 / total_kb) if total_kb > 0 else 0.0
                now = time.monotonic()
                should_emit = (
                    self._last_stage != "__self_update__"
                    or abs(pct - self._last_pct) >= 2.0
                    or (pct >= 100.0 and self._last_pct < 100.0)
                    or (now - self._last_emit_ts) >= 0.5
                )
                if not should_emit:
                    return
                self._last_stage = "__self_update__"
                self._last_pct = pct
                self._last_emit_ts = now

        sys.stdout.write(cleaned + "\n")
        sys.stdout.flush()

    def feed(self, text: str) -> None:
        if not text:
            return
        self._buf += text
        while True:
            idx_n = self._buf.find("\n")
            idx_r = self._buf.find("\r")
            if idx_n == -1 and idx_r == -1:
                break
            if idx_n == -1:
                idx = idx_r
            elif idx_r == -1:
                idx = idx_n
            else:
                idx = min(idx_n, idx_r)
            line = self._buf[:idx]
            sep_len = 2 if (self._buf[idx : idx + 2] == "\r\n") else 1
            self._buf = self._buf[idx + sep_len :]
            self._emit_line(line)

    def flush(self) -> None:
        if self._buf:
            self._emit_line(self._buf)
            self._buf = ""


def run_steamcmd_pty(
    steamcmd_bin: Path,
    runscript_lines: list[str],
    stream_output: bool = False,
    timeout_sec: int | None = None,
    redact_patterns: tuple[str, ...] | list[str] = (),
    idle_timeout_sec: float | None = None,
    compact_progress: bool = False,
) -> tuple[int, str]:
    """
    Execute SteamCMD inside a pseudo-terminal (PTY) using `+runscript`.
    Running inside a PTY avoids SteamCMD's Linux stdout pipe truncation bug on large
    `app_info_print` responses and flushes progress cleanly.
    """
    with tempfile.NamedTemporaryFile(
        mode="w", prefix="steamcmd_script_", suffix=".txt", delete=False, encoding="utf-8"
    ) as tf:
        script_path = Path(tf.name)
        tf.write("\n".join(runscript_lines) + "\n")

    master_fd, slave_fd = pty.openpty()
    cmd = [str(steamcmd_bin), "+runscript", str(script_path)]
    chunks: list[bytes] = []
    retained_lines: list[str] = []
    compact_tail = ""
    start_time = time.monotonic()
    last_activity = start_time
    proc: subprocess.Popen[bytes] | None = None
    # Always line-buffer when redacting secrets so passwords split across PTY reads never leak.
    use_line_relay = bool(stream_output and (not sys.stdout.isatty() or redact_patterns))
    relay = _PtyStreamLineRelay(redact_patterns) if use_line_relay else None
    prompt_window = ""

    def _keep_compact_line(raw_line: str) -> None:
        cleaned_ln = strip_ansi(raw_line).strip()
        if not cleaned_ln:
            return
        if _STEAMCMD_PROGRESS_LINE_RE.search(cleaned_ln) or _STEAMCMD_SELF_UPDATE_LINE_RE.search(cleaned_ln):
            return
        retained_lines.append(raw_line)

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            start_new_session=True,
        )
        os.close(slave_fd)
        slave_fd = -1

        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        while True:
            now_mono = time.monotonic()
            wait_timeout = 1.0
            if timeout_sec is not None:
                remaining = timeout_sec - (now_mono - start_time)
                if remaining <= 0:
                    _terminate_process_group(proc)
                    raise TimeoutError(f"SteamCMD timed out after {timeout_sec}s")
                wait_timeout = min(wait_timeout, remaining)
            if idle_timeout_sec is not None:
                idle_remaining = idle_timeout_sec - (now_mono - last_activity)
                if idle_remaining <= 0:
                    _terminate_process_group(proc)
                    raise TimeoutError(
                        f"SteamCMD produced no output for {int(idle_timeout_sec)}s (possible network or login stall)"
                    )
                wait_timeout = min(wait_timeout, idle_remaining)

            try:
                ready, _, _ = select.select([master_fd], [], [], wait_timeout)
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                break

            if not ready:
                if proc.poll() is not None:
                    try:
                        ready_drain, _, _ = select.select([master_fd], [], [], 0.05)
                    except OSError:
                        ready_drain = []
                    if not ready_drain:
                        break
                else:
                    continue

            try:
                data = os.read(master_fd, 8192)
                if not data:
                    break
                last_activity = time.monotonic()
                text = decoder.decode(data, final=False)
                if compact_progress:
                    combined_compact = compact_tail + text.replace("\r\n", "\n").replace("\r", "\n")
                    parts = combined_compact.split("\n")
                    compact_tail = parts.pop()
                    for ln in parts:
                        _keep_compact_line(ln)
                else:
                    chunks.append(data)

                if text:
                    prompt_window = (prompt_window + strip_ansi(text))[-512:]
                    if stream_output:
                        if relay is not None:
                            relay.feed(text)
                        else:
                            sys.stdout.write(text)
                            sys.stdout.flush()
                    if any(marker in prompt_window for marker in _STEAMCMD_INTERACTIVE_PROMPT_MARKERS):
                        _terminate_process_group(proc)
                        break
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                # Linux raises EIO on PTY master EOF when child closes slave fd
                break

        tail = decoder.decode(b"", final=True)
        if compact_progress:
            combined_compact = compact_tail + tail.replace("\r\n", "\n").replace("\r", "\n")
            for ln in combined_compact.split("\n"):
                _keep_compact_line(ln)
        if tail and stream_output:
            if relay is not None:
                relay.feed(tail)
            else:
                sys.stdout.write(tail)
                sys.stdout.flush()
        if relay is not None:
            relay.flush()

        ret = proc.wait()
    finally:
        if proc is not None and proc.poll() is None:
            _terminate_process_group(proc)
        if slave_fd != -1:
            try:
                os.close(slave_fd)
            except OSError:
                pass
        try:
            os.close(master_fd)
        except OSError:
            pass
        script_path.unlink(missing_ok=True)

    output = "\n".join(retained_lines) if compact_progress else b"".join(chunks).decode("utf-8", errors="replace")
    if redact_patterns:
        output = _redact_text(output, redact_patterns)
    return ret, output


# ---------------------------------------------------------------------------
# Remote BuildID Lookup (SteamCMD + Optional Web API Fallback)
# ---------------------------------------------------------------------------


def extract_branches_from_appinfo(app_node: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract all depot branches and their build metadata from parsed appinfo."""
    depots = get_ci(app_node, "depots")
    branches = get_ci(depots, "branches")
    if not isinstance(branches, dict):
        return []

    rows: list[dict[str, Any]] = []
    for raw_name, branch_info in branches.items():
        name = str(raw_name).strip()
        if not name or not isinstance(branch_info, dict):
            continue
        raw_bid = get_ci(branch_info, "buildid")
        bid_str = str(raw_bid).strip() if raw_bid is not None else ""
        buildid = bid_str if bid_str.isdigit() else None
        desc = str(get_ci(branch_info, "description", "") or "").strip()
        raw_time = get_ci(branch_info, "timeupdated")
        time_str = str(raw_time).strip() if raw_time is not None else ""
        timeupdated = int(time_str) if time_str.isdigit() and int(time_str) > 0 else None
        pwd_raw = str(get_ci(branch_info, "pwdrequired", "") or "").strip().lower()
        pwdrequired = pwd_raw in ("1", "true", "yes")
        rows.append(
            {
                "name": name,
                "buildid": buildid,
                "description": desc,
                "timeupdated": timeupdated,
                "pwdrequired": pwdrequired,
            }
        )

    rows.sort(
        key=lambda b: (
            0 if b["name"].lower() == "public" else 1,
            1 if b["pwdrequired"] else 0,
            -(b["timeupdated"] or 0),
            b["name"].lower(),
        )
    )
    return rows


def extract_branch_buildid_from_appinfo(
    app_node: dict[str, Any],
    branch: str,
    *,
    fallback_to_public: bool = True,
) -> str | None:
    """Extract depots.branches.<branch>.buildid from parsed appinfo dictionary."""
    depots = get_ci(app_node, "depots")
    branches = get_ci(depots, "branches")
    branch_info = get_ci(branches, branch)
    if not isinstance(branch_info, dict) and fallback_to_public and branch.lower() != "public":
        # Fallback if custom beta branch was removed upstream
        branch_info = get_ci(branches, "public")
    buildid = get_ci(branch_info, "buildid")
    if buildid is not None and str(buildid).strip().isdigit():
        return str(buildid).strip()
    return None


def extract_dlc_depots_from_appinfo(
    app_node: dict[str, Any],
    branch: str,
    platform: str,
    language: str | None = "english",
) -> dict[str, frozenset[str]]:
    """Extract {dlc_appid: frozenset(depot_ids)} matching target platform from parent appinfo."""
    depots = get_ci(app_node, "depots")
    if not isinstance(depots, dict):
        return {}

    target_os = platform.strip().lower()
    target_lang = None if language is None else language.strip().lower()
    if target_lang == "*":
        target_lang = None
    by_dlc: dict[str, set[str]] = {}
    for depot_key, depot_val in depots.items():
        depot_id = str(depot_key).strip()
        if not depot_id.isdigit() or not isinstance(depot_val, dict):
            continue
        dlc_id = str(get_ci(depot_val, "dlcappid", "") or "").strip()
        if not dlc_id.isdigit():
            continue

        cfg = get_ci(depot_val, "config")
        if isinstance(cfg, dict):
            oslist_raw = str(get_ci(cfg, "oslist", "") or "").strip().lower()
            if oslist_raw:
                os_tokens = {tok.strip() for tok in oslist_raw.split(",") if tok.strip()}
                if target_os not in os_tokens:
                    continue
            osarch = str(get_ci(cfg, "osarch", "") or "").strip()
            if osarch and osarch not in ("64", "32"):
                continue
            lang = str(get_ci(cfg, "language", "") or "").strip().lower()
            if target_lang and lang and lang != target_lang:
                continue
            if str(get_ci(cfg, "lowviolence", "") or "").strip() == "1":
                continue

        manifests = get_ci(depot_val, "manifests")
        if isinstance(manifests, dict):
            if not manifests:
                continue
            branch_manifest = get_ci(manifests, branch)
            if branch_manifest is None and branch.lower() != "public":
                branch_manifest = get_ci(manifests, "public")
            if branch_manifest is None:
                continue

        by_dlc.setdefault(dlc_id, set()).add(depot_id)

    return {dlc_id: frozenset(ids) for dlc_id, ids in by_dlc.items()}


def _parse_optional_nonneg_int(raw: Any) -> int | None:
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if cleaned.isdigit():
        return int(cleaned)
    return None


def extract_platform_depots_from_appinfo(
    app_node: dict[str, Any],
    platform: str,
) -> tuple[tuple[str, ...], tuple[str, ...], bool, dict[str, dict[str, Any]]]:
    """
    Extract `(baselanguages, platform_depot_languages, has_untagged_platform_depot, platform_depots)`
    from Steam appinfo for `platform`.
    """
    depots = get_ci(app_node, "depots")
    if not isinstance(depots, dict):
        return (), (), False, {}

    common = get_ci(app_node, "common")
    raw_base_langs = str(
        get_ci(depots, "baselanguages", "") or get_ci(common, "baselanguages", "") or ""
    ).strip()
    baselanguages: list[str] = []
    seen_base: set[str] = set()
    for part in raw_base_langs.split(","):
        cleaned = part.strip().lower()
        if cleaned and cleaned not in seen_base:
            seen_base.add(cleaned)
            baselanguages.append(cleaned)

    target_os = platform.strip().lower()
    platform_depots: dict[str, dict[str, Any]] = {}
    depot_langs: list[str] = []
    seen_depot_langs: set[str] = set()
    has_untagged = False

    for depot_key, depot_val in depots.items():
        depot_id = str(depot_key).strip()
        if not depot_id.isdigit() or not isinstance(depot_val, dict):
            continue

        cfg = get_ci(depot_val, "config")
        lang = ""
        if isinstance(cfg, dict):
            oslist_raw = str(get_ci(cfg, "oslist", "") or "").strip().lower()
            if oslist_raw:
                os_tokens = {tok.strip() for tok in oslist_raw.split(",") if tok.strip()}
                if target_os not in os_tokens:
                    continue
            osarch = str(get_ci(cfg, "osarch", "") or "").strip()
            if osarch and osarch not in ("64", "32"):
                continue
            if str(get_ci(cfg, "lowviolence", "") or "").strip() == "1":
                continue
            realm = str(get_ci(cfg, "realm", "") or "").strip().lower()
            if realm == "steamchina":
                continue
            lang = str(get_ci(cfg, "language", "") or "").strip().lower()

        manifests = get_ci(depot_val, "manifests")
        parsed_manifests: dict[str, dict[str, int]] = {}
        if isinstance(manifests, dict):
            for m_branch, m_val in manifests.items():
                if not isinstance(m_val, dict):
                    continue
                b_name = str(m_branch).strip().lower()
                if not b_name:
                    continue
                entry_meta: dict[str, int] = {}
                sz = _parse_optional_nonneg_int(get_ci(m_val, "size"))
                dl = _parse_optional_nonneg_int(get_ci(m_val, "download"))
                if sz is not None:
                    entry_meta["size"] = sz
                if dl is not None:
                    entry_meta["download"] = dl
                parsed_manifests[b_name] = entry_meta

        # Untagged depots without manifests (e.g. depotfromapp redist pointers) don't count as base content.
        if not parsed_manifests and not lang:
            continue

        dlc_id = str(get_ci(depot_val, "dlcappid", "") or "").strip()
        is_dlc_depot = dlc_id.isdigit()
        platform_depots[depot_id] = {
            "language": lang,
            "dlcappid": dlc_id if is_dlc_depot else "",
            "manifests": parsed_manifests,
        }
        if not is_dlc_depot:
            if lang:
                if lang not in seen_depot_langs:
                    seen_depot_langs.add(lang)
                    depot_langs.append(lang)
            elif parsed_manifests:
                has_untagged = True

    return tuple(baselanguages), tuple(depot_langs), has_untagged, platform_depots


def parse_remote_appinfo(
    appid: str,
    app_node: dict[str, Any],
    branch: str,
    platform: str,
    source: str,
    *,
    fallback_to_public: bool = True,
) -> RemoteAppInfo:
    """Parse buildid, DLC relationship, optionaldlc flag, branches, and platform depots from appinfo."""
    common = get_ci(app_node, "common")
    extended = get_ci(app_node, "extended")

    name = str(get_ci(common, "name", "") or "").strip()
    app_type = str(get_ci(common, "type", "") or "").strip()
    branches = tuple(extract_branches_from_appinfo(app_node))
    buildid = extract_branch_buildid_from_appinfo(
        app_node,
        branch,
        fallback_to_public=fallback_to_public,
    )

    dlcfor = str(get_ci(extended, "dlcforappid", "") or "").strip()
    common_parent = str(get_ci(common, "parent", "") or "").strip()
    parent_appid: str | None = None
    if dlcfor.isdigit() and dlcfor != appid:
        parent_appid = dlcfor
    elif (
        (app_type.lower() == "dlc" or (buildid is None and not branches))
        and common_parent.isdigit()
        and common_parent != appid
    ):
        parent_appid = common_parent

    is_optional_dlc = str(get_ci(extended, "optionaldlc", "") or "").strip() == "1"

    oslist_raw = str(get_ci(common, "oslist", "") or "").strip().lower()
    oslist = tuple(tok.strip() for tok in oslist_raw.split(",") if tok.strip())

    dlc_depots_by_dlc = extract_dlc_depots_from_appinfo(
        app_node, branch, platform, language=None
    )
    baselangs, depot_langs, has_untagged, platform_depots = extract_platform_depots_from_appinfo(
        app_node, platform
    )

    return RemoteAppInfo(
        appid=appid,
        name=name,
        app_type=app_type,
        buildid=buildid,
        parent_appid=parent_appid,
        is_optional_dlc=is_optional_dlc,
        oslist=oslist,
        dlc_depots_by_dlc=dlc_depots_by_dlc,
        source=source,
        branches=branches,
        baselanguages=baselangs,
        platform_depot_languages=depot_langs,
        has_untagged_platform_depot=has_untagged,
        platform_depots=platform_depots,
    )


def fetch_appinfo_via_steamcmd(
    steamcmd_bin: Path,
    apps: list[InstalledApp],
    steam_user: str,
    platform: str,
    timeout_sec: int = 300,
    fallback_to_public: bool = True,
) -> dict[str, RemoteAppInfo]:
    """Batch-query remote appinfo metadata (buildids, DLC info, depots) via SteamCMD."""
    if not apps:
        return {}

    _validate_runscript_arg(steam_user, "steam_user")
    _validate_runscript_arg(platform, "platform")

    safe_user = _validate_steam_user_token(steam_user)
    lines = [
        "@ShutdownOnFailedCommand 0",
        "@NoPromptForPassword 1",
        f"@sSteamCmdForcePlatformType {platform}",
        f"login {safe_user}",
        "app_info_update 1",
    ]
    # Request all app infos first, then print twice so async cold-cache fetches settle
    for app in apps:
        lines.append(f"app_info_request {app.appid}")
    for app in apps:
        lines.append(f"app_info_print {app.appid}")
    for app in apps:
        lines.append(f"app_info_print {app.appid}")
    lines.append("quit")

    ret, raw_output = run_steamcmd_pty(
        steamcmd_bin=steamcmd_bin,
        runscript_lines=lines,
        stream_output=False,
        timeout_sec=timeout_sec,
    )

    cleaned = strip_ansi(raw_output)
    del raw_output
    login_err = _detect_login_error(cleaned)
    if login_err:
        raise RuntimeError(
            f"SteamCMD login failed ({login_err}) for user '{steam_user}'. "
            f"Run `{steamcmd_bin} +login {steam_user}` interactively once on the NAS to cache credentials."
        )

    target_ids = {app.appid for app in apps}
    vdf_blocks = extract_app_vdf_blocks(cleaned, target_ids, already_stripped=True)
    snippet = cleaned.strip()[-600:]
    del cleaned

    results: dict[str, RemoteAppInfo] = {}
    branch_by_id = {app.appid: app.branch for app in apps}

    for appid in list(vdf_blocks.keys()):
        block_text = vdf_blocks.pop(appid)
        parsed = parse_vdf(block_text)
        del block_text
        app_node = get_ci(parsed, appid)
        if not isinstance(app_node, dict) or not app_node:
            continue
        info = parse_remote_appinfo(
            appid=appid,
            app_node=app_node,
            branch=branch_by_id[appid],
            platform=platform,
            source="steamcmd",
            fallback_to_public=fallback_to_public,
        )
        if info.buildid or info.is_dlc or info.name or info.app_type or info.branches:
            results[appid] = info

    if not results:
        raise RuntimeError(
            f"SteamCMD exited with code {ret} and returned no app info.\nOutput tail:\n{snippet}"
        )

    return results


def fetch_buildids_via_steamcmd(
    steamcmd_bin: Path,
    apps: list[InstalledApp],
    steam_user: str,
    platform: str,
    timeout_sec: int = 300,
) -> dict[str, str]:
    """Batch-query remote buildids for all apps in a single SteamCMD session."""
    if not apps:
        return {}
    infos = fetch_appinfo_via_steamcmd(
        steamcmd_bin=steamcmd_bin,
        apps=apps,
        steam_user=steam_user,
        platform=platform,
        timeout_sec=timeout_sec,
    )
    results = {appid: info.buildid for appid, info in infos.items() if info.buildid}
    if not results:
        raise RuntimeError("SteamCMD returned app info without any branch buildid.")
    return results


def fetch_appinfo_via_webapi(
    appid: str,
    branch: str,
    platform: str = "windows",
    timeout_sec: int = 15,
    fallback_to_public: bool = True,
) -> RemoteAppInfo | None:
    """Query api.steamcmd.net/v1/info/<appid> for full appinfo metadata."""
    url = f"https://api.steamcmd.net/v1/info/{appid}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "SteamLibrary-NAS-Updater/1.0",
            "Accept-Encoding": "gzip",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            try:
                raw_bytes = resp.read(_MAX_STEAM_API_RAW_BYTES + 1)
            except TypeError:
                raw_bytes = resp.read()
            if len(raw_bytes) > _MAX_STEAM_API_RAW_BYTES:
                return None
            headers = getattr(resp, "headers", None)
            enc = str(headers.get("Content-Encoding", "") if headers else "").lower()
            if enc == "gzip" or raw_bytes[:2] == b"\x1f\x8b":
                raw_bytes = _decompress_gzip_bounded(raw_bytes)
            payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except (
        urllib.error.URLError,
        http.client.HTTPException,
        TimeoutError,
        json.JSONDecodeError,
        OSError,
        EOFError,
        ValueError,
        zlib.error,
    ):
        return None

    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    app_node = data.get(str(appid))
    if not isinstance(app_node, dict):
        return None
    return parse_remote_appinfo(
        appid=str(appid),
        app_node=app_node,
        branch=branch,
        platform=platform,
        source="webapi",
        fallback_to_public=fallback_to_public,
    )


def fetch_buildid_via_webapi(appid: str, branch: str, timeout_sec: int = 15) -> str | None:
    """Query api.steamcmd.net/v1/info/<appid> for public/branch buildid."""
    info = fetch_appinfo_via_webapi(appid, branch, timeout_sec=timeout_sec)
    return info.buildid if info is not None else None


def _is_dlc_installed_in_manifest(app: InstalledApp, dlc: DlcInstallRequest) -> bool:
    """
    Verify whether `dlc` is actively installed/mounted in parent `app`'s manifest.
    Avoids false positives from pre-patched UserConfig before SteamCMD actually mounts/downloads.
    """
    if dlc.appid in app.disabled_dlcs:
        return False

    has_depot = (
        dlc.appid in app.installed_dlc_appids
        or bool(dlc.expected_depots and (dlc.expected_depots & app.installed_depots))
    )

    if dlc.is_optional_dlc:
        in_mounted = dlc.appid in app.mounted_optional_dlcs
        in_user = dlc.appid in app.user_optional_dlcs
        if not (in_mounted or in_user):
            return False
        if not in_mounted and not has_depot:
            return False

    if dlc.expected_depots:
        return has_depot

    if not dlc.is_optional_dlc:
        return dlc.appid in app.installed_dlc_appids

    return True


def _missing_requested_dlcs(
    app: InstalledApp,
    requested_dlcs: tuple[DlcInstallRequest, ...],
) -> list[DlcInstallRequest]:
    """Return requested DLCs not yet confirmed installed in `app`."""
    return [dlc for dlc in requested_dlcs if not _is_dlc_installed_in_manifest(app, dlc)]


def _query_remote_appinfos(
    apps: list[InstalledApp],
    check_method: str,
    steamcmd_bin: Path | None,
    steam_user: str,
    platform: str,
    label: str = "installed game(s)",
    fallback_to_public: bool = True,
    quiet: bool = False,
) -> dict[str, RemoteAppInfo]:
    """Query remote RemoteAppInfo for `apps` via SteamCMD and/or api.steamcmd.net."""
    info_map: dict[str, RemoteAppInfo] = {}
    if not apps:
        return info_map

    if check_method in ("auto", "steamcmd"):
        if steamcmd_bin is None:
            if check_method == "steamcmd":
                raise RuntimeError("SteamCMD binary is required for check_method=" + check_method)
            if not quiet:
                print(
                    "[WARN] SteamCMD binary not found; falling back to api.steamcmd.net for metadata lookup...",
                    file=sys.stderr,
                )
        else:
            if not quiet:
                print(f"[INFO] Querying Valve servers via SteamCMD for {len(apps)} {label}...")
            try:
                sc_infos = fetch_appinfo_via_steamcmd(
                    steamcmd_bin=steamcmd_bin,
                    apps=apps,
                    steam_user=steam_user,
                    platform=platform,
                    fallback_to_public=fallback_to_public,
                )
                info_map.update(sc_infos)
            except (RuntimeError, TimeoutError) as exc:
                if check_method == "steamcmd":
                    raise
                if not quiet:
                    print(
                        f"[WARN] SteamCMD check failed ({exc}); falling back to api.steamcmd.net...",
                        file=sys.stderr,
                    )

    if check_method in ("auto", "webapi"):
        missing = [a for a in apps if a.appid not in info_map]
        if missing:
            if not quiet:
                if check_method == "auto":
                    print(
                        f"[INFO] Falling back to api.steamcmd.net for {len(missing)} app(s) "
                        "not yet in SteamCMD cache..."
                    )
                else:
                    print(f"[INFO] Querying api.steamcmd.net for {len(missing)} {label}...")
            for idx, app in enumerate(missing):
                if idx > 0:
                    time.sleep(0.2)  # Polite pacing
                info = fetch_appinfo_via_webapi(
                    app.appid,
                    app.branch,
                    platform=platform,
                    fallback_to_public=fallback_to_public,
                )
                if info is not None:
                    info_map[app.appid] = info

    return info_map


_ORIG_FETCH_BUILDID_VIA_WEBAPI = fetch_buildid_via_webapi


def _validate_steam_language(lang: str | None) -> str:
    """Validate and normalize an explicit SteamCMD depot language code."""
    cleaned = (lang or "").strip().lower()
    if not cleaned or cleaned in ("auto", "default", "none"):
        return ""
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", cleaned):
        raise ValueError(
            f"Invalid Steam language {lang!r}: expected letters/digits/'-'/'_' (e.g. english, japanese, tchinese)."
        )
    return cleaned


def _resolve_target_language(
    app: InstalledApp,
    info: RemoteAppInfo | None,
) -> str:
    """
    Determine the Steam `-language` / `UserConfig.language` to target for `app`.

    Returns "" unless the user requested a language, all platform depots require
    a language tag (e.g. AppID 4125930), or a broken 0-byte manifest needs a
    depot language selected from appinfo.
    """
    available = info.available_languages() if info is not None else ()
    available_by_lower = {lang.lower(): lang.lower() for lang in available}

    explicit = _validate_steam_language(app.explicit_language)
    if explicit:
        if available and explicit not in available_by_lower:
            if info is not None and info.requires_language:
                raise RuntimeError(
                    f"Steam language '{explicit}' is not available for AppID {app.appid} ({app.name}). "
                    f"Available languages: {', '.join(available)}."
                )
            print(
                f"[WARN] Language '{explicit}' for AppID {app.appid} is not listed in depot metadata "
                f"({', '.join(available)}); passing '-language {explicit}' to SteamCMD anyway.",
                file=sys.stderr,
            )
            return explicit
        return available_by_lower.get(explicit, explicit)

    if info is None:
        return ""

    missing_content_manifest = (
        app.manifest_path.is_file()
        and not app.installed_depots
        and app.size_on_disk == 0
        and (app.has_explicit_zero_size or info.has_any_platform_depot_bytes(app.branch))
    )
    if not info.requires_language and not missing_content_manifest:
        return ""

    if not available:
        return app.language.strip().lower() if app.language else ""

    existing_lang = app.language.strip().lower()
    if existing_lang and existing_lang in available_by_lower:
        return available_by_lower[existing_lang]
    installed_langs = _installed_base_depot_languages(info, app.installed_depots)
    for installed_lang in installed_langs:
        if installed_lang in available_by_lower:
            return available_by_lower[installed_lang]
    if "english" in available_by_lower:
        return available_by_lower["english"]
    return available[0].lower()


def _installdir_has_files(steamapps_dir: Path, app: InstalledApp) -> bool:
    """
    Return True if `common/<installdir>` exists and contains at least one file.

    Uses an iterative `os.scandir` search that short-circuits on the very first
    regular file or symlink entry rather than `os.walk` (which reads all 1M+
    directory entries up front before yielding on games like Punishing: Gray Raven).
    """
    if not app.installdir:
        return False
    common_dir = _find_child_ci(steamapps_dir, "common") or (steamapps_dir / "common")
    if not common_dir.is_dir():
        return False
    game_dir = _find_child_ci(common_dir, app.installdir)
    if game_dir is None or not game_dir.is_dir():
        return False
    stack = [str(game_dir)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_symlink() or entry.is_file(follow_symlinks=False):
                            return True
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                    except OSError:
                        continue
        except OSError:
            continue
    return False


def _sync_filesystem(target: Path) -> None:
    """
    Flush dirty pages for the filesystem containing `target` (`os.syncfs` on Linux)
    rather than stalling every block device on the host with global `os.sync()`.
    """
    syncfs = getattr(os, "syncfs", None)
    if callable(syncfs):
        fd = -1
        probe = target if target.exists() else target.parent
        try:
            fd = os.open(str(probe), os.O_RDONLY)
            syncfs(fd)
            return
        except OSError:
            pass
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
    if hasattr(os, "sync"):
        os.sync()


def _app_expects_downloaded_content(
    app: InstalledApp,
    info: RemoteAppInfo | None,
) -> bool:
    """Return True if `app` is expected to install real depots/files (not an empty redist stub)."""
    if app.appid in SHARED_REDIST_APPIDS:
        return False
    if info is not None and info.has_any_platform_depot_bytes(app.branch):
        return True
    return app.has_explicit_zero_size


def _validate_and_normalize_requested_branch(
    app: InstalledApp,
    info: RemoteAppInfo | None,
) -> None:
    """Validate an explicitly targeted non-public branch against appinfo branches if known."""
    if not app.branch or app.branch.lower() == "public":
        app.branch = "public"
        return
    if info is None or not info.branches:
        return
    matched = next(
        (b for b in info.branches if b["name"].lower() == app.branch.lower()),
        None,
    )
    if matched is None:
        if app.beta_password:
            print(
                f"[WARN] Branch '{app.branch}' for AppID {app.appid} is not listed in appinfo; "
                "attempting SteamCMD with provided beta password...",
                file=sys.stderr,
            )
            return
        avail = ", ".join(b["name"] for b in info.branches)
        raise RuntimeError(
            f"Steam branch '{app.branch}' was not found for AppID {app.appid} ({app.name}). "
            f"Available branches: {avail}. Pass --beta-password if this is a private unlisted branch."
        )
    app.branch = matched["name"]
    if matched.get("pwdrequired") and not app.beta_password:
        print(
            f"[WARN] Branch '{app.branch}' for AppID {app.appid} ({app.name}) requires a beta password "
            "(pass --beta-password if not already cached in SteamCMD).",
            file=sys.stderr,
        )


def resolve_install_targets(
    steamapps_dir: Path,
    install_ids: set[str],
    default_branch: str,
    check_method: str,
    steamcmd_bin: Path | None,
    steam_user: str,
    platform: str,
    exclude_appids: set[str] | None = None,
    *,
    explicit_branch: bool = False,
    beta_password: str = "",
    language: str | None = None,
) -> tuple[list[InstalledApp], dict[str, tuple[DlcInstallRequest, ...]], dict[str, RemoteAppInfo]]:
    """
    Resolve `--install` AppIDs, transparently mapping Steam DLCs (including `optionaldlc`
    such as Dota 2 Vulkan Support 476580) onto their parent app (e.g. 570).
    """
    cleaned_branch = (default_branch or "public").strip() or "public"
    apply_branch_override = bool(explicit_branch or cleaned_branch.lower() != "public")
    cleaned_language = _validate_steam_language(language)

    existing = scan_installed_apps(
        steamapps_dir=steamapps_dir,
        include_appids=install_ids,
        exclude_appids=exclude_appids,
    )
    existing_by_id = {app.appid: app for app in existing}

    initial_apps: list[InstalledApp] = []
    branch_targeted_ids: set[str] = set()
    for aid in sorted(install_ids, key=int):
        if exclude_appids and aid in exclude_appids:
            continue
        if aid in existing_by_id:
            app = existing_by_id[aid]
            if apply_branch_override:
                app.branch = cleaned_branch
                branch_targeted_ids.add(aid)
            if beta_password:
                app.beta_password = beta_password
            if cleaned_language:
                app.explicit_language = cleaned_language
            initial_apps.append(app)
        else:
            branch_targeted_ids.add(aid)
            initial_apps.append(
                InstalledApp(
                    appid=aid,
                    name=f"App {aid}",
                    installdir="",
                    local_buildid="0",
                    state_flags="0",
                    branch=cleaned_branch,
                    manifest_path=steamapps_dir / f"appmanifest_{aid}.acf",
                    had_platform_override=False,
                    installed_branch=None,
                    beta_password=beta_password,
                    explicit_language=cleaned_language,
                )
            )

    if not initial_apps:
        return [], {}, {}

    info_map = _query_remote_appinfos(
        apps=initial_apps,
        check_method=check_method,
        steamcmd_bin=steamcmd_bin,
        steam_user=steam_user,
        platform=platform,
        label="requested app(s)",
        fallback_to_public=not apply_branch_override,
    )

    resolved_by_id: dict[str, InstalledApp] = {}
    dlc_infos_by_parent: dict[str, list[RemoteAppInfo]] = {}

    for app in initial_apps:
        info = info_map.get(app.appid)
        if info is not None and info.is_dlc:
            if not info.parent_appid:
                dlc_label = info.name or f"AppID {app.appid}"
                raise RuntimeError(
                    f"AppID {app.appid} ({dlc_label}) is a Steam DLC, but its parent AppID "
                    "could not be determined from Steam metadata."
                )
            dlc_kind = "an optional DLC" if info.is_optional_dlc else "a DLC"
            dlc_label = info.name or f"DLC {app.appid}"
            print(
                f"[INFO] AppID {app.appid} ({dlc_label}) is {dlc_kind} for parent AppID "
                f"{info.parent_appid}; installing via parent app {info.parent_appid}."
            )
            dlc_infos_by_parent.setdefault(info.parent_appid, []).append(info)
        else:
            if info is not None and info.name and app.name == f"App {app.appid}":
                app.name = info.name
            if app.appid in branch_targeted_ids:
                _validate_and_normalize_requested_branch(app, info)
            resolved_by_id[app.appid] = app

    # Ensure every parent app referenced by a DLC is loaded (or queued for fresh install)
    missing_parent_apps: list[InstalledApp] = []
    for parent_id in sorted(dlc_infos_by_parent.keys(), key=int):
        if parent_id not in resolved_by_id:
            found_parents = scan_installed_apps(
                steamapps_dir=steamapps_dir,
                include_appids={parent_id},
            )
            if found_parents:
                parent_app = found_parents[0]
                if apply_branch_override and parent_id in install_ids:
                    parent_app.branch = cleaned_branch
                    branch_targeted_ids.add(parent_id)
                if beta_password:
                    parent_app.beta_password = beta_password
                if cleaned_language and parent_id in install_ids:
                    parent_app.explicit_language = cleaned_language
                resolved_by_id[parent_id] = parent_app
            else:
                branch_targeted_ids.add(parent_id)
                resolved_by_id[parent_id] = InstalledApp(
                    appid=parent_id,
                    name=f"App {parent_id}",
                    installdir="",
                    local_buildid="0",
                    state_flags="0",
                    branch=cleaned_branch,
                    manifest_path=steamapps_dir / f"appmanifest_{parent_id}.acf",
                    had_platform_override=False,
                    installed_branch=None,
                    beta_password=beta_password,
                    explicit_language=cleaned_language if parent_id in install_ids else "",
                )
        if parent_id not in info_map:
            missing_parent_apps.append(resolved_by_id[parent_id])

    if missing_parent_apps:
        parent_infos = _query_remote_appinfos(
            apps=missing_parent_apps,
            check_method=check_method,
            steamcmd_bin=steamcmd_bin,
            steam_user=steam_user,
            platform=platform,
            label="parent app(s)",
            fallback_to_public=not apply_branch_override,
        )
        info_map.update(parent_infos)

    requested_dlcs_by_parent: dict[str, tuple[DlcInstallRequest, ...]] = {}
    for parent_id, dlc_infos in dlc_infos_by_parent.items():
        parent_app = resolved_by_id[parent_id]
        parent_info = info_map.get(parent_id)
        if parent_info is not None and parent_info.name and parent_app.name == f"App {parent_id}":
            parent_app.name = parent_info.name
        if parent_id in branch_targeted_ids:
            _validate_and_normalize_requested_branch(parent_app, parent_info)
        if not parent_app.manifest_path.is_file():
            print(
                f"[INFO] Parent AppID {parent_id} ({parent_app.name}) is not installed yet; "
                "it will be installed along with its requested DLC(s)."
            )

        requests: list[DlcInstallRequest] = []
        for dlc_info in sorted(dlc_infos, key=lambda d: int(d.appid)):
            expected_depots = (
                parent_info.dlc_depots_by_dlc.get(dlc_info.appid, frozenset())
                if parent_info is not None
                else frozenset()
            )
            if dlc_info.oslist and platform.lower() not in dlc_info.oslist:
                os_str = ",".join(dlc_info.oslist)
                dlc_label = dlc_info.name or f"DLC {dlc_info.appid}"
                if not expected_depots:
                    raise RuntimeError(
                        f"DLC {dlc_info.appid} ({dlc_label}) declares oslist={os_str}, "
                        f"which does not support target platform '{platform}'. "
                        f"Pass --platform {dlc_info.oslist[0]} if intended."
                    )
                print(
                    f"[WARN] DLC {dlc_info.appid} ({dlc_label}) declares oslist={os_str}, "
                    f"which does not list '{platform}', but matching depot(s) exist; proceeding...",
                    file=sys.stderr,
                )
            requests.append(
                DlcInstallRequest(
                    appid=dlc_info.appid,
                    name=dlc_info.name or f"DLC {dlc_info.appid}",
                    parent_appid=parent_id,
                    is_optional_dlc=dlc_info.is_optional_dlc,
                    expected_depots=expected_depots,
                    oslist=dlc_info.oslist,
                )
            )
        requested_dlcs_by_parent[parent_id] = tuple(requests)

    resolved_apps = sorted(resolved_by_id.values(), key=lambda a: int(a.appid))
    return resolved_apps, requested_dlcs_by_parent, info_map


def evaluate_updates(
    apps: list[InstalledApp],
    check_method: str,
    steamcmd_bin: Path | None,
    steam_user: str,
    platform: str,
    prefetched_info: dict[str, RemoteAppInfo] | None = None,
    requested_dlcs_by_parent: dict[str, tuple[DlcInstallRequest, ...]] | None = None,
) -> list[CheckResult]:
    """Compare all installed apps (and any requested DLCs) against remote Steam state."""
    remote_map: dict[str, tuple[str, str]] = {}
    info_map: dict[str, RemoteAppInfo] = dict(prefetched_info or {})
    already_checked_ids: set[str] = set()

    if prefetched_info:
        for app in apps:
            info = prefetched_info.get(app.appid)
            if info is not None:
                already_checked_ids.add(app.appid)
                if info.buildid:
                    remote_map[app.appid] = (info.buildid, info.source or "steamcmd")

    unfetched = [
        a for a in apps if a.appid not in remote_map and a.appid not in already_checked_ids
    ]

    if unfetched and check_method in ("auto", "steamcmd"):
        if steamcmd_bin is None:
            if check_method == "steamcmd":
                raise RuntimeError("SteamCMD binary is required for check_method=" + check_method)
            print(
                "[WARN] SteamCMD binary not found; falling back to api.steamcmd.net for version check...",
                file=sys.stderr,
            )
        else:
            print(f"[INFO] Querying Valve servers via SteamCMD for {len(unfetched)} installed game(s)...")
            try:
                sc_infos = fetch_appinfo_via_steamcmd(
                    steamcmd_bin=steamcmd_bin,
                    apps=unfetched,
                    steam_user=steam_user,
                    platform=platform,
                    fallback_to_public=False,
                )
                for appid, info in sc_infos.items():
                    info_map[appid] = info
                    if info.buildid:
                        remote_map[appid] = (info.buildid, "steamcmd")
            except (RuntimeError, TimeoutError) as exc:
                if check_method == "steamcmd":
                    raise
                print(
                    f"[WARN] SteamCMD check failed ({exc}); falling back to api.steamcmd.net...",
                    file=sys.stderr,
                )

    if check_method in ("auto", "webapi"):
        missing = [
            a for a in apps if a.appid not in remote_map and a.appid not in already_checked_ids
        ]
        if missing:
            if check_method == "auto":
                print(
                    f"[INFO] Falling back to api.steamcmd.net for {len(missing)} app(s) "
                    "not yet in SteamCMD cache..."
                )
            else:
                print(f"[INFO] Querying api.steamcmd.net for {len(missing)} installed game(s)...")
            for idx, app in enumerate(missing):
                if idx > 0:
                    time.sleep(0.2)  # Polite pacing
                if fetch_buildid_via_webapi is _ORIG_FETCH_BUILDID_VIA_WEBAPI:
                    info = fetch_appinfo_via_webapi(
                        app.appid, app.branch, platform=platform, fallback_to_public=False
                    )
                    if info is not None:
                        info_map[app.appid] = info
                        if info.buildid:
                            remote_map[app.appid] = (info.buildid, "webapi")
                else:
                    bid = fetch_buildid_via_webapi(app.appid, app.branch)
                    if bid:
                        remote_map[app.appid] = (bid, "webapi")

    results: list[CheckResult] = []
    for app in apps:
        info = info_map.get(app.appid)
        remote_entry = remote_map.get(app.appid)
        remote_bid = remote_entry[0] if remote_entry else None
        if remote_entry:
            source = remote_entry[1]
        elif info is not None:
            source = info.source or "unavailable"
        else:
            source = "unavailable"
        req_dlcs = (requested_dlcs_by_parent or {}).get(app.appid, ())
        missing_dlcs = _missing_requested_dlcs(app, req_dlcs) if req_dlcs else []
        target_language = _resolve_target_language(app, info)
        if target_language:
            app.target_language = target_language
        expected_content = _app_expects_downloaded_content(app, info)
        had_manifest_before = app.manifest_path.is_file()
        steamapps_dir = app.manifest_path.parent
        missing_installed_content = (
            had_manifest_before
            and is_clean_installed_state(app.state_flags)
            and expected_content
            and not app.installed_depots
            and app.size_on_disk == 0
            and not _installdir_has_files(steamapps_dir, app)
        )
        language_changed = bool(
            app.explicit_language
            and target_language
            and app.language.lower() != target_language.lower()
        )
        branch_changed = (
            app.installed_branch is not None
            and app.installed_branch.lower() != app.branch.lower()
        )

        # EAppState bitmask: 4 (FullyInstalled) or 68 (SharedOnly | FullyInstalled)
        if not is_clean_installed_state(app.state_flags):
            needs_update = True
            reason = f"StateFlags={app.state_flags} (incomplete/pending update)"
            if branch_changed:
                reason = f"switch branch {app.installed_branch} -> {app.branch}; {reason}"
        elif missing_installed_content:
            needs_update = True
            reason = "no content downloaded (SizeOnDisk=0 / 0 depots)"
            if branch_changed:
                reason = f"switch branch {app.installed_branch} -> {app.branch}; {reason}"
        elif branch_changed:
            needs_update = True
            if remote_bid is not None and app.local_buildid != remote_bid:
                reason = (
                    f"switch branch {app.installed_branch} -> {app.branch} "
                    f"(buildid {app.local_buildid} -> {remote_bid})"
                )
            else:
                reason = f"switch branch {app.installed_branch} -> {app.branch}"
        elif language_changed:
            needs_update = True
            reason = f"switch language {app.language or 'unset'} -> {target_language}"
        elif remote_bid is None:
            needs_update = False
            reason = "Remote buildid unavailable (skipped)"
        elif app.local_buildid != remote_bid:
            needs_update = True
            reason = f"buildid {app.local_buildid} -> {remote_bid}"
        else:
            needs_update = False
            reason = "Up-to-date"

        if missing_dlcs:
            dlc_desc = ", ".join(
                f"{d.appid} ({d.name})" if d.name and d.name != f"DLC {d.appid}" else d.appid
                for d in missing_dlcs
            )
            if needs_update:
                reason = f"{reason} + install DLC {dlc_desc}"
            else:
                needs_update = True
                reason = f"install DLC {dlc_desc}"
        elif req_dlcs and not needs_update:
            dlc_ids_str = ", ".join(d.appid for d in req_dlcs)
            reason = f"{reason} (DLC {dlc_ids_str} already installed)"

        results.append(
            CheckResult(
                app=app,
                remote_buildid=remote_bid,
                source=source,
                needs_update=needs_update,
                reason=reason,
                requested_dlcs=req_dlcs,
                expected_content=expected_content,
                had_manifest_before=had_manifest_before,
                remote_info=info,
            )
        )

    return results


# ---------------------------------------------------------------------------
# In-Place SteamLibrary Update & Windows Manifest Preservation
# ---------------------------------------------------------------------------


def link_steamcmd_steamapps(steamcmd_root: Path, target_steamapps: Path) -> Path | None:
    """
    Point `<steamcmd_root>/steamapps` to `<SteamLibrary>/steamapps` via symlink on the Linux FS.
    This makes SteamCMD update `<SteamLibrary>/steamapps/appmanifest_*.acf` and
    `<SteamLibrary>/steamapps/common/<installdir>` directly in place without creating
    nested folders (unlike `+force_install_dir`) and without creating symlinks on NTFS.
    Returns any backup directory path created if an existing local `steamapps` dir was moved aside.
    """
    steamcmd_root.mkdir(parents=True, exist_ok=True)
    link_path = steamcmd_root / "steamapps"
    resolved_target = target_steamapps.resolve()
    backup_path: Path | None = None

    if link_path.is_symlink():
        current_target = Path(os.readlink(link_path))
        if not current_target.is_absolute():
            current_target = (link_path.parent / current_target).resolve()
        else:
            current_target = current_target.resolve()
        if current_target == resolved_target:
            return None
        link_path.unlink()
    elif link_path.exists():
        if link_path.resolve() == resolved_target:
            return None
        ts = int(time.time())
        backup_path = steamcmd_root / f"steamapps.bak.{ts}"
        suffix = 1
        while backup_path.exists():
            backup_path = steamcmd_root / f"steamapps.bak.{ts}.{suffix}"
            suffix += 1
        print(f"[INFO] Backing up existing {link_path} -> {backup_path}")
        shutil.move(str(link_path), str(backup_path))

    os.symlink(str(resolved_target), str(link_path))
    print(f"[INFO] Linked {link_path} -> {resolved_target}")
    return backup_path


def unlink_steamcmd_steamapps(
    steamcmd_root: Path,
    target_steamapps: Path,
    backup_path: Path | None = None,
) -> None:
    """
    Remove the temporary `<steamcmd_root>/steamapps` symlink (and restore any moved
    local `steamapps` directory) so unmounting `/mnt/game_master` never leaves a
    dangling symlink inside `~/.local/share/Steam`.
    """
    link_path = steamcmd_root / "steamapps"
    if not link_path.is_symlink():
        return
    try:
        raw_target = Path(os.readlink(link_path))
        resolved_link = (
            (link_path.parent / raw_target).resolve()
            if not raw_target.is_absolute()
            else raw_target.resolve()
        )
        if resolved_link != target_steamapps.resolve():
            return
    except OSError:
        pass

    try:
        link_path.unlink()
        if backup_path is not None and backup_path.exists() and not link_path.exists():
            shutil.move(str(backup_path), str(link_path))
    except OSError:
        pass


class DownloadStaging:
    """
    Redirect SteamCMD's per-app staging directories (`steamapps/downloading` and
    `steamapps/temp`) to a fast, case-sensitive filesystem while the SteamLibrary
    itself stays on NTFS.

    SteamCMD commits a finished download by moving files from
    `downloading/<appid>` into `steamapps/common/<installdir>`.  Pointing the
    staging directories at a symlink on another filesystem still works: Steam
    copies across filesystems during the commit instead of relying on a
    same-filesystem rename (verified with a real SteamCMD install).
    """

    MANAGED_NAMES = ("downloading", "temp")

    def __init__(self, steamapps_dir: Path, staging_root: Path | None) -> None:
        self.steamapps_dir = steamapps_dir
        self.staging_root = staging_root
        self._links: dict[str, tuple[Path, Path]] = {}
        self._prepared = False

    @property
    def enabled(self) -> bool:
        return self.staging_root is not None

    def prepare(self) -> None:
        """Create the staging tree and point `downloading`/`temp` at it.

        Existing (partial) Steam data on the NTFS volume is migrated into the
        staging directory first so the download can resume instead of restarting.
        """
        if self.staging_root is None:
            return

        root = self.staging_root.expanduser().resolve()
        self.staging_root = root
        steamapps_resolved = self.steamapps_dir.resolve()
        if root == steamapps_resolved or steamapps_resolved in root.parents:
            raise RuntimeError(
                f"{DOWNLOAD_STAGING_ENV} must be outside the SteamLibrary: {root}"
            )

        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RuntimeError(f"Cannot create download staging directory {root}: {exc}") from exc

        probe = root / f".steam-staging-probe-{os.getpid()}"
        try:
            probe.touch()
            probe.unlink()
        except OSError as exc:
            raise RuntimeError(f"Download staging directory is not writable: {root}: {exc}") from exc

        try:
            same_device = os.stat(root).st_dev == os.stat(steamapps_resolved).st_dev
            usage = shutil.disk_usage(root)
        except OSError:
            same_device = False
            usage = None
        if usage is not None:
            print(
                f"[INFO] Steam download staging: {root} "
                f"({usage.free / (1024 ** 3):.1f} GiB free)"
            )
        if same_device:
            print(
                f"[WARN] {DOWNLOAD_STAGING_ENV} is on the same filesystem as the "
                "SteamLibrary; this will not avoid NTFS directory scans.",
                file=sys.stderr,
            )

        for name in self.MANAGED_NAMES:
            link_path = self.steamapps_dir / name
            existing_path = _find_child_ci(self.steamapps_dir, name)
            target = root / name
            try:
                target.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise RuntimeError(f"Cannot create staging directory {target}: {exc}") from exc

            if existing_path is not None and existing_path.is_symlink():
                current = self._link_target(existing_path)
                if current != target:
                    raise RuntimeError(
                        f"Refusing to replace existing symlink {existing_path} -> {current}; "
                        f"expected {target}. Remove it manually or update {DOWNLOAD_STAGING_ENV}."
                    )
                link_path = existing_path
            elif existing_path is not None and existing_path.is_dir():
                moved = self._migrate_existing(existing_path, target)
                if moved:
                    print(
                        f"[INFO] Migrated {moved} existing staging entr"
                        f"{'y' if moved == 1 else 'ies'}: {existing_path} -> {target}"
                    )
                existing_path.rmdir()
                os.symlink(str(target), str(link_path))
                print(f"[INFO] Linked {link_path} -> {target}")
            elif existing_path is not None:
                raise RuntimeError(f"Refusing to replace non-directory download path: {existing_path}")
            else:
                os.symlink(str(target), str(link_path))
                print(f"[INFO] Linked {link_path} -> {target}")

            self._links[name] = (link_path, target)
            self._prepared = True

    @staticmethod
    def _link_target(link_path: Path) -> Path:
        raw = Path(os.readlink(link_path))
        return (link_path.parent / raw).resolve() if not raw.is_absolute() else raw.resolve()

    @staticmethod
    def _copy_file_pagecache_friendly(src: str, dst: str) -> str:
        """Cross-FS copy helper that evicts large files from Linux page cache via POSIX_FADV_DONTNEED."""
        buf_size = 4 * 1024 * 1024
        dontneed_min = 4 * 1024 * 1024
        fadvise = getattr(os, "posix_fadvise", None)
        fadv_seq = getattr(os, "POSIX_FADV_SEQUENTIAL", None)
        fadv_dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
        copied = 0
        with open(src, "rb") as f_src, open(dst, "wb") as f_dst:
            if callable(fadvise) and fadv_seq is not None:
                try:
                    fadvise(f_src.fileno(), 0, 0, fadv_seq)
                except OSError:
                    pass
            while True:
                chunk = f_src.read(buf_size)
                if not chunk:
                    break
                f_dst.write(chunk)
                copied += len(chunk)
            f_dst.flush()
            if callable(fadvise) and fadv_dontneed is not None and copied >= dontneed_min:
                try:
                    fadvise(f_src.fileno(), 0, 0, fadv_dontneed)
                except OSError:
                    pass
                try:
                    os.fsync(f_dst.fileno())
                    fadvise(f_dst.fileno(), 0, 0, fadv_dontneed)
                except OSError:
                    pass
        try:
            shutil.copystat(src, dst, follow_symlinks=False)
        except OSError:
            pass
        return dst

    @classmethod
    def _migrate_existing(cls, source: Path, target: Path) -> int:
        entries = list(source.iterdir())
        for entry in entries:
            dest = target / entry.name
            if dest.exists() or dest.is_symlink():
                raise RuntimeError(
                    f"Cannot migrate {entry} to {dest}: destination already exists. "
                    "Clean the staging directory and retry."
                )
        moved: list[tuple[Path, Path]] = []
        try:
            for entry in entries:
                dest = target / entry.name
                shutil.move(str(entry), str(dest), copy_function=cls._copy_file_pagecache_friendly)
                moved.append((entry, dest))
        except BaseException:
            for entry, dest in reversed(moved):
                try:
                    if dest.exists() or dest.is_symlink():
                        shutil.move(
                            str(dest),
                            str(entry),
                            copy_function=cls._copy_file_pagecache_friendly,
                        )
                except OSError:
                    pass
            raise
        return len(moved)

    def finalize(self, *, success: bool, appids: Iterable[str] = ()) -> None:
        """Detach the staging links after a run, deleting data only when it is safe.

        Staged data is kept on the fast filesystem after a failure so the next run
        can resume. The symlinks themselves are always removed and empty real
        `downloading`/`temp` directories are restored, so a Windows clone never
        sees Linux-only links inside the NTFS library.
        """
        if not self._prepared or self.staging_root is None:
            return

        cleaned_ids = {str(appid).strip() for appid in appids if str(appid).strip().isdigit()}
        patch_re = (
            re.compile(
                rf"^state_(?:{'|'.join(re.escape(aid) for aid in sorted(cleaned_ids))})_.*\.patch$",
                re.IGNORECASE,
            )
            if cleaned_ids
            else None
        )

        leftovers = False
        for name in self.MANAGED_NAMES:
            link_info = self._links.get(name)
            if link_info is None:
                continue
            link_path, target = link_info

            # After a fully successful run, drop any residual artifacts for the
            # apps that completed. Anything left belongs to another app (for
            # example a partial download from an earlier failed run).
            if target.is_dir():
                for appid in cleaned_ids:
                    app_entry = target / appid
                    if app_entry.is_symlink():
                        try:
                            app_entry.unlink()
                        except OSError:
                            pass
                    elif app_entry.is_dir():
                        shutil.rmtree(app_entry, ignore_errors=True)
                    elif app_entry.is_file():
                        try:
                            app_entry.unlink()
                        except OSError:
                            pass
                if patch_re is not None:
                    for child in list(target.iterdir()):
                        if child.is_file() and patch_re.match(child.name):
                            try:
                                child.unlink()
                            except OSError:
                                pass

            try:
                non_empty = target.is_dir() and any(target.iterdir())
            except OSError as exc:
                print(
                    f"[WARN] Could not inspect {target} ({exc}); keeping its data.",
                    file=sys.stderr,
                )
                non_empty = True
            if non_empty:
                leftovers = True
            else:
                shutil.rmtree(target, ignore_errors=True)

            if link_path.is_symlink():
                try:
                    current = self._link_target(link_path)
                except OSError:
                    current = None
                if current != target:
                    print(
                        f"[WARN] Leaving {link_path}: it no longer points at {target}.",
                        file=sys.stderr,
                    )
                    continue
                try:
                    link_path.unlink()
                except OSError as exc:
                    print(f"[WARN] Could not remove {link_path}: {exc}", file=sys.stderr)
                    continue
            existing_after = _find_child_ci(self.steamapps_dir, name)
            if existing_after is not None and not existing_after.is_dir():
                print(
                    f"[WARN] Leaving {existing_after}: it is no longer a directory.",
                    file=sys.stderr,
                )
                continue

            if existing_after is None:
                try:
                    link_path.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    print(
                        f"[WARN] Could not recreate {link_path}: {exc}",
                        file=sys.stderr,
                    )

        if not leftovers:
            try:
                self.staging_root.rmdir()
            except OSError:
                pass
            print(f"[INFO] Removed Steam download staging data from {self.staging_root}")
        else:
            print(
                f"[INFO] Kept staged download data in {self.staging_root} so the next "
                "run can resume; it is removed after a successful run."
            )
        self._prepared = False


def snapshot_optional_file(path: Path) -> bytes | None:
    """Read file bytes if it exists so it can be restored after SteamCMD runs."""
    if path.is_file():
        return path.read_bytes()
    return None


def restore_optional_file(path: Path, original_bytes: bytes | None) -> None:
    """Restore original file bytes, or remove a newly created Linux file if none existed."""
    if path.is_symlink():
        return
    if original_bytes is not None:
        _atomic_write_bytes_secure(path, original_bytes)
    elif path.is_file():
        path.unlink()


def strip_injected_platform_override(acf_path: Path) -> None:
    """
    Remove `platform_override_dest` / `platform_override_source` lines injected by Linux
    SteamCMD so Windows Steam clients on the cloned LUNs see a clean Windows manifest.
    """
    if acf_path.is_symlink() or not acf_path.is_file():
        return
    raw = acf_path.read_bytes().decode("utf-8", errors="replace")
    cleaned = PLATFORM_OVERRIDE_LINE_RE.sub("", raw)
    if cleaned != raw:
        _atomic_write_bytes_secure(acf_path, cleaned.encode("utf-8"))


def _find_vdf_section_braces(
    text: str,
    section_name: str,
    expected_depth: int,
) -> tuple[int, int] | None:
    """
    Locate (open_brace_idx, close_brace_idx) for a VDF section block named `section_name`
    at `expected_depth` (0 for `"AppState"`, 1 for `"UserConfig"`). Quote- and comment-aware.
    """
    target = section_name.lower()
    n = len(text)
    i = 0
    depth = 0
    pending_key: str | None = None
    pending_depth = -1

    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            if nl == -1:
                break
            i = nl + 1
            continue
        if ch == '"':
            i += 1
            buf: list[str] = []
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    buf.append(text[i + 1])
                    i += 2
                    continue
                if c == '"':
                    i += 1
                    break
                buf.append(c)
                i += 1
            tok = "".join(buf)
            if pending_key is None:
                pending_key = tok
                pending_depth = depth
            else:
                pending_key = None
            continue
        if ch == "{":
            if (
                pending_key is not None
                and pending_depth == expected_depth
                and pending_key.lower() == target
            ):
                open_idx = i
                sub_depth = 0
                in_q = False
                j = open_idx
                while j < n:
                    cj = text[j]
                    if in_q:
                        if cj == "\\" and j + 1 < n:
                            j += 2
                            continue
                        if cj == '"':
                            in_q = False
                    else:
                        if cj == "/" and j + 1 < n and text[j + 1] == "/":
                            nl = text.find("\n", j + 2)
                            if nl == -1:
                                j = n
                                break
                            j = nl + 1
                            continue
                        if cj == '"':
                            in_q = True
                        elif cj == "{":
                            sub_depth += 1
                        elif cj == "}":
                            sub_depth -= 1
                            if sub_depth == 0:
                                return open_idx, j
                    j += 1
                return None
            pending_key = None
            depth += 1
            i += 1
            continue
        if ch == "}":
            pending_key = None
            depth = max(0, depth - 1)
            i += 1
            continue

        start = i
        while i < n and text[i] not in ' \t\r\n{}"':
            if text[i] == "/" and i + 1 < n and text[i + 1] == "/":
                break
            i += 1
        tok = text[start:i]
        if pending_key is None:
            pending_key = tok
            pending_depth = depth
        else:
            pending_key = None

    return None


def _scan_vdf_kv_pairs(text: str) -> list[tuple[int, int, str, int, int]]:
    """Return (key_start, key_end, key_text, val_start, val_end) for top-level VDF key-value pairs."""
    pairs: list[tuple[int, int, str, int, int]] = []
    n = len(text)
    i = 0

    def _skip_ws_and_comments(pos: int) -> int:
        while pos < n:
            ch = text[pos]
            if ch in " \t\r\n":
                pos += 1
            elif ch == "/" and pos + 1 < n and text[pos + 1] == "/":
                nl = text.find("\n", pos + 2)
                pos = n if nl == -1 else nl + 1
            else:
                break
        return pos

    def _read_quoted(pos: int) -> tuple[str, int] | None:
        if pos >= n or text[pos] != '"':
            return None
        j = pos + 1
        chars: list[str] = []
        while j < n:
            ch = text[j]
            if ch == "\\" and j + 1 < n:
                chars.append(text[j + 1])
                j += 2
            elif ch == '"':
                return "".join(chars), j + 1
            else:
                chars.append(ch)
                j += 1
        return None

    while i < n:
        i = _skip_ws_and_comments(i)
        if i >= n:
            break
        if text[i] != '"':
            i += 1
            continue
        k_start = i
        k_res = _read_quoted(i)
        if k_res is None:
            break
        k_text, k_end = k_res
        j = _skip_ws_and_comments(k_end)
        if j >= n:
            break
        if text[j] == '"':
            v_start = j
            v_res = _read_quoted(j)
            if v_res is None:
                break
            _, v_end = v_res
            pairs.append((k_start, k_end, k_text, v_start, v_end))
            i = v_end
        elif text[j] == "{":
            depth = 1
            j += 1
            while j < n and depth > 0:
                if text[j] == '"':
                    q_res = _read_quoted(j)
                    j = n if q_res is None else q_res[1]
                elif text[j] == "{":
                    depth += 1
                    j += 1
                elif text[j] == "}":
                    depth -= 1
                    j += 1
                else:
                    j += 1
            i = j
        else:
            i = j
    return pairs


def patch_manifest_user_config(acf_path: Path, updates: dict[str, str | None]) -> bool:
    """
    Surgically update key-value entries inside `AppState -> UserConfig` of an
    `appmanifest_<appid>.acf` file while preserving CRLF/LF, indentation, and all other
    sections (`MountedConfig`, `InstalledDepots`, etc.). Values of `None` or `""` delete
    the key from `UserConfig`. Writes atomically after VDF round-trip verification.
    """
    if not acf_path.is_file() or not updates:
        return False

    for key, val in updates.items():
        if any(ch in key for ch in ('"', "\\", "\n", "\r", "\x00")):
            raise ValueError(f"Invalid UserConfig key: {key!r}")
        if val is not None and any(ch in val for ch in ('"', "\\", "\n", "\r", "\x00")):
            raise ValueError(f"Invalid UserConfig value for {key}: {val!r}")

    raw_text = acf_path.read_bytes().decode("utf-8", errors="replace")
    eol = "\r\n" if "\r\n" in raw_text else "\n"

    user_cfg_bounds = _find_vdf_section_braces(raw_text, "UserConfig", expected_depth=1)
    if user_cfg_bounds is not None:
        open_b, close_b = user_cfg_bounds
        inner = raw_text[open_b + 1 : close_b]
        indent_match = re.search(r'^([ \t]+)"[^"]+"[ \t]+"', inner, re.MULTILINE)
        entry_indent = indent_match.group(1) if indent_match else "\t\t"

        new_inner = inner
        for key, val in updates.items():
            key_lower = key.lower()
            matches = [p for p in _scan_vdf_kv_pairs(new_inner) if p[2].lower() == key_lower]
            if matches:
                if val:
                    for _ks, _ke, _kt, vs, ve in reversed(matches):
                        new_inner = new_inner[:vs] + f'"{val}"' + new_inner[ve:]
                else:
                    for ks, _ke, _kt, _vs, ve in reversed(matches):
                        line_start = new_inner.rfind("\n", 0, ks) + 1
                        line_end_nl = new_inner.find("\n", ve)
                        line_end = len(new_inner) if line_end_nl == -1 else line_end_nl + 1
                        after_on_line = new_inner[
                            ve : (len(new_inner) if line_end_nl == -1 else line_end_nl)
                        ]
                        if (
                            new_inner[line_start:ks].strip(" \t") == ""
                            and after_on_line.strip(" \t\r") == ""
                        ):
                            del_start, del_end = line_start, line_end
                        else:
                            del_start, del_end = ks, ve
                            while del_start > line_start and new_inner[del_start - 1] in " \t":
                                del_start -= 1
                            if del_start == ks:
                                while del_end < len(new_inner) and new_inner[del_end] in " \t":
                                    del_end += 1
                        new_inner = new_inner[:del_start] + new_inner[del_end:]
            elif val:
                last_nl = new_inner.rfind("\n")
                if last_nl != -1 and new_inner[last_nl + 1 :].strip() == "":
                    prefix = new_inner[: last_nl + 1]
                    closing_indent = new_inner[last_nl + 1 :]
                    new_inner = f'{prefix}{entry_indent}"{key}"\t\t"{val}"{eol}{closing_indent}'
                else:
                    trimmed = new_inner.rstrip(" \t\r\n")
                    if trimmed:
                        new_inner = f'{eol}{trimmed}{eol}{entry_indent}"{key}"\t\t"{val}"{eol}\t'
                    else:
                        new_inner = f'{eol}{entry_indent}"{key}"\t\t"{val}"{eol}\t'

        new_text = raw_text[: open_b + 1] + new_inner + raw_text[close_b:]
    else:
        non_empty = [(k, v) for k, v in updates.items() if v]
        if not non_empty:
            return False
        app_bounds = _find_vdf_section_braces(raw_text, "AppState", expected_depth=0)
        if app_bounds is None:
            raise ValueError(f"Malformed manifest (missing AppState block): {acf_path}")
        _app_open, app_close = app_bounds
        before_close = raw_text[:app_close]
        sep = "" if (not before_close or before_close.endswith("\n")) else eol
        body_lines = "".join(f'\t\t"{k}"\t\t"{v}"{eol}' for k, v in non_empty)
        block = f'{sep}\t"UserConfig"{eol}\t{{{eol}{body_lines}\t}}{eol}'
        new_text = before_close + block + raw_text[app_close:]

    if new_text == raw_text:
        return False

    # Sanity-check modified VDF before replacing manifest on disk
    parsed = parse_vdf(new_text)
    app_state = get_ci(parsed, "AppState")
    if not isinstance(app_state, dict):
        raise ValueError(f"Refusing to write invalid manifest VDF for {acf_path}")
    parsed_uc = get_ci(app_state, "UserConfig") or {}
    for key, val in updates.items():
        actual = get_ci(parsed_uc, key)
        if val:
            if actual != val:
                raise ValueError(f"Failed to verify patched UserConfig.{key} in {acf_path}")
        elif actual:
            raise ValueError(f"Failed to verify cleared UserConfig.{key} in {acf_path}")

    _atomic_write_bytes_secure(acf_path, new_text.encode("utf-8"))
    return True


def _compute_dlc_user_config_updates(
    app: InstalledApp,
    requested_dlcs: tuple[DlcInstallRequest, ...],
) -> dict[str, str | None]:
    """Build UserConfig updates (optionaldlc merge / DisabledDLC removal) for requested DLCs."""
    updates: dict[str, str | None] = {}
    new_optional = [d.appid for d in requested_dlcs if d.is_optional_dlc]
    if new_optional:
        merged_optional = _merge_ordered_ids(
            app.user_optional_dlcs or app.mounted_optional_dlcs,
            new_optional,
        )
        updates["optionaldlc"] = ",".join(merged_optional)

    requested_set = {d.appid for d in requested_dlcs}
    if app.disabled_dlcs and (requested_set & set(app.disabled_dlcs)):
        remaining_disabled = [aid for aid in app.disabled_dlcs if aid not in requested_set]
        updates["DisabledDLC"] = ",".join(remaining_disabled) if remaining_disabled else None

    return updates


def _build_item_runscript_lines(
    item: CheckResult,
    steam_user: str,
    validate: bool,
) -> list[str]:
    """Generate SteamCMD runscript commands for one game (including any requested DLCs)."""
    lines: list[str] = []
    # Claim free/F2P licenses onto the updater account (DLCs first, then parent/base app).
    # This is what makes a free-to-play title downloadable by an account that has
    # never explicitly "purchased" it; SteamCMD reports the result via app_status.
    if steam_user.lower() != "anonymous":
        lines.append(f"app_status {item.app.appid}")
        for dlc in item.requested_dlcs:
            lines.append(f"app_license_request {dlc.appid}")
        lines.append(f"app_license_request {item.app.appid}")
        lines.append("app_info_update 1")

    if item.requested_dlcs:
        cfg_updates = _compute_dlc_user_config_updates(item.app, item.requested_dlcs)
        if cfg_updates.get("optionaldlc"):
            lines.append(f"app_set_config {item.app.appid} optionaldlc {cfg_updates['optionaldlc']}")
        if "DisabledDLC" in cfg_updates:
            disabled_val = cfg_updates["DisabledDLC"] or '""'
            lines.append(f"app_set_config {item.app.appid} DisabledDLC {disabled_val}")

    branch_changed = (
        item.app.installed_branch is not None
        and item.app.installed_branch.lower() != item.app.branch.lower()
    )
    cmd_parts = ["app_update", item.app.appid]
    if item.app.branch and (item.app.branch.lower() != "public" or branch_changed):
        safe_branch = _validate_steam_branch_token(
            item.app.branch, f"branch for AppID {item.app.appid}"
        )
        cmd_parts.extend(["-beta", safe_branch])
        if item.app.beta_password and safe_branch.lower() != "public":
            pwd = _validate_runscript_arg(
                item.app.beta_password, f"beta password for AppID {item.app.appid}"
            )
            if '"' in pwd or "\\" in pwd:
                raise ValueError(
                    f"Invalid beta password for AppID {item.app.appid}: must not contain '\"' or '\\'"
                )
            quoted_pwd = f'"{pwd}"' if any(ch in pwd for ch in (" ", "\t")) else pwd
            cmd_parts.extend(["-betapassword", quoted_pwd])
    if item.app.target_language:
        _validate_steam_language(item.app.target_language)
        cmd_parts.extend(["-language", item.app.target_language])
    if validate:
        cmd_parts.append("validate")
    lines.append(" ".join(cmd_parts))

    for dlc in item.requested_dlcs:
        lines.append(f"app_status {dlc.appid}")
    lines.append(f"app_status {item.app.appid}")
    return lines


def _revert_failed_dlc_user_config(
    manifest_path: Path,
    original_app: InstalledApp,
    failed_dlcs: list[DlcInstallRequest],
) -> None:
    """Revert only the UserConfig changes added for DLCs that failed to install."""
    if not manifest_path.is_file() or not failed_dlcs:
        return
    refreshed = parse_manifest_file(manifest_path)
    if refreshed is None:
        return

    updates: dict[str, str | None] = {}
    orig_opt_set = set(original_app.user_optional_dlcs)
    failed_opt_to_remove = {
        d.appid for d in failed_dlcs if d.is_optional_dlc and d.appid not in orig_opt_set
    }
    if failed_opt_to_remove and (set(refreshed.user_optional_dlcs) & failed_opt_to_remove):
        kept_opt = [aid for aid in refreshed.user_optional_dlcs if aid not in failed_opt_to_remove]
        updates["optionaldlc"] = ",".join(kept_opt) if kept_opt else None

    orig_disabled_set = set(original_app.disabled_dlcs)
    failed_disabled_to_restore = [
        d.appid for d in failed_dlcs if d.appid in orig_disabled_set and d.appid not in refreshed.disabled_dlcs
    ]
    if failed_disabled_to_restore:
        restored = _merge_ordered_ids(refreshed.disabled_dlcs, failed_disabled_to_restore)
        updates["DisabledDLC"] = ",".join(restored)

    if updates:
        try:
            patch_manifest_user_config(manifest_path, updates)
        except (OSError, ValueError):
            pass


def _resolve_post_update_manifest(steamapps_dir: Path, item: CheckResult) -> Path:
    """Prefer the canonical lowercase manifest path if SteamCMD created/updated it."""
    canonical = steamapps_dir / f"appmanifest_{item.app.appid}.acf"
    orig = item.app.manifest_path
    if canonical.is_file():
        if orig != canonical and orig.is_file():
            try:
                if canonical.stat().st_mtime_ns >= orig.stat().st_mtime_ns:
                    if (
                        orig.parent == canonical.parent
                        and orig.name.lower() == canonical.name.lower()
                    ):
                        orig.unlink(missing_ok=True)
                    return canonical
            except OSError:
                return canonical
            return orig
        return canonical
    if orig.is_file():
        return orig
    return canonical


def _extract_app_license_states(cleaned_output: str) -> dict[str, str]:
    """Parse `App Status <appid>` blocks for `license state: ...` lines."""
    states: dict[str, str] = {}
    current_appid: str | None = None
    for raw_line in cleaned_output.splitlines():
        line = raw_line.strip()
        m_hdr = re.match(r"^App Status\s+(\d+)\b", line)
        if m_hdr:
            current_appid = m_hdr.group(1)
            continue
        if current_appid is not None:
            m_lic = re.match(r"^-\s*license state:\s*(.+)$", line, re.IGNORECASE)
            if m_lic:
                states[current_appid] = m_lic.group(1).strip()
                continue
            if line and not line.startswith("-") and not line.startswith('"'):
                current_appid = None
    return states


def _extract_licensed_depots(cleaned_output: str) -> frozenset[str]:
    """Parse `licenses_print` output and return every depot ID granted to the account."""
    licensed: set[str] = set()
    for raw_line in cleaned_output.splitlines():
        line = strip_ansi(raw_line).strip()
        m = re.match(r"^-\s*Depots\s*:\s*(.+)$", line, re.IGNORECASE)
        if not m:
            continue
        for token in re.split(r"[,\s]+", m.group(1)):
            if token.isdigit():
                licensed.add(token)
    return frozenset(licensed)


def _extract_license_request_results(cleaned_output: str) -> dict[str, str]:
    """
    Parse SteamCMD `app_license_request` results.

    SteamCMD prints either ``Requesting license for AppID 123 ... Success.`` on a
    single line or a neighbouring ``Failed getting license for appID 123`` line.
    Values are ``"success"`` or ``"failed"``.
    """
    results: dict[str, str] = {}
    for raw_line in cleaned_output.splitlines():
        line = strip_ansi(raw_line).strip()
        m_req = re.match(
            r"^Requesting license for AppID\s+(\d+)\s*\.{0,3}\s*(.*)$",
            line,
            re.IGNORECASE,
        )
        if m_req:
            appid, tail = m_req.group(1), m_req.group(2).lower()
            if "success" in tail:
                results[appid] = "success"
            elif any(word in tail for word in ("fail", "denied", "error", "no license")):
                results[appid] = "failed"
            continue
        m_fail = re.match(
            r"^(?:Failed getting license for appID|Could not request license for AppID)\s+(\d+)",
            line,
            re.IGNORECASE,
        )
        if m_fail:
            results[m_fail.group(1)] = "failed"
    return results


def _licensed_depot_languages(
    info: RemoteAppInfo | None,
    owned_depots: frozenset[str],
) -> tuple[str, ...]:
    """Return the base-depot languages the account actually owns for `info`, in appinfo order."""
    if info is None or not info.requires_language or not owned_depots:
        return ()
    languages: list[str] = []
    for depot_id, meta in info.platform_depots.items():
        if meta.get("dlcappid"):
            continue
        lang = str(meta.get("language") or "").strip().lower()
        if lang and depot_id in owned_depots and lang not in languages:
            languages.append(lang)
    return tuple(languages)


def _installed_base_depot_languages(
    info: RemoteAppInfo | None,
    installed_depots: frozenset[str],
) -> tuple[str, ...]:
    """Return the language tags of base depots present in `installed_depots`."""
    if info is None or not installed_depots:
        return ()
    languages: list[str] = []
    for depot_id, meta in info.platform_depots.items():
        if meta.get("dlcappid"):
            continue
        lang = str(meta.get("language") or "").strip().lower()
        if lang and depot_id in installed_depots and lang not in languages:
            languages.append(lang)
    return tuple(languages)


def extract_language_depots(info: RemoteAppInfo | None) -> list[dict[str, Any]]:
    """
    Return one entry per base platform depot that carries a language tag.

    Steam games such as AppID 4125930 publish a separate depot for each region
    language (english/japanese/...).  The list lets installers show a real
    language/depot picker instead of guessing.
    """
    if info is None:
        return []
    entries: list[dict[str, Any]] = []
    for depot_id, meta in info.platform_depots.items():
        if meta.get("dlcappid"):
            continue
        language = str(meta.get("language") or "").strip().lower()
        if not language:
            continue
        manifests = meta.get("manifests")
        size = 0
        if isinstance(manifests, dict):
            public = manifests.get("public")
            if isinstance(public, dict):
                for key in ("size", "download"):
                    value = public.get(key)
                    if isinstance(value, int) and value > 0:
                        size = value
                        break
        entries.append({"language": language, "depot": depot_id, "size": size})
    entries.sort(key=lambda item: (item["language"], int(item["depot"])))
    return entries


def _pick_licensed_language(
    info: RemoteAppInfo | None,
    owned_depots: frozenset[str],
    preferred: str,
) -> tuple[str | None, tuple[str, ...]]:
    """
    Choose a depot language that the account can actually download.

    SteamCMD silently installs 0 depots when `-language` names a depot the account
    does not own (e.g. AppID 4125930 is region-split into one depot per language).
    Returns `(chosen_language_or_None, all_licensed_languages)`.
    """
    languages = _licensed_depot_languages(info, owned_depots)
    if not languages:
        return None, ()
    pref = (preferred or "").strip().lower()
    if pref in languages:
        return pref, languages
    if "english" in languages:
        return "english", languages
    return languages[0], languages


def _is_post_update_build_ok(item: CheckResult, refreshed_buildid: str) -> bool:
    """Verify updated buildid matches expected remote buildid or moved forward to a newer hotfix."""
    if item.remote_buildid is None:
        return True
    if refreshed_buildid == item.remote_buildid:
        return True
    if (
        refreshed_buildid != item.app.local_buildid
        and refreshed_buildid.isdigit()
        and item.remote_buildid.isdigit()
        and int(refreshed_buildid) > int(item.remote_buildid)
    ):
        return True
    return False


_APP_ERROR_RE = re.compile(
    r"(?:^|[\s>])(?:(?:error|failed)\s*!\s*(?:failed\s+to\s+(?:install|update)\s+app|app)|failed\s+to\s+(?:install|update)\s+app)\s+['\"]?(\d+)['\"]?\b",
    re.IGNORECASE,
)
_APP_SUCCESS_RE = re.compile(
    r"(?:^|[\s>])Success!\s+App\s+['\"]?(\d+)['\"]?\b",
    re.IGNORECASE,
)


@dataclass
class _SteamCmdPassOutcome:
    ret: int
    login_err: str | None
    app_errors: dict[str, list[str]]
    app_successes: set[str]
    output_lines: list[str]


def _parse_steamcmd_pass_outcome(ret: int, cleaned_output: str) -> _SteamCmdPassOutcome:
    """Extract exit code, login failure, per-app errors, and per-app success confirmations."""
    output_lines = cleaned_output.splitlines()
    app_errors: dict[str, list[str]] = {}
    app_successes: set[str] = set()
    for ln in output_lines:
        m_err = _APP_ERROR_RE.search(ln)
        if m_err:
            app_errors.setdefault(m_err.group(1), []).append(ln.strip())
        m_ok = _APP_SUCCESS_RE.search(ln)
        if m_ok:
            app_successes.add(m_ok.group(1))
    return _SteamCmdPassOutcome(
        ret=ret,
        login_err=_detect_login_error(cleaned_output),
        app_errors=app_errors,
        app_successes=app_successes,
        output_lines=output_lines,
    )


def _line_reports_no_subscription(line: str, appid: str) -> bool:
    return bool(
        re.search(
            rf"\bapp\s+['\"]?{re.escape(appid)}['\"]?\b.*\bno subscription\b",
            line,
            re.IGNORECASE,
        )
    )


def update_outdated_apps(
    steamcmd_bin: Path,
    steamcmd_root: Path,
    steamapps_dir: Path,
    outdated: list[CheckResult],
    steam_user: str,
    platform: str,
    validate: bool,
) -> tuple[list[CheckResult], list[tuple[CheckResult, str]]]:
    """Update all outdated apps (and any requested DLCs) via SteamCMD and verify manifests."""
    if not outdated:
        return [], []

    _validate_runscript_arg(steam_user, "steam_user")
    _validate_runscript_arg(platform, "platform")

    if steam_user == "anonymous":
        print(
            "[WARN] Running updates with '--steam-user anonymous'. Commercial Steam games "
            "usually require '--steam-user <your_steam_login>' (with cached Steam Guard token).",
            file=sys.stderr,
        )

    library_root = steamapps_dir.parent
    canonical_libfolder = library_root / "libraryfolder.vdf"
    canonical_libfolders = steamapps_dir / "libraryfolders.vdf"
    libfolder_vdf = _find_child_ci(library_root, "libraryfolder.vdf") or canonical_libfolder
    libfolders_vdf = _find_child_ci(steamapps_dir, "libraryfolders.vdf") or canonical_libfolders

    orig_libfolder = snapshot_optional_file(libfolder_vdf)
    orig_libfolders = snapshot_optional_file(libfolders_vdf)

    backup_steamapps = link_steamcmd_steamapps(steamcmd_root, steamapps_dir)

    def _item_missing_expected_content(item: CheckResult, refreshed: InstalledApp) -> bool:
        expected = item.expected_content or (
            refreshed.has_explicit_zero_size and item.app.appid not in SHARED_REDIST_APPIDS
        )
        if not expected:
            return False
        if refreshed.installed_depots or refreshed.size_on_disk > 0:
            return False
        return not _installdir_has_files(steamapps_dir, refreshed)

    def _item_needs_validate_flag(entry: CheckResult, use_validate: bool) -> bool:
        repair_empty_manifest = (
            entry.had_manifest_before
            and _item_missing_expected_content(entry, entry.app)
        )
        target_lang = (entry.app.target_language or "").strip().lower()
        language_switch = bool(
            entry.had_manifest_before
            and target_lang
            and (entry.app.language or "").strip().lower() != target_lang
        )
        return bool(use_validate or repair_empty_manifest or language_switch)

    def _build_session_script(items: list[CheckResult], use_validate: bool) -> list[str]:
        safe_user = _validate_steam_user_token(steam_user)
        script = [
            "@ShutdownOnFailedCommand 0",
            "@NoPromptForPassword 1",
            f"@sSteamCmdForcePlatformType {platform}",
            "@sSteamCmdForcePlatformBitness 64",
            f"login {safe_user}",
            "app_info_update 1",
        ]
        # Needed to distinguish "this account owns no depot for the requested language"
        # from "SteamCMD just skipped the download"; only language-gated apps need it.
        needs_license_dump = steam_user.lower() != "anonymous" and any(
            entry.remote_info is not None and entry.remote_info.requires_language
            for entry in items
        )
        if needs_license_dump:
            script.append("licenses_print")
        for entry in items:
            script.extend(
                _build_item_runscript_lines(
                    entry,
                    steam_user,
                    # SteamCMD often reports "already up to date" and keeps the
                    # old language depot unless validate is passed.
                    validate=_item_needs_validate_flag(entry, use_validate),
                )
            )
        # Dump licenses again after the per-app `app_license_request` commands so
        # a free-to-play license claimed during this run is visible to the
        # post-run language/fallback decision. This does not grant a specific
        # language depot; it only refreshes what Steam already granted.
        if needs_license_dump:
            script.append("licenses_print")
        script.append("quit")
        return script

    pre_patched_appids: set[str] = set()
    pre_patched_cleared_beta: dict[str, str] = {}
    pre_patched_prev_lang: dict[str, str | None] = {}
    cleaned_out = ""
    output_lines: list[str] = []
    login_err: str | None = None
    license_states: dict[str, str] = {}
    license_requests: dict[str, str] = {}
    license_blocked_appids: set[str] = set()
    explicit_language_blocked: dict[str, tuple[str, tuple[str, ...]]] = {}
    pre_run_state: dict[str, tuple[bool, str, str, str, str, bool, bool]] = {}
    pre_pass_manifest_bytes: dict[str, bytes | None] = {}
    item_last_pass: dict[str, tuple[_SteamCmdPassOutcome, bool]] = {}
    redact_patterns: list[str] = []
    for item in outdated:
        pre_missing_dlcs = bool(
            item.requested_dlcs
            and (
                not item.had_manifest_before
                or _missing_requested_dlcs(item.app, item.requested_dlcs)
            )
        )
        pre_run_state[item.app.appid] = (
            bool(item.had_manifest_before or item.app.manifest_path.is_file()),
            item.app.local_buildid,
            item.app.state_flags,
            item.app.installed_branch or item.app.branch,
            (item.app.language or "").strip().lower(),
            _item_missing_expected_content(item, item.app),
            pre_missing_dlcs,
        )
        if item.app.beta_password:
            pwd = item.app.beta_password
            redact_patterns.append(f"-betapassword {pwd}")
            redact_patterns.append(f'-betapassword "{pwd}"')
            if len(pwd) >= 3:
                redact_patterns.append(pwd)

    pre_patch_originals: dict[Path, bytes] = {}
    steamcmd_finished_normally = False

    try:
        # For existing parent manifests, pre-apply UserConfig DLC/language changes and public
        # branch opt-out before SteamCMD starts so Steam detects UserConfig != MountedConfig.
        for item in outdated:
            if not item.app.manifest_path.is_file():
                continue
            if item.app.installdir and not _is_safe_installdir(item.app.installdir):
                raise ValueError(
                    f"Refusing unsafe installdir {item.app.installdir!r} in {item.app.manifest_path.name}"
                )
            cfg_updates: dict[str, str | None] = {}
            if item.requested_dlcs:
                cfg_updates.update(_compute_dlc_user_config_updates(item.app, item.requested_dlcs))
            branch_switched_to_public = (
                item.app.installed_branch is not None
                and item.app.installed_branch.lower() != "public"
                and item.app.branch.lower() == "public"
            )
            if branch_switched_to_public:
                cfg_updates["BetaKey"] = None
            changing_lang = bool(
                item.app.target_language
                and item.app.language.lower() != item.app.target_language.lower()
            )
            if changing_lang:
                cfg_updates["language"] = item.app.target_language
            if cfg_updates:
                orig_acf_bytes = snapshot_optional_file(item.app.manifest_path)
                if patch_manifest_user_config(item.app.manifest_path, cfg_updates):
                    if orig_acf_bytes is not None:
                        pre_patch_originals[item.app.manifest_path] = orig_acf_bytes
                    if item.requested_dlcs:
                        pre_patched_appids.add(item.app.appid)
                    if branch_switched_to_public and item.app.installed_branch:
                        pre_patched_cleared_beta[item.app.appid] = item.app.installed_branch
                    if changing_lang:
                        pre_patched_prev_lang[item.app.appid] = item.app.language or None

        for item in outdated:
            pre_pass_manifest_bytes[item.app.appid] = snapshot_optional_file(
                _resolve_post_update_manifest(steamapps_dir, item)
            )

        lines = _build_session_script(outdated, use_validate=validate)
        if outdated:
            first_item = outdated[0]
            print(
                f"[PROGRESS] steam 1/{len(outdated)} appid={first_item.app.appid} name={first_item.app.name}",
                flush=True,
            )
        print(f"\n[INFO] Updating {len(outdated)} game(s) via SteamCMD (target platform: {platform})...\n")
        pass1_ret, raw_output = run_steamcmd_pty(
            steamcmd_bin=steamcmd_bin,
            runscript_lines=lines,
            stream_output=True,
            timeout_sec=None,
            redact_patterns=redact_patterns,
            idle_timeout_sec=1800.0,
            compact_progress=True,
        )
        # SteamCMD has now run and may have updated game files/manifests. Never
        # wholesale-restore pre-run manifests from the finally block after this point;
        # later failures are handled per item so files and metadata stay consistent.
        steamcmd_finished_normally = True

        cleaned_out = strip_ansi(raw_output)
        pass1_outcome = _parse_steamcmd_pass_outcome(pass1_ret, cleaned_out)
        output_lines = list(pass1_outcome.output_lines)
        login_err = pass1_outcome.login_err
        for item in outdated:
            item_last_pass[item.app.appid] = (
                pass1_outcome,
                _item_needs_validate_flag(item, validate),
            )
        license_states = _extract_app_license_states(cleaned_out)
        license_requests = _extract_license_request_results(cleaned_out)
        owned_depots = _extract_licensed_depots(cleaned_out)
        license_dump_available = "license packageid" in cleaned_out.lower()

        # SteamCMD sometimes reports "already up to date" without downloading newly enabled
        # optionaldlc/DLC depots or language-tagged base depots unless 'validate' is passed.
        if not login_err:
            retry_with_validate: list[CheckResult] = []
            for item in outdated:
                manifest_path = _resolve_post_update_manifest(steamapps_dir, item)
                if not manifest_path.is_file():
                    continue
                refreshed = parse_manifest_file(manifest_path)
                if refreshed is None:
                    continue
                if not (
                    is_clean_installed_state(refreshed.state_flags)
                    and _is_post_update_build_ok(item, refreshed.local_buildid)
                ):
                    continue
                app_no_license = (
                    license_states.get(item.app.appid, "").lower() == "no license"
                    or any(
                        _line_reports_no_subscription(ln, item.app.appid)
                        for ln in output_lines
                    )
                )
                missing_content = _item_missing_expected_content(item, refreshed)
                language_switched = False
                # Region-split apps (e.g. AppID 4125930) publish one depot per language and
                # only grant the depot for the account's region package. Asking SteamCMD for
                # an unlicensed language silently installs 0 depots.
                if (
                    missing_content
                    and not app_no_license
                    and license_dump_available
                    and item.remote_info is not None
                    and item.remote_info.requires_language
                ):
                    explicit_lang = (item.app.explicit_language or "").strip().lower()
                    licensed_langs = _licensed_depot_languages(
                        item.remote_info, owned_depots
                    )
                    if explicit_lang:
                        # Never silently replace a language the user explicitly
                        # selected. Report the mismatch so they can pick a
                        # licensed language (or Auto) themselves.
                        if licensed_langs and explicit_lang not in licensed_langs:
                            explicit_language_blocked[item.app.appid] = (
                                explicit_lang,
                                licensed_langs,
                            )
                            license_blocked_appids.add(item.app.appid)
                            print(
                                f"[ERROR] AppID {item.app.appid} ({item.app.name}): "
                                f"you selected depot language '{explicit_lang}', but the "
                                f"Steam account '{steam_user}' only licenses "
                                f"{', '.join(licensed_langs)}. Not switching to a different "
                                "language automatically; choose a licensed language or Auto.",
                                file=sys.stderr,
                            )
                    else:
                        chosen_lang, auto_licensed_langs = _pick_licensed_language(
                            item.remote_info, owned_depots, item.app.target_language
                        )
                        if chosen_lang is None:
                            license_blocked_appids.add(item.app.appid)
                            print(
                                f"[WARN] AppID {item.app.appid} ({item.app.name}): the Steam "
                                f"account '{steam_user}' owns no base depot for this app "
                                f"(target language '{item.app.target_language or 'unset'}'). "
                                "The game may be region-locked or owned by another account.",
                                file=sys.stderr,
                            )
                        elif chosen_lang != (item.app.target_language or "").strip().lower():
                            old_lang = item.app.target_language or "unset"
                            print(
                                f"[WARN] AppID {item.app.appid} ({item.app.name}): depot language "
                                f"'{old_lang}' is not licensed on '{steam_user}'. Licensed "
                                f"language(s): {', '.join(auto_licensed_langs)}. Switching to "
                                f"'{chosen_lang}'.",
                                file=sys.stderr,
                            )
                            item.app.target_language = chosen_lang
                            language_switched = True
                missing_dlcs = (
                    _missing_requested_dlcs(refreshed, item.requested_dlcs)
                    if item.requested_dlcs
                    else []
                )
                retryable_dlcs = [
                    d
                    for d in missing_dlcs
                    if license_states.get(d.appid, "").lower() != "no license"
                    and not any(
                        _line_reports_no_subscription(ln, d.appid)
                        for ln in output_lines
                    )
                ]
                needs_validate_retry = (not validate) and (
                    (
                        missing_content
                        and not app_no_license
                        and item.app.appid not in license_blocked_appids
                    )
                    or bool(retryable_dlcs)
                )
                if language_switched or needs_validate_retry:
                    cfg_updates = (
                        _compute_dlc_user_config_updates(item.app, item.requested_dlcs)
                        if retryable_dlcs
                        else {}
                    )
                    if (
                        item.app.target_language
                        and refreshed.language.lower() != item.app.target_language.lower()
                    ):
                        cfg_updates["language"] = item.app.target_language
                        pre_patched_prev_lang.setdefault(
                            item.app.appid, item.app.language or None
                        )
                    if cfg_updates:
                        patch_manifest_user_config(manifest_path, cfg_updates)
                        if retryable_dlcs:
                            pre_patched_appids.add(item.app.appid)
                    retry_with_validate.append(item)

            if retry_with_validate:
                retry_desc = ", ".join(
                    (
                        f"{it.app.appid} (DLC {','.join(d.appid for d in it.requested_dlcs)})"
                        if it.requested_dlcs
                        else f"{it.app.appid} (0 depots downloaded)"
                    )
                    for it in retry_with_validate
                )
                print(
                    f"\n[INFO] SteamCMD did not download the expected depots for "
                    f"{retry_desc}; retrying with a licensed language and/or 'validate'...\n"
                )
                for it in retry_with_validate:
                    pre_pass_manifest_bytes[it.app.appid] = snapshot_optional_file(
                        _resolve_post_update_manifest(steamapps_dir, it)
                    )
                retry_lines = _build_session_script(retry_with_validate, use_validate=True)
                retry_ret, retry_raw = run_steamcmd_pty(
                    steamcmd_bin=steamcmd_bin,
                    runscript_lines=retry_lines,
                    stream_output=True,
                    timeout_sec=None,
                    redact_patterns=redact_patterns,
                    idle_timeout_sec=1800.0,
                    compact_progress=True,
                )
                retry_cleaned = strip_ansi(retry_raw)
                pass2_outcome = _parse_steamcmd_pass_outcome(retry_ret, retry_cleaned)
                output_lines.extend(pass2_outcome.output_lines)
                for it in retry_with_validate:
                    item_last_pass[it.app.appid] = (pass2_outcome, True)
                if pass2_outcome.login_err:
                    login_err = pass2_outcome.login_err
                license_states.update(_extract_app_license_states(retry_cleaned))
                license_requests.update(_extract_license_request_results(retry_cleaned))
    finally:
        # If interrupted mid-run (SIGINT/SIGTERM/timeout), restore pre-patched manifests so
        # UserConfig does not remain permanently desynchronized on disk.
        if not steamcmd_finished_normally and pre_patch_originals:
            for orig_path, orig_bytes in pre_patch_originals.items():
                try:
                    restore_optional_file(orig_path, orig_bytes)
                except OSError:
                    pass
        # Preserve Windows libraryfolder(s).vdf so Linux paths never leak onto NTFS LUN
        restore_optional_file(libfolder_vdf, orig_libfolder)
        if (
            libfolder_vdf != canonical_libfolder
            and canonical_libfolder.is_file()
            and not canonical_libfolder.is_symlink()
        ):
            canonical_libfolder.unlink(missing_ok=True)
        restore_optional_file(libfolders_vdf, orig_libfolders)
        if (
            libfolders_vdf != canonical_libfolders
            and canonical_libfolders.is_file()
            and not canonical_libfolders.is_symlink()
        ):
            canonical_libfolders.unlink(missing_ok=True)

        for item in outdated:
            if platform.lower() == "windows":
                manifest_path = _resolve_post_update_manifest(steamapps_dir, item)
                strip_injected_platform_override(manifest_path)

        unlink_steamcmd_steamapps(steamcmd_root, steamapps_dir, backup_steamapps)

        _sync_filesystem(steamapps_dir)

    succeeded: list[CheckResult] = []
    failed: list[tuple[CheckResult, str]] = []
    reverted_any = False

    for item in outdated:
        manifest_path = _resolve_post_update_manifest(steamapps_dir, item)
        if not manifest_path.is_file():
            failed.append((item, "Manifest missing after update"))
            continue
        refreshed = parse_manifest_file(manifest_path)
        if refreshed is None:
            failed.append((item, "Manifest unreadable after update"))
            continue

        build_matches = _is_post_update_build_ok(item, refreshed.local_buildid)
        branch_matches = refreshed.branch.lower() == item.app.branch.lower()
        content_missing = _item_missing_expected_content(item, refreshed)
        content_ok = not content_missing
        target_lang = (item.app.target_language or "").strip().lower()
        installed_langs = _installed_base_depot_languages(
            item.remote_info, refreshed.installed_depots
        )
        language_not_applied = bool(
            target_lang
            and item.remote_info is not None
            and item.remote_info.requires_language
            and installed_langs
            and target_lang not in installed_langs
        )
        base_ok = (
            is_clean_installed_state(refreshed.state_flags)
            and build_matches
            and branch_matches
            and content_ok
            and not language_not_applied
        )
        missing_dlcs = (
            _missing_requested_dlcs(refreshed, item.requested_dlcs)
            if item.requested_dlcs
            else []
        )

        last_outcome, used_validate = item_last_pass[item.app.appid]
        pass_login_err = last_outcome.login_err
        app_err_lines = last_outcome.app_errors.get(item.app.appid, [])
        app_succeeded_msg = item.app.appid in last_outcome.app_successes
        nonzero_without_success = last_outcome.ret != 0 and not app_succeeded_msg

        (
            pre_had,
            pre_buildid,
            pre_flags,
            pre_branch,
            pre_lang,
            pre_missing_content,
            pre_missing_dlcs,
        ) = pre_run_state[item.app.appid]
        post_bytes = snapshot_optional_file(manifest_path)
        manifest_updated_by_steamcmd = post_bytes != pre_pass_manifest_bytes.get(item.app.appid)
        branch_change_requested = pre_branch.lower() != item.app.branch.lower()
        lang_change_requested = bool(target_lang and pre_lang != target_lang)
        expected_change_occurred = (
            (not pre_had)
            or (pre_buildid != refreshed.local_buildid)
            or (not is_clean_installed_state(pre_flags) and is_clean_installed_state(refreshed.state_flags))
            or (pre_missing_content and not content_missing)
            or (pre_missing_dlcs and not missing_dlcs)
            or ((branch_change_requested or lang_change_requested) and manifest_updated_by_steamcmd)
        )
        needs_explicit_confirm = bool(
            used_validate
            or (item.remote_buildid is not None and pre_buildid == item.remote_buildid)
        )
        unconfirmed_same_build_or_validate = (
            needs_explicit_confirm
            and not app_succeeded_msg
            and not expected_change_occurred
        )
        steamcmd_ok = (
            not pass_login_err
            and not app_err_lines
            and not nonzero_without_success
            and not unconfirmed_same_build_or_validate
        )

        def _revert_item_pre_patches() -> None:
            nonlocal reverted_any
            if item.app.appid in pre_patched_appids and missing_dlcs:
                _revert_failed_dlc_user_config(manifest_path, item.app, missing_dlcs)
                reverted_any = True
            if item.app.appid in pre_patched_cleared_beta:
                try:
                    patch_manifest_user_config(
                        manifest_path, {"BetaKey": pre_patched_cleared_beta[item.app.appid]}
                    )
                    reverted_any = True
                except (OSError, ValueError):
                    pass
            if item.app.appid in pre_patched_prev_lang:
                try:
                    patch_manifest_user_config(
                        manifest_path, {"language": pre_patched_prev_lang[item.app.appid]}
                    )
                    reverted_any = True
                except (OSError, ValueError):
                    pass

        if steamcmd_ok and base_ok and not missing_dlcs:
            lic_state = license_states.get(item.app.appid, "")
            if (
                license_requests.get(item.app.appid) == "success"
                and "free" in lic_state.lower()
            ):
                print(
                    f"[INFO] Claimed free-to-play license automatically for "
                    f"{refreshed.name} (AppID {refreshed.appid})."
                )
            if item.requested_dlcs:
                dlc_summary = ", ".join(
                    f"{d.appid} ({d.name})" if d.name else d.appid for d in item.requested_dlcs
                )
                print(
                    f"[INFO] Verified DLC(s) installed for {refreshed.name} "
                    f"(AppID {refreshed.appid}): {dlc_summary}"
                )
            succeeded.append(item)
        elif base_ok and missing_dlcs:
            _revert_item_pre_patches()
            dlc_errors: list[str] = []
            for dlc in missing_dlcs:
                dlc_label = f"{dlc.appid} ({dlc.name})" if dlc.name else dlc.appid
                dlc_lic = license_states.get(dlc.appid, "")
                dlc_err_lines = last_outcome.app_errors.get(dlc.appid, [])
                if pass_login_err or login_err:
                    dlc_errors.append(
                        f"DLC {dlc_label} not installed [Login failed: {pass_login_err or login_err}]"
                    )
                elif dlc_lic.lower() == "no license":
                    dlc_errors.append(
                        f"DLC {dlc_label} not installed [No license on '{steam_user}' — "
                        "paid/restricted DLC not owned by this Steam account]"
                    )
                elif any(
                    _line_reports_no_subscription(line, dlc.appid)
                    for line in last_outcome.output_lines
                ):
                    dlc_errors.append(
                        f"DLC {dlc_label} not installed [No subscription on '{steam_user}']"
                    )
                elif dlc_err_lines:
                    dlc_errors.append(
                        f"DLC {dlc_label} not installed [{dlc_err_lines[-1]}]"
                    )
                elif nonzero_without_success:
                    dlc_errors.append(
                        f"DLC {dlc_label} not installed [SteamCMD exited with code {last_outcome.ret}]"
                    )
                else:
                    dlc_errors.append(
                        f"DLC {dlc_label} not installed in appmanifest_{item.app.appid}.acf "
                        "(InstalledDepots/MountedConfig did not include DLC)"
                    )
            failed.append((item, "; ".join(dlc_errors)))
        else:
            _revert_item_pre_patches()
            # Never leave a brand-new empty 0-byte manifest behind after a failed fresh install.
            removed_empty_stub = False
            if (
                not item.had_manifest_before
                and content_missing
                and refreshed.size_on_disk == 0
                and not refreshed.installed_depots
                and not _installdir_has_files(steamapps_dir, refreshed)
            ):
                try:
                    manifest_path.unlink(missing_ok=True)
                    removed_empty_stub = True
                    reverted_any = True
                except OSError:
                    pass
            detail = (
                f"Post-update StateFlags={refreshed.state_flags}, "
                f"buildid={refreshed.local_buildid} (expected {item.remote_buildid or 'StateFlags=4'})"
            )
            if not branch_matches:
                detail += (
                    f", branch={refreshed.branch} (expected {item.app.branch})"
                )
            if content_missing:
                detail += (
                    f", SizeOnDisk={refreshed.size_on_disk}, InstalledDepots={len(refreshed.installed_depots)}"
                    + (f", target_language={item.app.target_language}" if item.app.target_language else "")
                    + (" [no game files downloaded; removed empty manifest stub]" if removed_empty_stub else " [no game files downloaded]")
                )
            if language_not_applied:
                detail += (
                    f", installed_depot_language(s)={', '.join(installed_langs)}"
                    f" (selected {target_lang})"
                )
            lic_state = license_states.get(item.app.appid, "")
            effective_login_err = pass_login_err or login_err
            if effective_login_err:
                detail += f" [Login failed: {effective_login_err}]"
            elif lic_state.lower() == "no license":
                req_state = license_requests.get(item.app.appid, "")
                req_note = (
                    "automatic license request failed"
                    if req_state == "failed"
                    else "automatic license request did not grant access"
                )
                detail += (
                    f" [No license on '{steam_user}' — {req_note}; if this is a "
                    "free-to-play title, verify the cached Steam login/region, otherwise "
                    "it is a paid/restricted game owned by another Steam account "
                    f"(skip with --exclude-appids {item.app.appid})]"
                )
            elif any(
                _line_reports_no_subscription(line, item.app.appid)
                for line in last_outcome.output_lines
            ):
                detail += " [No subscription — check --steam-user account ownership]"
            elif app_err_lines:
                detail += f" [SteamCMD error: {app_err_lines[-1]}]"
            elif nonzero_without_success:
                detail += f" [SteamCMD exited with code {last_outcome.ret} without confirming success]"
            elif unconfirmed_same_build_or_validate:
                detail += f" [SteamCMD did not confirm completion for AppID {item.app.appid}]"
            elif language_not_applied:
                detail += (
                    f" [Selected depot language '{target_lang}' was not installed; found "
                    f"{', '.join(installed_langs)}. Not switching to a different language "
                    "automatically — choose a licensed language or Auto]"
                )
            elif item.app.appid in explicit_language_blocked:
                selected_lang, licensed_langs = explicit_language_blocked[item.app.appid]
                detail += (
                    f" [Selected depot language '{selected_lang}' is not licensed on "
                    f"'{steam_user}' (licensed: {', '.join(licensed_langs)}); not switching "
                    "automatically — choose a licensed language or Auto]"
                )
            elif item.app.appid in license_blocked_appids:
                detail += (
                    " [Account license grants no base depot for this app/region; "
                    "use an account whose package includes this app, or pick a licensed language]"
                )
            elif not branch_matches:
                detail += " [Verify branch name and beta password]"
            elif content_missing and not item.app.target_language:
                detail += " [SteamCMD downloaded 0 depots; check depot language/OS configuration or run with --language <lang>]"
            failed.append((item, detail))

    if reverted_any:
        _sync_filesystem(steamapps_dir)

    return succeeded, failed


# ---------------------------------------------------------------------------
# Reporting & CLI Entrypoint
# ---------------------------------------------------------------------------


def print_status_table(results: list[CheckResult]) -> None:
    """Print a formatted table of all scanned Steam games and their update status."""
    headers = ("AppID", "Game Name", "Branch", "Local Build", "Remote Build", "Status")
    rows: list[tuple[str, str, str, str, str, str]] = []
    for r in results:
        status = f"UPDATE ({r.reason})" if r.needs_update else r.reason
        name = r.app.name if len(r.app.name) <= 36 else r.app.name[:33] + "..."
        rows.append(
            (
                r.app.appid,
                name,
                r.app.branch,
                r.app.local_buildid,
                r.remote_buildid or "N/A",
                status,
            )
        )

    widths = [
        max(len(headers[col]), *(len(row[col]) for row in rows)) if rows else len(headers[col])
        for col in range(len(headers))
    ]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    sep = "  ".join("-" * w for w in widths)

    print("\n" + fmt.format(*headers))
    print(sep)
    for row in rows:
        print(fmt.format(*row))
    print()


def _format_branch_updated_utc(ts: int | None) -> str:
    if not ts or ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (OSError, OverflowError, ValueError):
        return ""


def fetch_app_branches(
    appid: str,
    *,
    check_method: str = "auto",
    steamcmd_bin: Path | None = None,
    steam_user: str = "anonymous",
    platform: str = "windows",
    quiet: bool = False,
) -> dict[str, Any]:
    """Fetch available branches and build IDs for `appid` (resolving DLCs to parent)."""
    cleaned = str(appid).strip()
    if not cleaned.isdigit() or int(cleaned) <= 0:
        raise ValueError(f"Steam AppID must be a positive integer, got: {appid!r}")

    def _query_one(aid: str) -> RemoteAppInfo | None:
        probe = InstalledApp(
            appid=aid,
            name=f"App {aid}",
            installdir="",
            local_buildid="0",
            state_flags="0",
            branch="public",
            manifest_path=Path(f"appmanifest_{aid}.acf"),
            had_platform_override=False,
        )
        res = _query_remote_appinfos(
            apps=[probe],
            check_method=check_method,
            steamcmd_bin=steamcmd_bin,
            steam_user=steam_user,
            platform=platform,
            label="app branches",
            quiet=quiet,
        )
        return res.get(aid)

    info = _query_one(cleaned)
    if info is None:
        raise RuntimeError(f"Could not retrieve Steam appinfo for AppID {cleaned}.")

    resolved_appid = cleaned
    warnings: list[str] = []
    if not info.branches and info.parent_appid:
        parent_info = _query_one(info.parent_appid)
        if parent_info is not None:
            warnings.append(
                f"AppID {cleaned} is a DLC for parent AppID {info.parent_appid}; "
                f"showing branches for {info.parent_appid}."
            )
            resolved_appid = info.parent_appid
            info = parent_info

    branches = [
        {
            "name": b["name"],
            "buildid": b.get("buildid"),
            "description": b.get("description") or "",
            "timeupdated": b.get("timeupdated"),
            "updated_utc": _format_branch_updated_utc(b.get("timeupdated")),
            "pwdrequired": bool(b.get("pwdrequired")),
        }
        for b in info.branches
    ]
    return {
        "appid": cleaned,
        "resolved_appid": resolved_appid,
        "game_name": info.name or f"App {resolved_appid}",
        "source": info.source or check_method,
        "branches": branches,
        "languages": list(info.available_languages()),
        "requires_language": bool(info.requires_language),
        "language_depots": extract_language_depots(info),
        "warnings": warnings,
    }


def print_branches_table(payload: dict[str, Any]) -> None:
    """Print formatted branches/builds table for a Steam AppID."""
    print(
        f"\nAvailable branches/builds for {payload['game_name']} "
        f"(AppID {payload['resolved_appid']}, source: {payload['source']}):"
    )
    for warn in payload.get("warnings") or []:
        print(f"[WARN] {warn}")
    branches = payload.get("branches") or []
    if not branches:
        print("  (No branches found in appinfo.)\n")
        return

    headers = ("Branch", "BuildID", "Updated (UTC)", "Password", "Description")
    rows: list[tuple[str, str, str, str, str]] = []
    for b in branches:
        desc = str(b.get("description") or "")
        if len(desc) > 48:
            desc = desc[:45] + "..."
        rows.append(
            (
                str(b["name"]),
                str(b.get("buildid") or "N/A"),
                str(b.get("updated_utc") or "-"),
                "Yes" if b.get("pwdrequired") else "No",
                desc or "-",
            )
        )
    widths = [
        max(len(headers[col]), *(len(row[col]) for row in rows))
        for col in range(len(headers))
    ]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    sep = "  ".join("-" * w for w in widths)
    print(fmt.format(*headers))
    print(sep)
    for row in rows:
        print(fmt.format(*row))
    print()


class _StoreExplicitBranch(argparse.Action):
    """Store `--branch` value and record that `--branch` was explicitly supplied on CLI."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, values)
        setattr(namespace, "branch_explicit", True)


def parse_id_csv(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    items = {part.strip() for part in raw.split(",") if part.strip()}
    return items or None


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Check all installed Steam games inside a SteamLibrary folder against Valve's "
            "latest buildid and update any outdated games in-place via SteamCMD."
        )
    )
    parser.add_argument(
        "library_path",
        nargs="?",
        default=_read_dotenv_var("STEAM_LIBRARY_PATH") or None,
        help="Path to the mounted SteamLibrary folder (or set STEAM_LIBRARY_PATH in env/.env).",
    )
    parser.add_argument(
        "--steam-user",
        default=_read_dotenv_var("STEAM_USER", "auto"),
        help=(
            "Steam account username with cached credentials in SteamCMD, or 'auto' to "
            "detect the cached login from SteamCMD config.vdf (or set STEAM_USER in env/.env; default: auto)."
        ),
    )
    parser.add_argument(
        "--steamcmd",
        default=_read_dotenv_var("STEAMCMD_BIN") or None,
        help="Path to steamcmd.sh / steamcmd binary (auto-detected if omitted).",
    )
    parser.add_argument(
        "--steamcmd-root",
        default=_read_dotenv_var("STEAMCMD_ROOT") or None,
        help="SteamCMD runtime root directory where its 'steamapps' symlink will be placed.",
    )
    parser.add_argument(
        "--download-staging",
        default=_read_dotenv_var(DOWNLOAD_STAGING_ENV) or None,
        metavar="DIR",
        help=(
            "Fast filesystem directory (for example an ext4 path) used for SteamCMD's "
            "'downloading' and 'temp' folders. Finished files are still committed to the "
            "NTFS SteamLibrary, but large installs avoid NTFS directory-scan stalls "
            f"(or set {DOWNLOAD_STAGING_ENV} in env/.env)."
        ),
    )
    parser.add_argument(
        "--no-download-staging",
        action="store_true",
        help=f"Disable {DOWNLOAD_STAGING_ENV} for this run.",
    )
    parser.add_argument(
        "--platform",
        default="windows",
        choices=["windows", "linux", "macos"],
        help="Target client OS platform for depots (default: windows).",
    )
    parser.add_argument(
        "--check-method",
        default="auto",
        choices=["auto", "steamcmd", "webapi"],
        help=(
            "How to query remote buildids: 'auto' (SteamCMD + api.steamcmd.net fallback), "
            "'steamcmd' (Valve servers only), or 'webapi' (fast HTTP check via api.steamcmd.net)."
        ),
    )
    parser.add_argument(
        "--check-only",
        "--dry-run",
        action="store_true",
        dest="check_only",
        help="Only check whether games are up-to-date; do not download or modify files.",
    )
    parser.add_argument(
        "--fail-on-outdated",
        action="store_true",
        help="With --check-only, exit with code 10 if one or more games need an update.",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Pass 'validate' to SteamCMD app_update (slower; verifies all existing files).",
    )
    parser.add_argument(
        "--install",
        dest="install_appids",
        help=(
            "Comma-separated game or DLC AppIDs to install (or update in-place/switch branch) into this "
            "SteamLibrary. DLC AppIDs (including optional DLCs like 476580) are automatically "
            "installed through their parent app."
        ),
    )
    parser.add_argument(
        "--uninstall",
        dest="uninstall_appid",
        metavar="APPID",
        help=(
            "Safely uninstall one or more comma-separated installed Steam AppIDs from this "
            "SteamLibrary (deletes appmanifest_<appid>.acf, unshared common/<installdir>, and staging data)."
        ),
    )
    parser.add_argument(
        "--list-branches",
        dest="list_branches_appid",
        metavar="APPID",
        help="List available branches and build IDs for a Steam AppID without modifying files.",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Output machine-readable JSON when used with --list-branches.",
    )
    parser.set_defaults(branch_explicit=False)
    parser.add_argument(
        "--branch",
        default="public",
        action=_StoreExplicitBranch,
        help="Branch name used when installing or switching branch via --install (default: public).",
    )
    parser.add_argument(
        "--beta-password",
        default=None,
        help="Optional beta access password for password-protected branches (or set STEAM_BETA_PASSWORD).",
    )
    parser.add_argument(
        "--language",
        default=None,
        help="Optional Steam depot language (e.g. english, japanese, tchinese) for --install or updates.",
    )
    parser.add_argument(
        "--appids",
        help="Comma-separated list of AppIDs to check/update (default: all installed games).",
    )
    parser.add_argument(
        "--exclude-appids",
        help="Comma-separated list of AppIDs to skip (e.g., 228980).",
    )
    parser.add_argument(
        "--lock-file",
        default="/tmp/steam_library_updater.lock",
        help="Lock file path to prevent concurrent updater runs.",
    )
    parser.add_argument(
        "--changed-exit-code",
        type=int,
        default=0,
        help=(
            "Exit code to return instead of 0 when updates are applied "
            "(0 = disabled, or 2..125 excluding 10)."
        ),
    )
    return parser


def _resolve_steamcmd_and_user(
    args: argparse.Namespace,
    *,
    quiet: bool = False,
) -> tuple[Path | None, Path | None, str]:
    steamcmd_bin: Path | None = None
    if args.steamcmd:
        steamcmd_bin = find_steamcmd_binary(args.steamcmd)
    elif args.check_method == "steamcmd":
        steamcmd_bin = find_steamcmd_binary(None)
    elif args.check_method == "auto":
        try:
            steamcmd_bin = find_steamcmd_binary(None)
        except FileNotFoundError:
            steamcmd_bin = None

    steamcmd_root_hint: Path | None = None
    if steamcmd_bin is not None:
        steamcmd_root_hint = resolve_steamcmd_root(steamcmd_bin, args.steamcmd_root)
    elif args.steamcmd_root:
        steamcmd_root_hint = Path(args.steamcmd_root).expanduser().resolve()

    steam_user = args.steam_user
    if not steam_user or steam_user.strip().lower() == "auto":
        detected = detect_cached_steam_user(steamcmd_root_hint)
        if detected is not None:
            steam_user, cfg_source = detected
            if not quiet:
                print(
                    f"[INFO] Using cached SteamCMD account '{steam_user}' "
                    f"(detected from {cfg_source})"
                )
        else:
            steam_user = "anonymous"
            if not quiet:
                print(
                    "[INFO] No cached SteamCMD login found; falling back to 'anonymous' "
                    "(run 'steamcmd +login <user> +quit' once for owned games)."
                )
    return steamcmd_bin, steamcmd_root_hint, steam_user


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.no_download_staging:
        args.download_staging = None

    if args.changed_exit_code != 0 and (
        args.changed_exit_code < 2
        or args.changed_exit_code > 125
        or args.changed_exit_code == EXIT_OUTDATED_CHECK_ONLY
    ):
        parser.error(
            f"--changed-exit-code must be 0 or between 2 and 125 (excluding {EXIT_OUTDATED_CHECK_ONLY})."
        )

    list_branches_appid: str | None = None
    if args.list_branches_appid is not None:
        list_branches_appid = args.list_branches_appid.strip()
        if not list_branches_appid.isdigit() or int(list_branches_appid) <= 0:
            parser.error(
                f"--list-branches AppID must be a positive integer, got: {args.list_branches_appid!r}"
            )
        if args.install_appids or args.uninstall_appid or args.appids:
            parser.error("Cannot combine --list-branches with --install, --uninstall, or --appids.")

    if list_branches_appid is not None:
        try:
            steamcmd_bin, _root_hint, steam_user = _resolve_steamcmd_and_user(
                args, quiet=bool(args.json_output)
            )
            payload = fetch_app_branches(
                list_branches_appid,
                check_method=args.check_method,
                steamcmd_bin=steamcmd_bin,
                steam_user=steam_user,
                platform=args.platform,
                quiet=bool(args.json_output),
            )
            if args.json_output:
                print(json.dumps(payload, indent=2))
            else:
                print_branches_table(payload)
            return EXIT_OK_NO_UPDATES
        except Exception as exc:
            if args.json_output:
                print(json.dumps({"ok": False, "error": str(exc)}))
            else:
                print(f"[ERROR] {exc}", file=sys.stderr)
            return EXIT_ERROR

    if not args.library_path:
        parser.error("library_path is required (pass as positional argument or set STEAM_LIBRARY_PATH).")

    install_ids: set[str] | None = None
    if args.install_appids is not None:
        install_ids = parse_id_csv(args.install_appids)
        if not install_ids:
            parser.error("--install requires at least one numeric AppID.")
        bad_ids = [aid for aid in sorted(install_ids) if not aid.isdigit() or int(aid) <= 0]
        if bad_ids:
            parser.error(f"--install AppID(s) must be numeric, got: {', '.join(bad_ids)}")
        if args.appids:
            parser.error("Cannot combine --install with --appids.")

    uninstall_appids: list[str] | None = None
    if args.uninstall_appid is not None:
        raw_parts = [p.strip() for p in args.uninstall_appid.split(",") if p.strip()]
        bad_uninst = [p for p in raw_parts if not p.isdigit() or int(p) <= 0]
        if not raw_parts:
            parser.error("--uninstall requires at least one numeric AppID.")
        if bad_uninst:
            parser.error(f"--uninstall AppID(s) must be numeric, got: {', '.join(bad_uninst)}")
        if install_ids is not None:
            parser.error("Cannot combine --uninstall with --install.")
        if args.appids:
            parser.error("Cannot combine --uninstall with --appids.")
        deduped_uninst: list[str] = []
        seen_uninst: set[str] = set()
        for aid in raw_parts:
            if aid not in seen_uninst:
                seen_uninst.add(aid)
                deduped_uninst.append(aid)
        uninstall_appids = deduped_uninst

    if args.check_only and (install_ids is not None or uninstall_appids is not None):
        parser.error("Cannot combine --check-only with --install or --uninstall.")

    beta_password = (
        args.beta_password
        if args.beta_password is not None
        else os.environ.get("STEAM_BETA_PASSWORD", "")
    )

    lock_path = Path(args.lock_file).expanduser()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | nofollow, 0o600)
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            os.close(lock_fd)
            raise OSError(f"Refusing non-regular lock file {lock_path}")
        lock_fp = os.fdopen(lock_fd, "a+")
    except OSError:
        lock_fd = os.open(lock_path, os.O_RDONLY | nofollow)
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            os.close(lock_fd)
            raise OSError(f"Refusing non-regular lock file {lock_path}")
        lock_fp = os.fdopen(lock_fd, "r")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_fp.close()
        print(f"[ERROR] Another SteamLibrary updater instance holds {lock_path}. Exiting.", file=sys.stderr)
        return EXIT_ERROR

    def _handle_term_signal(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    prev_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, _handle_term_signal)
    prev_sighup = None
    if hasattr(signal, "SIGHUP"):
        prev_sighup = signal.getsignal(signal.SIGHUP)
        if prev_sighup != signal.SIG_IGN:
            signal.signal(signal.SIGHUP, _handle_term_signal)

    try:
        steamapps_dir = resolve_steamapps_dir(
            Path(args.library_path).expanduser(),
            create_if_missing=(install_ids is not None),
        )
        print(f"[INFO] Scanning SteamLibrary manifests in: {steamapps_dir}")

        if uninstall_appids is not None:
            staging_root = (
                Path(args.download_staging).expanduser()
                if args.download_staging
                else None
            )
            uninst_errors = 0
            total_uninst = len(uninstall_appids)
            for idx, target_aid in enumerate(uninstall_appids, start=1):
                if total_uninst > 1:
                    print(f"[PROGRESS] steam {idx}/{total_uninst} appid={target_aid}")
                try:
                    summary = uninstall_app(
                        steamapps_dir,
                        target_aid,
                        staging_root=staging_root,
                    )
                except Exception as exc:
                    uninst_errors += 1
                    print(f"[ERROR] Failed to uninstall AppID {target_aid}: {exc}", file=sys.stderr)
                    continue
                print(
                    f"[INFO] Uninstalled Steam game '{summary['name']}' (AppID {summary['appid']})."
                )
                if summary["shared_installdir"]:
                    print(
                        f"[INFO] Kept shared game directory '{summary['installdir']}' "
                        "(referenced by another installed Steam app)."
                    )
                elif summary["removed_game_dir"]:
                    print(f"[INFO] Removed game directory '{summary['installdir']}'.")
            if uninst_errors:
                return EXIT_ERROR
            return EXIT_OK_UPDATED

        exclude_ids = parse_id_csv(args.exclude_appids)
        apps: list[InstalledApp] = []
        dlcs_by_parent: dict[str, tuple[DlcInstallRequest, ...]] = {}
        prefetched_info: dict[str, RemoteAppInfo] = {}

        if install_ids is None:
            apps = scan_installed_apps(
                steamapps_dir=steamapps_dir,
                include_appids=parse_id_csv(args.appids),
                exclude_appids=exclude_ids,
            )
            if not apps:
                print("[INFO] No appmanifest_*.acf files matched in SteamLibrary.")
                return EXIT_OK_NO_UPDATES
            if args.language:
                explicit_lang = _validate_steam_language(args.language)
                for app in apps:
                    app.explicit_language = explicit_lang

        steamcmd_bin, _steamcmd_root_hint, steam_user = _resolve_steamcmd_and_user(args)

        if install_ids is not None:
            apps, dlcs_by_parent, prefetched_info = resolve_install_targets(
                steamapps_dir=steamapps_dir,
                install_ids=install_ids,
                default_branch=args.branch,
                check_method=args.check_method,
                steamcmd_bin=steamcmd_bin,
                steam_user=steam_user,
                platform=args.platform,
                exclude_appids=exclude_ids,
                explicit_branch=bool(getattr(args, "branch_explicit", False)),
                beta_password=beta_password,
                language=args.language,
            )
            if not apps:
                print("[INFO] No AppIDs left to install after filtering.")
                return EXIT_OK_NO_UPDATES

        results = evaluate_updates(
            apps=apps,
            check_method=args.check_method,
            steamcmd_bin=steamcmd_bin,
            steam_user=steam_user,
            platform=args.platform,
            prefetched_info=prefetched_info,
            requested_dlcs_by_parent=dlcs_by_parent,
        )
        print_status_table(results)

        if install_ids is not None and args.validate and not args.check_only:
            for r in results:
                if not r.needs_update:
                    r.needs_update = True
                    r.reason = "validate requested"

        outdated = [r for r in results if r.needs_update]
        unavailable_count = sum(1 for r in results if r.remote_buildid is None)
        up_to_date_count = len(results) - len(outdated) - sum(
            1 for r in results if not r.needs_update and r.remote_buildid is None
        )
        print(
            f"[SUMMARY] Total: {len(results)} | Up-to-date: {up_to_date_count} | "
            f"Needs update: {len(outdated)} | Unavailable: {unavailable_count}"
        )

        if not outdated:
            if unavailable_count == len(results):
                print(
                    "[ERROR] Could not retrieve remote buildid for any installed game "
                    "(check network connectivity or SteamCMD login).",
                    file=sys.stderr,
                )
                return EXIT_ERROR
            print("[INFO] All Steam games are already up-to-date.")
            return EXIT_OK_NO_UPDATES

        if args.check_only:
            print("[INFO] --check-only enabled; skipping downloads.")
            return EXIT_OUTDATED_CHECK_ONLY if args.fail_on_outdated else EXIT_OK_NO_UPDATES

        if steamcmd_bin is None:
            steamcmd_bin = find_steamcmd_binary(args.steamcmd)
        steamcmd_root = resolve_steamcmd_root(steamcmd_bin, args.steamcmd_root)

        staging = DownloadStaging(
            steamapps_dir,
            Path(args.download_staging).expanduser() if args.download_staging else None,
        )
        update_ok = False
        succeeded: list[CheckResult] = []
        try:
            staging.prepare()
            succeeded, failed = update_outdated_apps(
                steamcmd_bin=steamcmd_bin,
                steamcmd_root=steamcmd_root,
                steamapps_dir=steamapps_dir,
                outdated=outdated,
                steam_user=steam_user,
                platform=args.platform,
                validate=args.validate,
            )
            update_ok = not failed
        finally:
            staging.finalize(
                success=update_ok,
                appids=[item.app.appid for item in succeeded],
            )

        print(
            f"\n[RESULT] Updated successfully: {len(succeeded)}/{len(outdated)} | "
            f"Failed: {len(failed)}"
        )
        if failed:
            for item, err_msg in failed:
                print(
                    f"  - [FAIL] {item.app.name} (AppID {item.app.appid}): {err_msg}",
                    file=sys.stderr,
                )
            return EXIT_ERROR

        return args.changed_exit_code if (args.changed_exit_code and install_ids is None) else EXIT_OK_UPDATED

    except (SystemExit, KeyboardInterrupt) as exc:
        code = exc.code if isinstance(exc, SystemExit) and isinstance(exc.code, int) else 130
        print(f"\n[WARN] Interrupted by signal (exit={code}); aborting cleanly.", file=sys.stderr)
        return code if code else 143
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        try:
            signal.signal(signal.SIGTERM, prev_sigterm)
            if prev_sighup is not None:
                signal.signal(signal.SIGHUP, prev_sighup)
        except (ValueError, OSError):
            pass
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fp.close()


if __name__ == "__main__":
    sys.exit(main())
