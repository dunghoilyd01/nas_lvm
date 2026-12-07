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
from dataclasses import dataclass
import errno
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any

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


@dataclass
class CheckResult:
    app: InstalledApp
    remote_buildid: str | None
    source: str
    needs_update: bool
    reason: str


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

    def parse_mapping(stop_on_brace: bool) -> dict[str, Any]:
        nonlocal pos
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
                parse_mapping(stop_on_brace=True)
                continue

            pos += 1
            if pos >= total:
                break

            nxt_kind, nxt_val = tokens[pos]
            if nxt_kind == "LBRACE":
                pos += 1
                sub = parse_mapping(stop_on_brace=True)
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

    return parse_mapping(stop_on_brace=False)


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


def extract_app_vdf_blocks(raw_output: str, target_appids: set[str]) -> dict[str, str]:
    """
    Extract top-level `"<appid>" { ... }` VDF blocks from SteamCMD's `app_info_print` output.
    Uses column-0 anchoring and quote-aware balanced brace matching so nested depot/DLC
    sub-blocks matching another appid and braces inside strings never break parsing.
    """
    text = strip_ansi(raw_output)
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
                                or '"depots"' not in prev.lower()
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
    raw = acf_path.read_text(encoding="utf-8", errors="replace")
    data = parse_vdf(raw)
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

    user_cfg = get_ci(app_state, "UserConfig", {})
    mounted_cfg = get_ci(app_state, "MountedConfig", {})
    branch = (
        _as_str(get_ci(user_cfg, "BetaKey"))
        or _as_str(get_ci(mounted_cfg, "BetaKey"))
        or "public"
    )

    had_override = bool(
        get_ci(user_cfg, "platform_override_dest")
        or get_ci(user_cfg, "platform_override_source")
        or get_ci(mounted_cfg, "platform_override_dest")
        or get_ci(mounted_cfg, "platform_override_source")
    )

    return InstalledApp(
        appid=appid,
        name=name,
        installdir=installdir,
        local_buildid=buildid,
        state_flags=state_flags,
        branch=branch,
        manifest_path=acf_path,
        had_platform_override=had_override,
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
    except OSError:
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
            except OSError:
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
            except OSError:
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
    if any(ch in value for ch in ("\n", "\r", "\x00")):
        raise ValueError(f"Invalid {field_name}: contains newline or NUL character")
    return value


STEAMCMD_LOGIN_ERROR_MARKERS = (
    "Invalid Password",
    "Steam Guard code",
    "Two-factor code",
    "Cached credentials not found",
    "Login Failure",
    "FAILED login with result code",
    "FAILED (Invalid Password)",
    "FAILED (Rate Limit Exceeded)",
    "FAILED (Account Logon Denied)",
    "FAILED (Two-factor code mismatch)",
)


def _detect_login_error(cleaned_output: str) -> str | None:
    """Detect SteamCMD login errors in non-VDF console output."""
    first_block = re.search(r'(?:^|\n)"\d+"[ \t]*\n\{', cleaned_output)
    prefix = cleaned_output[: first_block.start()] if first_block else cleaned_output
    for marker in STEAMCMD_LOGIN_ERROR_MARKERS:
        if marker in prefix:
            return marker
    return None


def run_steamcmd_pty(
    steamcmd_bin: Path,
    runscript_lines: list[str],
    stream_output: bool = False,
    timeout_sec: int | None = None,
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
    start_time = time.monotonic()
    proc: subprocess.Popen[bytes] | None = None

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

        decoder = (
            codecs.getincrementaldecoder("utf-8")(errors="replace")
            if stream_output
            else None
        )

        while True:
            if timeout_sec is not None:
                remaining = timeout_sec - (time.monotonic() - start_time)
                if remaining <= 0:
                    _terminate_process_group(proc)
                    raise TimeoutError(f"SteamCMD timed out after {timeout_sec}s")
                wait_timeout = min(1.0, remaining)
            else:
                wait_timeout = 1.0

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
                chunks.append(data)
                if decoder is not None:
                    text = decoder.decode(data, final=False)
                    if text:
                        sys.stdout.write(text)
                        sys.stdout.flush()
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                # Linux raises EIO on PTY master EOF when child closes slave fd
                break

        if decoder is not None:
            tail = decoder.decode(b"", final=True)
            if tail:
                sys.stdout.write(tail)
                sys.stdout.flush()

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

    output = b"".join(chunks).decode("utf-8", errors="replace")
    return ret, output


# ---------------------------------------------------------------------------
# Remote BuildID Lookup (SteamCMD + Optional Web API Fallback)
# ---------------------------------------------------------------------------


def extract_branch_buildid_from_appinfo(
    app_node: dict[str, Any], branch: str
) -> str | None:
    """Extract depots.branches.<branch>.buildid from parsed appinfo dictionary."""
    depots = get_ci(app_node, "depots")
    branches = get_ci(depots, "branches")
    branch_info = get_ci(branches, branch)
    if not isinstance(branch_info, dict) and branch.lower() != "public":
        # Fallback if custom beta branch was removed upstream
        branch_info = get_ci(branches, "public")
    buildid = get_ci(branch_info, "buildid")
    if buildid is not None and str(buildid).strip().isdigit():
        return str(buildid).strip()
    return None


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

    _validate_runscript_arg(steam_user, "steam_user")
    _validate_runscript_arg(platform, "platform")

    lines = [
        "@ShutdownOnFailedCommand 0",
        "@NoPromptForPassword 1",
        f"@sSteamCmdForcePlatformType {platform}",
        f"login {steam_user}",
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
    login_err = _detect_login_error(cleaned)
    if login_err:
        raise RuntimeError(
            f"SteamCMD login failed ({login_err}) for user '{steam_user}'. "
            f"Run `{steamcmd_bin} +login {steam_user}` interactively once on the NAS to cache credentials."
        )

    target_ids = {app.appid for app in apps}
    vdf_blocks = extract_app_vdf_blocks(raw_output, target_ids)

    results: dict[str, str] = {}
    branch_by_id = {app.appid: app.branch for app in apps}

    for appid, block_text in vdf_blocks.items():
        parsed = parse_vdf(block_text)
        app_node = get_ci(parsed, appid)
        if not isinstance(app_node, dict):
            continue
        bid = extract_branch_buildid_from_appinfo(app_node, branch_by_id[appid])
        if bid:
            results[appid] = bid

    if not results:
        snippet = cleaned.strip()[-600:]
        raise RuntimeError(
            f"SteamCMD exited with code {ret} and returned no app info.\nOutput tail:\n{snippet}"
        )

    return results


def fetch_buildid_via_webapi(appid: str, branch: str, timeout_sec: int = 15) -> str | None:
    """Query api.steamcmd.net/v1/info/<appid> for public/branch buildid."""
    url = f"https://api.steamcmd.net/v1/info/{appid}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "SteamLibrary-NAS-Updater/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None

    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    app_node = data.get(str(appid))
    if not isinstance(app_node, dict):
        return None
    return extract_branch_buildid_from_appinfo(app_node, branch)


def evaluate_updates(
    apps: list[InstalledApp],
    check_method: str,
    steamcmd_bin: Path | None,
    steam_user: str,
    platform: str,
) -> list[CheckResult]:
    """Compare all installed apps against remote Steam buildids."""
    remote_map: dict[str, tuple[str, str]] = {}

    if check_method in ("auto", "steamcmd"):
        if steamcmd_bin is None:
            if check_method == "steamcmd":
                raise RuntimeError("SteamCMD binary is required for check_method=" + check_method)
            print(
                "[WARN] SteamCMD binary not found; falling back to api.steamcmd.net for version check...",
                file=sys.stderr,
            )
        else:
            print(f"[INFO] Querying Valve servers via SteamCMD for {len(apps)} installed game(s)...")
            try:
                sc_results = fetch_buildids_via_steamcmd(
                    steamcmd_bin=steamcmd_bin,
                    apps=apps,
                    steam_user=steam_user,
                    platform=platform,
                )
                for appid, bid in sc_results.items():
                    remote_map[appid] = (bid, "steamcmd")
            except (RuntimeError, TimeoutError) as exc:
                if check_method == "steamcmd":
                    raise
                print(
                    f"[WARN] SteamCMD check failed ({exc}); falling back to api.steamcmd.net...",
                    file=sys.stderr,
                )

    if check_method in ("auto", "webapi"):
        missing = [a for a in apps if a.appid not in remote_map]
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
                bid = fetch_buildid_via_webapi(app.appid, app.branch)
                if bid:
                    remote_map[app.appid] = (bid, "webapi")

    results: list[CheckResult] = []
    for app in apps:
        remote_entry = remote_map.get(app.appid)
        remote_bid = remote_entry[0] if remote_entry else None
        source = remote_entry[1] if remote_entry else "unavailable"

        # EAppState bitmask: 4 (FullyInstalled) or 68 (SharedOnly | FullyInstalled)
        if not is_clean_installed_state(app.state_flags):
            results.append(
                CheckResult(
                    app=app,
                    remote_buildid=remote_bid,
                    source=source,
                    needs_update=True,
                    reason=f"StateFlags={app.state_flags} (incomplete/pending update)",
                )
            )
        elif remote_bid is None:
            results.append(
                CheckResult(
                    app=app,
                    remote_buildid=None,
                    source=source,
                    needs_update=False,
                    reason="Remote buildid unavailable (skipped)",
                )
            )
        elif app.local_buildid != remote_bid:
            results.append(
                CheckResult(
                    app=app,
                    remote_buildid=remote_bid,
                    source=source,
                    needs_update=True,
                    reason=f"buildid {app.local_buildid} -> {remote_bid}",
                )
            )
        else:
            results.append(
                CheckResult(
                    app=app,
                    remote_buildid=remote_bid,
                    source=source,
                    needs_update=False,
                    reason="Up-to-date",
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


def snapshot_optional_file(path: Path) -> bytes | None:
    """Read file bytes if it exists so it can be restored after SteamCMD runs."""
    if path.is_file():
        return path.read_bytes()
    return None


def restore_optional_file(path: Path, original_bytes: bytes | None) -> None:
    """Restore original file bytes, or remove a newly created Linux file if none existed."""
    if original_bytes is not None:
        path.write_bytes(original_bytes)
    elif path.is_file():
        path.unlink()


def strip_injected_platform_override(acf_path: Path) -> None:
    """
    Remove `platform_override_dest` / `platform_override_source` lines injected by Linux
    SteamCMD so Windows Steam clients on the cloned LUNs see a clean Windows manifest.
    """
    if not acf_path.is_file():
        return
    raw = acf_path.read_bytes().decode("utf-8", errors="replace")
    cleaned = PLATFORM_OVERRIDE_LINE_RE.sub("", raw)
    if cleaned != raw:
        tmp_path = acf_path.with_name(f".{acf_path.name}.tmp")
        try:
            tmp_path.write_bytes(cleaned.encode("utf-8"))
            os.replace(tmp_path, acf_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise


def _resolve_post_update_manifest(steamapps_dir: Path, item: CheckResult) -> Path:
    """Prefer the canonical lowercase manifest path if SteamCMD created/updated it."""
    if item.app.manifest_path.is_file():
        return item.app.manifest_path
    canonical = steamapps_dir / f"appmanifest_{item.app.appid}.acf"
    if canonical.is_file():
        return canonical
    return item.app.manifest_path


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


def update_outdated_apps(
    steamcmd_bin: Path,
    steamcmd_root: Path,
    steamapps_dir: Path,
    outdated: list[CheckResult],
    steam_user: str,
    platform: str,
    validate: bool,
) -> tuple[list[CheckResult], list[tuple[CheckResult, str]]]:
    """Update all outdated apps in a single SteamCMD session and verify manifests on disk."""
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
    libfolder_vdf = library_root / "libraryfolder.vdf"
    libfolders_vdf = steamapps_dir / "libraryfolders.vdf"

    orig_libfolder = snapshot_optional_file(libfolder_vdf)
    orig_libfolders = snapshot_optional_file(libfolders_vdf)

    backup_steamapps = link_steamcmd_steamapps(steamcmd_root, steamapps_dir)

    lines = [
        "@ShutdownOnFailedCommand 0",
        "@NoPromptForPassword 1",
        f"@sSteamCmdForcePlatformType {platform}",
        "@sSteamCmdForcePlatformBitness 64",
        f"login {steam_user}",
        "app_info_update 1",
    ]

    for item in outdated:
        # Claim free/F2P licenses onto the updater account when a shared NAS game was
        # originally installed by a different PC's Steam account (LastOwner mismatch).
        if steam_user.lower() != "anonymous":
            lines.append(f"app_license_request {item.app.appid}")
        cmd_parts = ["app_update", item.app.appid]
        if item.app.branch and item.app.branch.lower() != "public":
            _validate_runscript_arg(item.app.branch, f"branch for AppID {item.app.appid}")
            cmd_parts.extend(["-beta", item.app.branch])
        if validate:
            cmd_parts.append("validate")
        lines.append(" ".join(cmd_parts))
        lines.append(f"app_status {item.app.appid}")

    lines.append("quit")

    print(f"\n[INFO] Updating {len(outdated)} game(s) via SteamCMD (target platform: {platform})...\n")
    try:
        _, raw_output = run_steamcmd_pty(
            steamcmd_bin=steamcmd_bin,
            runscript_lines=lines,
            stream_output=True,
            timeout_sec=None,
        )
    finally:
        # Preserve Windows libraryfolder(s).vdf so Linux paths never leak onto NTFS LUN
        restore_optional_file(libfolder_vdf, orig_libfolder)
        restore_optional_file(libfolders_vdf, orig_libfolders)

        for item in outdated:
            if not item.app.had_platform_override and platform.lower() == "windows":
                manifest_path = _resolve_post_update_manifest(steamapps_dir, item)
                strip_injected_platform_override(manifest_path)

        unlink_steamcmd_steamapps(steamcmd_root, steamapps_dir, backup_steamapps)

        if hasattr(os, "sync"):
            os.sync()

    cleaned_out = strip_ansi(raw_output)
    output_lines = cleaned_out.splitlines()
    login_err = _detect_login_error(cleaned_out)
    license_states = _extract_app_license_states(cleaned_out)
    succeeded: list[CheckResult] = []
    failed: list[tuple[CheckResult, str]] = []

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
        if is_clean_installed_state(refreshed.state_flags) and build_matches:
            succeeded.append(item)
        else:
            detail = (
                f"Post-update StateFlags={refreshed.state_flags}, "
                f"buildid={refreshed.local_buildid} (expected {item.remote_buildid or 'StateFlags=4'})"
            )
            lic_state = license_states.get(item.app.appid, "")
            if login_err:
                detail += f" [Login failed: {login_err}]"
            elif lic_state.lower() == "no license":
                detail += (
                    f" [No license on '{steam_user}' — paid/restricted game owned by another "
                    f"Steam account, or add free license in Steam / skip with --exclude-appids {item.app.appid}]"
                )
            elif any(
                f"App '{item.app.appid}'" in line and "No subscription" in line
                for line in output_lines
            ):
                detail += " [No subscription — check --steam-user account ownership]"
            failed.append((item, detail))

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
        default=os.environ.get("STEAM_LIBRARY_PATH"),
        help="Path to the mounted SteamLibrary folder (or set STEAM_LIBRARY_PATH).",
    )
    parser.add_argument(
        "--steam-user",
        default=os.environ.get("STEAM_USER") or "auto",
        help=(
            "Steam account username with cached credentials in SteamCMD, or 'auto' to "
            "detect the cached login from SteamCMD config.vdf (or set STEAM_USER; default: auto)."
        ),
    )
    parser.add_argument(
        "--steamcmd",
        default=os.environ.get("STEAMCMD_BIN"),
        help="Path to steamcmd.sh / steamcmd binary (auto-detected if omitted).",
    )
    parser.add_argument(
        "--steamcmd-root",
        default=os.environ.get("STEAMCMD_ROOT"),
        help="SteamCMD runtime root directory where its 'steamapps' symlink will be placed.",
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
        help="Comma-separated AppIDs to install (or update in-place) into this SteamLibrary.",
    )
    parser.add_argument(
        "--branch",
        default="public",
        help="Branch name used when installing a new AppID via --install (default: public).",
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
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if not args.library_path:
        parser.error("library_path is required (pass as positional argument or set STEAM_LIBRARY_PATH).")

    install_ids = parse_id_csv(args.install_appids)
    if install_ids is not None:
        bad_ids = [aid for aid in sorted(install_ids) if not aid.isdigit()]
        if bad_ids:
            parser.error(f"--install AppID(s) must be numeric, got: {', '.join(bad_ids)}")
        if args.appids:
            parser.error("Cannot combine --install with --appids.")

    lock_path = Path(args.lock_file).expanduser()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fp = lock_path.open("a+")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_fp.close()
        print(f"[ERROR] Another SteamLibrary updater instance holds {lock_path}. Exiting.", file=sys.stderr)
        return EXIT_ERROR

    try:
        steamapps_dir = resolve_steamapps_dir(
            Path(args.library_path).expanduser(),
            create_if_missing=(install_ids is not None),
        )
        print(f"[INFO] Scanning SteamLibrary manifests in: {steamapps_dir}")

        include_ids = install_ids if install_ids is not None else parse_id_csv(args.appids)
        apps = scan_installed_apps(
            steamapps_dir=steamapps_dir,
            include_appids=include_ids,
            exclude_appids=parse_id_csv(args.exclude_appids),
        )
        if install_ids is not None:
            existing_ids = {app.appid for app in apps}
            for aid in sorted(install_ids, key=int):
                if aid not in existing_ids:
                    apps.append(
                        InstalledApp(
                            appid=aid,
                            name=f"App {aid}",
                            installdir="",
                            local_buildid="0",
                            state_flags="0",
                            branch=args.branch,
                            manifest_path=steamapps_dir / f"appmanifest_{aid}.acf",
                            had_platform_override=False,
                        )
                    )
            apps.sort(key=lambda a: int(a.appid))

        if not apps:
            print("[INFO] No appmanifest_*.acf files matched in SteamLibrary.")
            return EXIT_OK_NO_UPDATES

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
                print(
                    f"[INFO] Using cached SteamCMD account '{steam_user}' "
                    f"(detected from {cfg_source})"
                )
            else:
                steam_user = "anonymous"
                print(
                    "[INFO] No cached SteamCMD login found; falling back to 'anonymous' "
                    "(run 'steamcmd +login <user> +quit' once for owned games)."
                )

        results = evaluate_updates(
            apps=apps,
            check_method=args.check_method,
            steamcmd_bin=steamcmd_bin,
            steam_user=steam_user,
            platform=args.platform,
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

        succeeded, failed = update_outdated_apps(
            steamcmd_bin=steamcmd_bin,
            steamcmd_root=steamcmd_root,
            steamapps_dir=steamapps_dir,
            outdated=outdated,
            steam_user=steam_user,
            platform=args.platform,
            validate=args.validate,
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

        return EXIT_OK_UPDATED

    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fp.close()


if __name__ == "__main__":
    sys.exit(main())
