#!/usr/bin/env python3
"""
Interactive Game Drive Manager (`manage_games.py`)

Safely mounts `vg_raid0/lv_game_master` on `/mnt/game_master` (after verifying
`tiny10` is STOPPED and acquiring the shared updater lock), gives you an
interactive menu to install or manage **Steam** and **HoYoPlay** games as
the configured non-root user (`NAS_RUN_AS_USER`), and ALWAYS cleanly flushes, unmounts `/mnt/game_master`, and
detaches `kpartx`/`losetup` partition mappings on exit (or Ctrl+C / SIGTERM / SIGHUP).

Optionally offers to refresh idle iSCSI thin clones (`lv_game_pc1..3`) via
`refresh_clones.py` after the master volume has been safely unmounted.
"""

from __future__ import annotations

import builtins
import getpass
import importlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

# Avoid writing root-owned __pycache__/*.pyc inside the user's repo when invoked via sudo
if os.geteuid() == 0:
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if str(SCRIPT_DIR / "steamcmd") not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR / "steamcmd"))
if str(SCRIPT_DIR / "hoyo_sophon") not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR / "hoyo_sophon"))

import clone_serving as cs
import nas_common as nc
import refresh_clones as rc_mod
import update_all_games as uag

steam_store: Any = nc.LazyModuleProxy("steam_store")
usl: Any = nc.LazyModuleProxy("update_steam_library")



# ---------------------------------------------------------------------------
# Subprocess & Network Discovery Helpers
# ---------------------------------------------------------------------------


_ACTIVE_STREAM_LOGGER: nc.RunLogger | None = None


def run_user_interactive(
    cmd: list[str],
    run_as_user: str,
    extra_env: dict[str, str] | None = None,
) -> int:
    """
    Run `cmd` as `run_as_user`, streaming to `_ACTIVE_STREAM_LOGGER` when running
    non-interactively or inheriting the live TTY for curses TUIs and prompts.
    """
    merged_extra = dict(extra_env or {})
    if _ACTIVE_STREAM_LOGGER is not None and not sys.stdout.isatty():
        merged_extra.setdefault("PYTHONUNBUFFERED", "1")
        wrapped_cmd, env = nc.build_user_command(
            cmd, run_as_user=run_as_user, extra_env=merged_extra
        )
        return nc.run_streaming(wrapped_cmd, _ACTIVE_STREAM_LOGGER, env=env)
    wrapped_cmd, env = nc.build_user_command(
        cmd, run_as_user=run_as_user, extra_env=merged_extra or None
    )
    proc = subprocess.run(wrapped_cmd, env=env, check=False)
    return proc.returncode


def search_steam_store(query: str, timeout_sec: int = 10) -> list[dict[str, Any]]:
    """Search Steam Store for matching games, returning [{appid, name, price}]."""
    try:
        items = steam_store.search_steam_store_simple(query, timeout_sec=timeout_sec)
    except steam_store.SteamStoreError:
        return []
    return [
        {
            "appid": item["appid"],
            "name": item["name"],
            "price": item["price"],
        }
        for item in items
    ]


_ORIG_OS_CHOWN = os.chown


def ensure_user_writable_dir(target_dir: Path, run_as_user: str) -> None:
    """
    Create `target_dir` (and any missing parents) and chown newly created directories
    to `run_as_user` when running as root so unprivileged installers can write cleanly
    on both NTFS and POSIX filesystems.
    """
    missing: list[Path] = []
    cur = target_dir
    while not cur.exists() and cur != cur.parent:
        missing.append(cur)
        cur = cur.parent

    target_dir.mkdir(parents=True, exist_ok=True)

    if os.geteuid() != 0 or not run_as_user or run_as_user == "root":
        return
    try:
        pw = pwd.getpwnam(run_as_user)
    except KeyError:
        return

    to_chown = list(reversed(missing))
    if target_dir not in to_chown:
        try:
            st = target_dir.lstat()
            if not stat.S_ISLNK(st.st_mode) and stat.S_ISDIR(st.st_mode) and st.st_uid == 0:
                to_chown.append(target_dir)
        except OSError:
            pass

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    for d in to_chown:
        try:
            st = d.lstat()
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                continue
            if os.chown is _ORIG_OS_CHOWN:
                fd = os.open(d, dir_flags)
                try:
                    os.fchown(fd, pw.pw_uid, pw.pw_gid)
                finally:
                    os.close(fd)
            else:
                os.chown(d, pw.pw_uid, pw.pw_gid)
        except OSError:
            pass


def fetch_hoyo_catalog_summary(regions: tuple[str, ...] = ("OSREL",)) -> list[tuple[str, str, str]]:
    """Best-effort fetch of live HoYoPlay catalog entries [(biz, name, version)]."""
    try:
        from hoyo_nas.api import HoyoApiClient, HoyoApiError
    except ImportError:
        return []

    client = HoyoApiClient()
    out: list[tuple[str, str, str]] = []
    for region in regions:
        try:
            entries = client.fetch_catalog([region])
        except (HoyoApiError, ValueError, OSError):
            continue
        for entry in entries:
            ver = entry.main_branch.tag if entry.main_branch else "-"
            out.append((entry.biz, entry.name, ver))
    return out


# ---------------------------------------------------------------------------
# Steam & HoYo Menu Flows
# ---------------------------------------------------------------------------


_ORIG_INPUT = builtins.input


def prompt_input(label: str, default: str = "") -> str:
    try:
        raw = input(label)
    except EOFError:
        return default
    cleaned = raw.strip()
    return cleaned if cleaned else default


def prompt_secret(label: str, default: str = "") -> str:
    """Prompt for a secret without echo on an interactive TTY, falling back to prompt_input."""
    if sys.stdin.isatty() and builtins.input is _ORIG_INPUT:
        try:
            raw = getpass.getpass(label)
        except EOFError:
            return default
        cleaned = raw.strip()
        return cleaned if cleaned else default
    return prompt_input(label, default)


def prompt_yes_no(label: str, default: bool = False) -> bool:
    hint = "[Y/n]" if default else "[y/N]"
    ans = prompt_input(f"{label} {hint}: ", "").lower()
    if not ans:
        return default
    return ans in ("y", "yes")


def _normalize_numeric_appid_list(raw: str) -> str | None:
    """Return deduplicated comma-separated numeric AppIDs if valid, else None."""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts or not all(p.isdigit() and int(p) > 0 for p in parts):
        return None
    deduped: list[str] = []
    seen: set[str] = set()
    for p in parts:
        if p not in seen:
            seen.add(p)
            deduped.append(p)
    return ",".join(deduped)


def _normalize_hoyo_target_list(raw: str) -> str | None:
    """Return deduplicated comma-separated HoYo biz/game IDs if valid, else None."""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        return None
    deduped: list[str] = []
    seen: set[str] = set()
    for p in parts:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", p):
            return None
        key = p.lower()
        if key not in seen:
            seen.add(key)
            deduped.append(p)
    return ",".join(deduped)


def resolve_steam_appid_interactive() -> str | None:
    """Prompt for numeric Steam AppID(s) (game or DLC) or search Steam Store by name."""
    while True:
        query = prompt_input(
            "\nEnter Steam AppID (game or DLC) or name to search (blank to cancel): "
        )
        if not query:
            return None
        normalized_ids = _normalize_numeric_appid_list(query)
        if normalized_ids is not None:
            return normalized_ids

        print(f"Searching Steam Store for '{query}'...")
        matches = search_steam_store(query)
        if not matches:
            print("No matches found (or network unavailable). Try entering the numeric AppID.")
            continue

        print("\nMatches:")
        for idx, item in enumerate(matches, start=1):
            print(f"  {idx}) {item['name']}  [AppID: {item['appid']}]  ({item['price']})")
        print("  0) Search again / cancel")

        pick = prompt_input("Select number (or enter AppID directly): ")
        if not pick or pick == "0":
            continue
        if pick.isdigit():
            num = int(pick)
            if 1 <= num <= len(matches):
                return matches[num - 1]["appid"]
            if len(pick) >= 3:
                return pick
        print("Invalid selection.")


def print_installed_steam_games(steam_dir: Path) -> list[usl.InstalledApp]:
    if not steam_dir.is_dir():
        print(f"  SteamLibrary directory does not exist yet: {steam_dir}")
        return []
    try:
        steamapps = usl.resolve_steamapps_dir(steam_dir)
        apps = usl.scan_installed_apps(steamapps)
    except Exception as exc:
        print(f"  Could not scan SteamLibrary: {exc}")
        return []

    if not apps:
        print("  No installed Steam games detected yet.")
        return []

    print(f"\nInstalled Steam games in {steamapps}:")
    is_clean = getattr(usl, "is_clean_installed_state", lambda s: s == "4")
    for app in apps:
        flag_note = "" if is_clean(app.state_flags) else f" [StateFlags={app.state_flags}]"
        dlcs = sorted(
            set(getattr(app, "mounted_optional_dlcs", ()))
            | set(getattr(app, "user_optional_dlcs", ()))
            | set(getattr(app, "installed_dlc_appids", ())),
            key=int,
        )
        dlc_note = f", dlcs={','.join(dlcs)}" if dlcs else ""
        print(
            f"  - {app.appid:<8} {app.name} "
            f"(branch={app.branch}, build={app.local_buildid}{dlc_note}){flag_note}"
        )
    return apps


def run_steam_install_cli(
    cfg: uag.OrchestratorConfig,
    steam_dir: Path,
    appid: str,
    branch: str | None = "public",
    validate: bool = False,
    beta_password: str = "",
    language: str | None = None,
) -> int:
    updater = cfg.repo_dir / "steamcmd" / "update_steam_library.py"
    ensure_user_writable_dir(steam_dir, cfg.run_as_user)
    cmd = [
        cfg.python_bin,
        str(updater),
        str(steam_dir),
        "--install",
        appid,
        "--steam-user",
        cfg.steam_user,
    ]
    if branch:
        cmd.extend(["--branch", branch])
    if validate:
        cmd.append("--validate")
    if language and str(language).strip().lower() not in ("", "auto", "default", "none"):
        cmd.extend(["--language", str(language).strip().lower()])
    extra_env: dict[str, str] = {}
    if beta_password:
        extra_env["STEAM_BETA_PASSWORD"] = beta_password
    staging = nc.resolve_env_value("STEAM_DOWNLOAD_STAGING", "")
    if staging:
        extra_env["STEAM_DOWNLOAD_STAGING"] = staging
    return run_user_interactive(
        cmd, run_as_user=cfg.run_as_user, extra_env=extra_env or None
    )


def fetch_steam_branches_best_effort(
    appid: str,
    cfg: uag.OrchestratorConfig | None = None,
) -> dict[str, Any] | None:
    """Best-effort lookup of available branches/builds for a Steam AppID."""
    first_id = next((p.strip() for p in str(appid or "").split(",") if p.strip().isdigit()), "")
    if not first_id or int(first_id) <= 0:
        return None

    web_res: dict[str, Any] | None = None
    try:
        web_res = steam_store.fetch_steam_game_branches(first_id)
        if web_res.get("branches"):
            return web_res
    except (steam_store.SteamStoreError, ValueError, OSError):
        web_res = None

    if cfg is not None:
        updater = cfg.repo_dir / "steamcmd" / "update_steam_library.py"
        if updater.is_file():
            cmd = [
                cfg.python_bin,
                str(updater),
                "--list-branches",
                first_id,
                "--check-method",
                "steamcmd",
                "--steam-user",
                cfg.steam_user,
                "--json",
            ]
            try:
                wrapped, env = nc.build_user_command(cmd, run_as_user=cfg.run_as_user)
                res = nc.run_capture(wrapped, env=env, timeout=30)
                if res.returncode == 0 and res.stdout.strip():
                    parsed = json.loads(res.stdout)
                    if isinstance(parsed, dict) and parsed.get("branches"):
                        return parsed
            except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError):
                pass

    return web_res


def select_steam_branch_interactive(
    appid: str,
    default_branch: str = "public",
    *,
    cfg: uag.OrchestratorConfig | None = None,
    current_branch: str | None = None,
    current_buildid: str | None = None,
    info: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Display available branches/builds when reachable and prompt for branch (+ optional password)."""
    if info is None:
        info = fetch_steam_branches_best_effort(appid, cfg=cfg)
    branches: list[dict[str, Any]] = list(info.get("branches") or []) if info else []

    if branches:
        resolved_id = info.get("resolved_appid", appid) if info else appid
        game_name = (info.get("game_name") or f"AppID {resolved_id}") if info else f"AppID {resolved_id}"
        print(f"\nAvailable branches/builds for {game_name} (AppID {resolved_id}):")
        for warn in (info.get("warnings") or []) if info else []:
            print(f"[WARN] {warn}")
        for idx, b in enumerate(branches, start=1):
            bid = b.get("buildid") or "N/A"
            meta_parts = [f"build {bid}"]
            if b.get("description"):
                meta_parts.append(str(b["description"]))
            if b.get("updated_utc"):
                meta_parts.append(str(b["updated_utc"]))
            if b.get("pwdrequired"):
                meta_parts.append("password required")
            cur_note = ""
            if current_branch and str(b.get("name", "")).lower() == current_branch.lower():
                cur_note = (
                    f"  * current (local build {current_buildid})"
                    if current_buildid
                    else "  * current"
                )
            print(f"  {idx}) {b['name']:<20} [{', '.join(meta_parts)}]{cur_note}")

        raw = prompt_input(
            f"Select branch number or enter branch name [{default_branch}]: ",
            default_branch,
        )
        if (
            raw.isdigit()
            and 1 <= int(raw) <= len(branches)
            and not any(str(b.get("name", "")) == raw for b in branches)
        ):
            chosen = str(branches[int(raw) - 1]["name"])
        else:
            chosen = raw
    else:
        chosen = prompt_input(f"Branch [{default_branch}]: ", default_branch)

    beta_password = ""
    matched = next(
        (b for b in branches if str(b.get("name", "")).lower() == chosen.lower()),
        None,
    )
    if matched and matched.get("pwdrequired"):
        prompt_text = f"Beta password for '{chosen}' (blank if cached): "
        beta_password = prompt_secret(prompt_text, "")

    return chosen, beta_password


_STEAM_LANGUAGE_LABELS = {
    "english": "English",
    "japanese": "Japanese",
    "koreana": "Korean",
    "tchinese": "Traditional Chinese",
    "schinese": "Simplified Chinese",
    "russian": "Russian",
    "french": "French",
    "german": "German",
    "spanish": "Spanish",
    "latam": "Latin American Spanish",
    "italian": "Italian",
    "portuguese": "Portuguese",
    "brazilian": "Brazilian Portuguese",
    "polish": "Polish",
    "turkish": "Turkish",
    "thai": "Thai",
    "vietnamese": "Vietnamese",
    "ukrainian": "Ukrainian",
    "czech": "Czech",
    "dutch": "Dutch",
    "swedish": "Swedish",
    "danish": "Danish",
    "finnish": "Finnish",
    "norwegian": "Norwegian",
    "hungarian": "Hungarian",
    "romanian": "Romanian",
    "bulgarian": "Bulgarian",
    "greek": "Greek",
    "arabic": "Arabic",
}


def _format_steam_language_label(language: str) -> str:
    cleaned = str(language or "").strip().lower()
    return _STEAM_LANGUAGE_LABELS.get(cleaned, cleaned.title() or cleaned)


def _format_size_gib(num_bytes: int) -> str:
    if num_bytes <= 0:
        return ""
    return f"{num_bytes / (1024 ** 3):.1f} GiB"


def select_steam_language_interactive(
    appid: str,
    *,
    cfg: uag.OrchestratorConfig | None = None,
    info: dict[str, Any] | None = None,
) -> str:
    """
    Let the user pick a depot language for games that split content by language.

    Returns the chosen language (English when the prompt is left blank), or ""
    for "auto" to let the updater pick a depot the Steam account actually owns.
    """
    if info is None:
        info = fetch_steam_branches_best_effort(appid, cfg=cfg)
    if not info:
        return ""

    requires_language = bool(info.get("requires_language"))
    languages = [
        str(lang).strip().lower()
        for lang in (info.get("languages") or [])
        if str(lang).strip()
    ]
    depots = [
        entry
        for entry in (info.get("language_depots") or [])
        if isinstance(entry, dict) and str(entry.get("language") or "").strip()
    ]

    depot_languages = {
        str(entry.get("language") or "").strip().lower() for entry in depots
    }
    depot_languages.discard("")

    if len(depot_languages) >= 2:
        prompt_languages = set(depot_languages)
    elif requires_language and depot_languages:
        only = sorted(depot_languages)[0]
        print(f"[INFO] Only one depot language is available for AppID {appid}: {only}.")
        return only
    elif requires_language and len(languages) >= 2:
        # Fallback when appinfo has language names but no per-depot config.
        prompt_languages = set(languages)
    elif requires_language and len(languages) == 1:
        only = languages[0]
        print(f"[INFO] Only one depot language is available for AppID {appid}: {only}.")
        return only
    else:
        # No separate language depots (all content shares an untagged depot).
        return ""

    by_language: dict[str, dict[str, Any]] = {}
    for entry in depots:
        lang = str(entry.get("language") or "").strip().lower()
        if lang and lang not in by_language:
            by_language[lang] = entry
    for lang in prompt_languages:
        by_language.setdefault(lang, {"language": lang, "depot": None, "size": 0})

    ordered = sorted(by_language.values(), key=lambda entry: str(entry["language"]))
    if not ordered:
        return ""

    resolved_id = info.get("resolved_appid") or appid
    game_name = info.get("game_name") or f"AppID {resolved_id}"

    print(f"\nAvailable depot languages for {game_name} (AppID {resolved_id}):")
    for idx, entry in enumerate(ordered, start=1):
        lang = str(entry["language"])
        depot = entry.get("depot")
        details: list[str] = []
        if depot:
            details.append(f"depot {depot}")
        size_text = _format_size_gib(int(entry.get("size") or 0))
        if size_text:
            details.append(size_text)
        suffix = f"  [{', '.join(details)}]" if details else ""
        print(f"  {idx}) {_format_steam_language_label(lang):<24}{suffix}")

    hint = (
        "blank = English by default; 'auto' = pick a depot licensed to your account"
        if requires_language
        else "blank = English by default; 'auto' = keep the default language"
    )
    raw = prompt_input(f"Select depot language ({hint}): ", "").strip().lower()
    if not raw:
        return "english" if "english" in by_language else str(ordered[0]["language"])
    if raw in ("a", "auto"):
        return ""
    if raw.isdigit():
        num = int(raw)
        if 1 <= num <= len(ordered):
            return str(ordered[num - 1]["language"])
        depot_hit = next(
            (entry for entry in ordered if str(entry.get("depot") or "") == raw),
            None,
        )
        if depot_hit is not None:
            return str(depot_hit["language"])
        print(f"Invalid language number: {raw}.")
        return ""
    if raw in by_language:
        return raw
    print(
        f"Unknown language '{raw}'. Available: "
        f"{', '.join(str(entry['language']) for entry in ordered)}."
    )
    return ""


def browse_f2p_steam_interactive() -> str | None:
    """Interactively browse or filter Free-to-Play Steam games with pagination."""
    query = prompt_input(
        "\nFilter Free-to-Play Steam games by name (blank = popular F2P, 'q' to cancel): "
    )
    if query.lower() == "q":
        return None

    start = 0
    page_size = 15
    while True:
        label = f"'{query}'" if query else "popular Free-to-Play games"
        print(f"Fetching {label} from Steam Store...")
        try:
            res = steam_store.browse_steam_games(
                query=query,
                free_only=True,
                sort="popular",
                start=start,
                count=page_size,
            )
        except (steam_store.SteamStoreError, ValueError) as exc:
            print(f"Could not load Steam Store catalog: {exc}")
            return None

        items = res.get("items") or []
        if not items:
            print("No Free-to-Play matches found.")
            return None

        page_num = (start // page_size) + 1
        print(f"\nFree-to-Play Steam Games (Page {page_num}, total {res.get('total_count', len(items))}):")
        for idx, item in enumerate(items, start=1):
            review = f" — {item['review_summary']}" if item.get("review_summary") else ""
            print(f"  {idx}) {item['name']}  [AppID: {item['appid']}]  ({item['price']}{review})")
        if res.get("has_more"):
            print("  n) Next page")
        if start > 0:
            print("  p) Previous page")
        print("  0) Cancel")

        pick = prompt_input("Select number (or enter AppID directly): ")
        if not pick or pick == "0":
            return None
        if pick.lower() == "n" and res.get("has_more"):
            start += page_size
            continue
        if pick.lower() == "p" and start > 0:
            start = max(0, start - page_size)
            continue
        if pick.isdigit():
            num = int(pick)
            if 1 <= num <= len(items):
                return str(items[num - 1]["appid"])
            if len(pick) >= 3:
                return pick
        print("Invalid selection.")


def _installed_dlc_ids(app: usl.InstalledApp) -> list[str]:
    return sorted(
        set(getattr(app, "mounted_optional_dlcs", ()))
        | set(getattr(app, "user_optional_dlcs", ()))
        | set(getattr(app, "installed_dlc_appids", ())),
        key=int,
    )


def _select_free_dlcs_interactive_with_parent(
    installed: list[usl.InstalledApp],
) -> tuple[str, usl.InstalledApp | None] | None:
    """Interactively pick Free DLCs and return `(appid_csv, installed_parent_or_None)`."""
    if installed:
        print("\nInstalled Steam games:")
        for idx, app in enumerate(installed, start=1):
            print(f"  {idx}) {app.name}  [AppID: {app.appid}]")
        raw = prompt_input("Select installed game number or enter any parent AppID (blank to cancel): ")
    else:
        raw = prompt_input("\nEnter parent Steam AppID (blank to cancel): ")

    if not raw or not raw.isdigit():
        if raw:
            print("Parent selection must be numeric.")
        return None

    parent_app: usl.InstalledApp | None = None
    num = int(raw)
    if installed and 1 <= num <= len(installed):
        parent_app = installed[num - 1]
        parent_appid = parent_app.appid
    else:
        parent_appid = raw
        for app in installed:
            if app.appid == parent_appid:
                parent_app = app
                break

    installed_dlcs = _installed_dlc_ids(parent_app) if parent_app is not None else []
    print(f"Checking Free DLCs for AppID {parent_appid}...")
    try:
        res = steam_store.fetch_steam_game_dlcs(
            parent_appid,
            free_only=True,
            installed_dlcs=installed_dlcs,
        )
    except (steam_store.SteamStoreError, ValueError) as exc:
        print(f"Failed to fetch DLCs for AppID {parent_appid}: {exc}")
        return None

    for warn in res.get("warnings") or []:
        print(f"[WARN] {warn}")

    dlcs = res.get("dlcs") or []
    if not dlcs:
        print(
            f"No free DLCs found for {res.get('game_name', parent_appid)} "
            f"(checked {res.get('total_dlc_count', 0)} DLC entry/entries)."
        )
        return None

    print(f"\nFree DLCs for {res['game_name']} (AppID {res['appid']}):")
    for idx, dlc in enumerate(dlcs, start=1):
        tags: list[str] = [dlc["price"]]
        if dlc.get("installed"):
            tags.append("installed")
        if dlc.get("is_optional_dlc"):
            tags.append("optionaldlc")
        if dlc.get("windows_supported") is False or dlc.get("has_windows_depot") is False:
            tags.append("non-Windows/no depot")
        print(f"  {idx}) {dlc['name']}  [AppID: {dlc['appid']}]  ({', '.join(tags)})")

    pick = prompt_input(
        "Enter DLC numbers (e.g. 1,2), 'all' for uninstalled free DLCs, or blank to cancel: "
    )
    if not pick:
        return None

    selected_ids: list[str] = []
    seen: set[str] = set()
    if pick.lower() == "all":
        for dlc in dlcs:
            if (
                not dlc.get("installed")
                and dlc.get("windows_supported") is not False
                and dlc.get("has_windows_depot") is not False
            ):
                selected_ids.append(str(dlc["appid"]))
        if not selected_ids:
            print("All compatible Free DLCs are already installed.")
            return None
    else:
        for tok in pick.split(","):
            tok_c = tok.strip()
            if not tok_c.isdigit():
                print(f"Invalid DLC selection '{tok_c}'.")
                return None
            n = int(tok_c)
            if not (1 <= n <= len(dlcs)):
                print(f"DLC index {n} out of range 1..{len(dlcs)}.")
                return None
            aid = str(dlcs[n - 1]["appid"])
            if aid not in seen:
                seen.add(aid)
                selected_ids.append(aid)

    if not selected_ids:
        return None
    if parent_app is not None:
        return ",".join(selected_ids), parent_app
    return ",".join([parent_appid, *selected_ids]), None


def select_free_dlcs_interactive(installed: list[usl.InstalledApp]) -> str | None:
    """Interactively pick Free DLCs for an installed or remote Steam game."""
    res = _select_free_dlcs_interactive_with_parent(installed)
    return res[0] if res is not None else None


def _record_session_change(session_state: dict[str, bool] | None) -> None:
    if session_state is not None:
        session_state["changed"] = True


def _finalize_master_mutation(
    cfg: uag.OrchestratorConfig,
    logger: nc.RunLogger,
    *,
    changed: bool,
    updated_by: str,
    path_prefixes: tuple[str, ...],
    raise_on_quiesce_error: bool = True,
) -> None:
    """Verify master quiescence and bump master gen (+ ZFS @gen snapshot) if changed."""
    try:
        cs.verify_master_quiescent(cfg)
        logger.log(f"[SAFE] Verified {cfg.master_dev_path} is unmounted and closed.")
    except nc.SafetyAbortError as exc:
        if raise_on_quiesce_error:
            raise RuntimeError(f"Master volume did not quiesce cleanly: {exc}") from exc
        logger.log(f"[WARN] Master volume did not quiesce cleanly after interrupt: {exc}")
        return

    if not changed:
        return

    try:
        import merge_clone_changes as mcc

        new_ms = mcc.bump_master_for_paths(
            getattr(cfg, "clone_state_dir", None),
            updated_by=updated_by,
            path_prefixes=path_prefixes,
        )
        if nc.is_zfs_backend(getattr(cfg, "storage_backend", None)) and not getattr(
            cfg, "dry_run", False
        ):
            try:
                import zfs_backend as zb

                m_gen = int((new_ms or {}).get("master_gen", 0))
                if not m_gen:
                    m_gen = int(
                        mcc.get_master_state(getattr(cfg, "clone_state_dir", None)).get(
                            "master_gen", 0
                        )
                    )
                zb.ensure_master_generation_snapshot(
                    zb.zvol_dataset_name(cfg.vg, cfg.master_lv),
                    generation=m_gen,
                    logger=logger,
                    dry_run=False,
                )
            except Exception as exc:
                logger.log(f"[ZFS][WARN] Could not create post-update @gen snapshot: {exc}")
    except Exception as exc:
        logger.log(f"[WARN] Could not bump master gen after {updated_by}: {exc}")


def steam_menu(
    cfg: uag.OrchestratorConfig,
    mnt: Path,
    *,
    session_state: dict[str, bool] | None = None,
) -> bool:
    """Interactive SteamLibrary management submenu. Returns True if drive may have changed."""
    steam_dir = uag.resolve_case_insensitive_subdir(mnt, cfg.steam_subdir)
    updater = cfg.repo_dir / "steamcmd" / "update_steam_library.py"
    changed = False

    while True:
        print("\n--- SteamLibrary Manager ---")
        installed = print_installed_steam_games(steam_dir)
        print(
            "\n  1) Install a Steam game or DLC (by AppID or name search)\n"
            "  2) Update all outdated Steam games\n"
            "  3) Check for Steam updates (read-only)\n"
            "  4) Validate / repair an installed Steam game\n"
            "  5) Browse / search Free-to-Play Steam games\n"
            "  6) Browse & install Free DLCs for a Steam game\n"
            "  7) Switch branch / build for an installed Steam game\n"
            "  0) Back to main menu"
        )
        choice = prompt_input("Select option [0-7]: ")

        if choice in ("0", "q", "back"):
            return changed
        elif choice == "1":
            appid = resolve_steam_appid_interactive()
            if not appid:
                continue
            branch_info = fetch_steam_branches_best_effort(appid, cfg=cfg)
            branch, beta_password = select_steam_branch_interactive(
                appid, default_branch="public", cfg=cfg, info=branch_info
            )
            language = select_steam_language_interactive(
                appid, cfg=cfg, info=branch_info
            )
            validate = prompt_yes_no("Verify files (validate)?", default=False)
            rc = run_steam_install_cli(
                cfg,
                steam_dir,
                appid,
                branch=branch,
                validate=validate,
                beta_password=beta_password,
                language=language or None,
            )
            if rc == 0:
                changed = True
                _record_session_change(session_state)
            else:
                print(f"[WARN] Steam install exited with status {rc}.")
        elif choice == "2":
            staging_dir = nc.resolve_env_value("STEAM_DOWNLOAD_STAGING", "")
            extra_env = {"STEAM_DOWNLOAD_STAGING": staging_dir} if staging_dir else None
            rc = run_user_interactive(
                [cfg.python_bin, str(updater), str(steam_dir), "--steam-user", cfg.steam_user],
                run_as_user=cfg.run_as_user,
                extra_env=extra_env,
            )
            if rc == 0:
                changed = True
                _record_session_change(session_state)
        elif choice == "3":
            run_user_interactive(
                [
                    cfg.python_bin,
                    str(updater),
                    str(steam_dir),
                    "--steam-user",
                    cfg.steam_user,
                    "--check-only",
                ],
                run_as_user=cfg.run_as_user,
            )
        elif choice == "4":
            if not installed:
                continue
            pick = prompt_input("Enter AppID to validate/repair: ")
            if not pick.isdigit():
                print("AppID must be numeric.")
                continue
            matched_app = next((a for a in installed if a.appid == pick), None)
            if matched_app is None and 1 <= int(pick) <= len(installed):
                matched_app = installed[int(pick) - 1]
                appid = matched_app.appid
            else:
                appid = pick
            rc = run_steam_install_cli(
                cfg,
                steam_dir,
                appid,
                branch=matched_app.branch if matched_app else None,
                validate=True,
            )
            if rc == 0:
                changed = True
                _record_session_change(session_state)
        elif choice == "5":
            appid = browse_f2p_steam_interactive()
            if not appid:
                continue
            branch_info = fetch_steam_branches_best_effort(appid, cfg=cfg)
            branch, beta_password = select_steam_branch_interactive(
                appid, default_branch="public", cfg=cfg, info=branch_info
            )
            language = select_steam_language_interactive(
                appid, cfg=cfg, info=branch_info
            )
            validate = prompt_yes_no("Verify files (validate)?", default=False)
            rc = run_steam_install_cli(
                cfg,
                steam_dir,
                appid,
                branch=branch,
                validate=validate,
                beta_password=beta_password,
                language=language or None,
            )
            if rc == 0:
                changed = True
                _record_session_change(session_state)
            else:
                print(f"[WARN] Steam install exited with status {rc}.")
        elif choice == "6":
            dlc_selection = _select_free_dlcs_interactive_with_parent(installed)
            if not dlc_selection:
                continue
            appid, parent_app = dlc_selection
            if parent_app is not None:
                branch = parent_app.branch or ""
                beta_password = ""
            else:
                parent_appid = appid.split(",", 1)[0]
                branch, beta_password = select_steam_branch_interactive(
                    parent_appid, default_branch="public", cfg=cfg
                )
            validate = prompt_yes_no("Verify files (validate)?", default=False)
            rc = run_steam_install_cli(
                cfg,
                steam_dir,
                appid,
                branch=branch,
                validate=validate,
                beta_password=beta_password,
            )
            if rc == 0:
                changed = True
                _record_session_change(session_state)
            else:
                print(f"[WARN] Steam DLC install exited with status {rc}.")
        elif choice == "7":
            if not installed:
                print("  No installed Steam games detected yet.")
                continue
            print("\nInstalled Steam games:")
            for idx, app in enumerate(installed, start=1):
                print(
                    f"  {idx}) {app.name}  [AppID: {app.appid}]  "
                    f"(branch={app.branch}, build={app.local_buildid})"
                )
            pick = prompt_input("Select game number or enter AppID (blank to cancel): ")
            if not pick:
                continue
            if not pick.isdigit():
                print("Selection must be numeric.")
                continue
            num = int(pick)
            if 1 <= num <= len(installed) and not any(a.appid == pick for a in installed):
                selected_app: usl.InstalledApp | None = installed[num - 1]
            else:
                selected_app = next((a for a in installed if a.appid == pick), None)
            if selected_app is None:
                print(f"AppID {pick} is not currently installed.")
                continue
            branch, beta_password = select_steam_branch_interactive(
                selected_app.appid,
                default_branch=selected_app.branch,
                cfg=cfg,
                current_branch=selected_app.branch,
                current_buildid=selected_app.local_buildid,
            )
            validate = prompt_yes_no("Verify files (validate)?", default=True)
            rc = run_steam_install_cli(
                cfg,
                steam_dir,
                selected_app.appid,
                branch=branch,
                validate=validate,
                beta_password=beta_password,
            )
            if rc == 0:
                changed = True
                _record_session_change(session_state)
            else:
                print(f"[WARN] Steam branch switch exited with status {rc}.")
        else:
            print("Unknown option.")


def run_steam_uninstall_cli(
    cfg: uag.OrchestratorConfig,
    steam_dir: Path,
    appid: str,
) -> int:
    updater = cfg.repo_dir / "steamcmd" / "update_steam_library.py"
    cmd = [
        cfg.python_bin,
        str(updater),
        str(steam_dir),
        "--uninstall",
        appid,
    ]
    return run_user_interactive(cmd, run_as_user=cfg.run_as_user)


def run_hoyo_install_cli(
    cfg: uag.OrchestratorConfig,
    hoyo_dir: Path,
    biz_or_id: str,
    audio_langs: str | None = None,
    regions: str | None = None,
) -> int:
    updater = cfg.repo_dir / "hoyo_sophon" / "hoyo_nas_updater.py"
    ensure_user_writable_dir(hoyo_dir, cfg.run_as_user)
    cmd = [cfg.python_bin, str(updater), str(hoyo_dir), "--install", biz_or_id]
    if audio_langs:
        cmd.extend(["--audio", audio_langs])
    if regions:
        cmd.extend(["--regions", regions])
    return run_user_interactive(cmd, run_as_user=cfg.run_as_user)


def run_hoyo_uninstall_cli(
    cfg: uag.OrchestratorConfig,
    hoyo_dir: Path,
    biz_or_id: str,
    regions: str | None = None,
) -> int:
    updater = cfg.repo_dir / "hoyo_sophon" / "hoyo_nas_updater.py"
    cmd = [cfg.python_bin, str(updater), str(hoyo_dir), "--uninstall", biz_or_id, "--yes"]
    if regions:
        cmd.extend(["--regions", regions])
    return run_user_interactive(cmd, run_as_user=cfg.run_as_user)


def run_agl_install_cli(
    cfg: uag.OrchestratorConfig,
    mnt: Path,
    game_spec: str,
) -> int:
    updater = cfg.repo_dir / "agl_nas" / "agl_nas_updater.py"
    agl_root = uag.resolve_case_insensitive_subdir(mnt, cfg.agl_subdir)
    ensure_user_writable_dir(agl_root, cfg.run_as_user)
    cmd = [
        cfg.python_bin,
        str(updater),
        str(agl_root),
        "--install",
        game_spec,
    ]
    return run_user_interactive(cmd, run_as_user=cfg.run_as_user)


def run_agl_uninstall_cli(
    cfg: uag.OrchestratorConfig,
    mnt: Path,
    game_spec: str,
) -> int:
    updater = cfg.repo_dir / "agl_nas" / "agl_nas_updater.py"
    agl_root = uag.resolve_case_insensitive_subdir(mnt, cfg.agl_subdir)
    cmd = [
        cfg.python_bin,
        str(updater),
        str(agl_root),
        "--uninstall",
        game_spec,
        "--yes",
    ]
    return run_user_interactive(cmd, run_as_user=cfg.run_as_user)


def _normalize_agl_target_list(raw: str) -> str | None:
    from agl_nas.engine import AglEngineError, normalize_game_spec

    parts = [p.strip() for p in str(raw or "").split(",") if p.strip()]
    if not parts:
        return None
    normalized: list[str] = []
    try:
        for part in parts:
            game_id, edition = normalize_game_spec(part)
            normalized.append(f"{game_id}:{edition}" if edition else game_id)
    except AglEngineError:
        return None
    return ",".join(normalized)


def agl_menu(
    cfg: uag.OrchestratorConfig,
    mnt: Path,
    *,
    session_state: dict[str, bool] | None = None,
) -> bool:
    """Interactive Anime Games Launcher management submenu."""
    agl_root = uag.resolve_case_insensitive_subdir(mnt, cfg.agl_subdir)
    updater = cfg.repo_dir / "agl_nas" / "agl_nas_updater.py"
    changed = False

    while True:
        print(f"\n--- Anime Games Launcher (AGL) Manager ({agl_root}) ---")
        print(
            "  1) Install / update an AGL game (game_id[:edition])\n"
            "  2) Update / sync all installed AGL games\n"
            "  3) List / check AGL games (read-only)\n"
            "  0) Back to main menu"
        )
        choice = prompt_input("Select option [0-3]: ")
        if choice in ("0", "q", "back"):
            return changed
        if choice == "1":
            target = prompt_input(
                "Enter AGL game id (e.g. silver-palace or factorio:standard), or blank to cancel: "
            )
            if not target.strip():
                continue
            spec = _normalize_agl_target_list(target)
            if not spec:
                print("[ERROR] Invalid AGL game/edition identifier.")
                continue
            rc = run_agl_install_cli(cfg, mnt, spec)
            if rc == 0:
                changed = True
                _record_session_change(session_state)
        elif choice == "2":
            if not agl_root.is_dir():
                print(f"AGL directory does not exist yet: {agl_root}")
                continue
            rc = run_user_interactive(
                [cfg.python_bin, str(updater), "--cli", str(agl_root)],
                run_as_user=cfg.run_as_user,
            )
            if rc == 0:
                changed = True
                _record_session_change(session_state)
        elif choice == "3":
            rc = run_user_interactive(
                [cfg.python_bin, str(updater), "--list"],
                run_as_user=cfg.run_as_user,
            )
            if rc != 0:
                print(f"[WARN] AGL catalog check exited with status {rc}.")
        else:
            print("Unknown option.")


def hoyo_menu(
    cfg: uag.OrchestratorConfig,
    mnt: Path,
    *,
    session_state: dict[str, bool] | None = None,
) -> bool:
    """Interactive HoYoPlay management submenu. Returns True if drive may have changed."""
    hoyo_dir = uag.resolve_case_insensitive_subdir(mnt, cfg.hoyo_subdir)
    updater = cfg.repo_dir / "hoyo_sophon" / "hoyo_nas_updater.py"
    changed = False

    while True:
        print(f"\n--- HoYoPlay Manager ({hoyo_dir}) ---")
        print(
            "  1) Open HoYoPlay Interactive TUI (browse catalog, install, voice packs, uninstall)\n"
            "  2) Quick CLI install a HoYo game (e.g. nap_global, hk4e_global, hkrpg_global)\n"
            "  3) Update / sync all installed HoYo games\n"
            "  4) Check HoYo game status (read-only)\n"
            "  0) Back to main menu"
        )
        choice = prompt_input("Select option [0-4]: ")

        if choice in ("0", "q", "back"):
            return changed
        elif choice == "1":
            ensure_user_writable_dir(hoyo_dir, cfg.run_as_user)
            rc = run_user_interactive(
                [cfg.python_bin, str(updater), "--tui", str(hoyo_dir)],
                run_as_user=cfg.run_as_user,
            )
            changed = True
            _record_session_change(session_state)
            if rc != 0:
                print(f"[WARN] HoYoPlay TUI exited with status {rc}.")
        elif choice == "2":
            catalog = fetch_hoyo_catalog_summary()
            if catalog:
                print("\nAvailable HoYoPlay games (OSREL):")
                for idx, (biz, name, ver) in enumerate(catalog, start=1):
                    print(f"  {idx}) {name:<26} [{biz}]  v{ver}")
            target = prompt_input(
                "\nEnter number, biz ID (e.g. nap_global), or blank to cancel: "
            )
            if not target:
                continue
            if target.isdigit() and catalog:
                num = int(target)
                if 1 <= num <= len(catalog):
                    target = catalog[num - 1][0]
            audio = prompt_input(
                "Voice packs comma-separated (ja-jp, en-us, zh-cn, ko-kr) [ja-jp]: ",
                "ja-jp",
            )
            rc = run_hoyo_install_cli(cfg, hoyo_dir, target, audio_langs=audio)
            if rc == 0:
                changed = True
                _record_session_change(session_state)
        elif choice == "3":
            if not hoyo_dir.is_dir():
                print(f"HoYo directory does not exist yet: {hoyo_dir}")
                continue
            rc = run_user_interactive(
                [cfg.python_bin, str(updater), "--cli", str(hoyo_dir)],
                run_as_user=cfg.run_as_user,
            )
            if rc == 0:
                changed = True
                _record_session_change(session_state)
        elif choice == "4":
            if not hoyo_dir.is_dir():
                print(f"HoYo directory does not exist yet: {hoyo_dir}")
                continue
            run_user_interactive(
                [cfg.python_bin, str(updater), "--check-only", str(hoyo_dir)],
                run_as_user=cfg.run_as_user,
            )
        else:
            print("Unknown option.")


def fco_gpipe_menu(
    cfg: uag.OrchestratorConfig,
    mnt: Path,
    *,
    session_state: dict[str, bool] | None = None,
) -> bool:
    """Launch the TUI-only Garena GPipe FC Online tester anchored at `mnt`.

    Returns True if FC Online files on the mounted volume were modified.
    """
    tui_script = cfg.repo_dir / "fco" / "fco_gpipe_tui.py"
    if not tui_script.is_file():
        print(f"[ERROR] Missing FC Online GPipe TUI script: {tui_script}")
        return False
    cmd = [
        cfg.python_bin,
        str(tui_script),
        "--tui",
        "--browse-root",
        str(mnt),
        "--changed-exit-code",
        str(uag.CHANGED_EXIT_CODE),
    ]
    rc = run_user_interactive(cmd, run_as_user=cfg.run_as_user)
    if rc == uag.CHANGED_EXIT_CODE:
        _record_session_change(session_state)
        return True
    if rc != 0:
        print(f"[WARN] FC Online GPipe TUI exited with status {rc}.")
    return False


def interactive_main_menu(
    cfg: uag.OrchestratorConfig,
    mnt: Path,
    logger: nc.RunLogger,
    initial_area: str | None = None,
    *,
    session_state: dict[str, bool] | None = None,
) -> bool:
    """Top-level interactive menu while lv_game_master is safely mounted."""
    changed = False

    if initial_area == "steam":
        changed |= steam_menu(cfg, mnt, session_state=session_state)
    elif initial_area == "hoyo":
        changed |= hoyo_menu(cfg, mnt, session_state=session_state)
    elif initial_area == "agl":
        changed |= agl_menu(cfg, mnt, session_state=session_state)
    elif initial_area == "fco":
        changed |= fco_gpipe_menu(cfg, mnt, session_state=session_state)

    while True:
        pool_line = ""
        if nc.is_zfs_backend(getattr(cfg, "storage_backend", None)):
            import zfs_backend as zb

            zp = zb.query_pool_headroom(cfg.vg)
            if zp:
                free_gib = zp["free_bytes"] / (1024 ** 3)
                pool_line = (
                    f"\n  ZFS pool {zp['name']}: "
                    f"Cap={zp['cap_percent']:.1f}%, Free={free_gib:.1f} GiB, Health={zp['health']}"
                )
        else:
            pool_info = nc.get_lv_info(cfg.vg, cfg.thinpool_lv)
            if pool_info and pool_info.data_percent is not None:
                meta_s = (
                    f"{pool_info.metadata_percent:.2f}%"
                    if pool_info.metadata_percent is not None
                    else "N/A"
                )
                pool_line = (
                    f"\n  Thin pool {cfg.vg}/{cfg.thinpool_lv}: "
                    f"Data%={pool_info.data_percent:.2f}%, Meta%={meta_s}"
                )

        print(
            "\n============================================================\n"
            f"  NAS Game Drive Manager — Mounted at {mnt}"
            f"{pool_line}\n"
            "============================================================\n"
            f"  1) Steam Games     ({mnt / cfg.steam_subdir})\n"
            f"  2) HoYoPlay Games  ({mnt / cfg.hoyo_subdir})\n"
            "  3) Update All Steam + HoYo Games\n"
            "  4) FC Online (GPipe Torrent/CDN TUI — Testing)\n"
            f"  5) Anime Games Launcher / AGL ({mnt / cfg.agl_subdir})\n"
            "  0) Exit & Safely Unmount Drive"
        )
        choice = prompt_input("Select option [0-5]: ")

        if choice in ("0", "q", "quit", "exit"):
            break
        elif choice == "1":
            changed |= steam_menu(cfg, mnt, session_state=session_state)
        elif choice == "2":
            changed |= hoyo_menu(cfg, mnt, session_state=session_state)
        elif choice == "3":
            hoyo_res = uag.run_hoyo_update(cfg, mnt, logger)
            steam_res = uag.run_steam_update(cfg, mnt, logger)
            print(f"\nHoYo: {hoyo_res.status} ({hoyo_res.detail})")
            print(f"Steam: {steam_res.status} ({steam_res.detail})")
            if hoyo_res.status == "UPDATED" or steam_res.status == "UPDATED":
                changed = True
                _record_session_change(session_state)
        elif choice == "4":
            changed |= fco_gpipe_menu(cfg, mnt, session_state=session_state)
        elif choice == "5":
            changed |= agl_menu(cfg, mnt, session_state=session_state)
        else:
            print("Unknown option.")

    return changed


# ---------------------------------------------------------------------------
# Entrypoint & Safe Mount/Unmount Lifecycle
# ---------------------------------------------------------------------------


def build_arg_parser():
    import argparse

    parser = argparse.ArgumentParser(
        description=(
            "Safely mount lv_game_master, interactively install/manage Steam or HoYoPlay "
            "games, and guarantee clean unmount + partition teardown on exit."
        )
    )
    parser.add_argument(
        "--vg",
        default=nc.resolve_default_vg(),
        help=f"LVM VG (default: NAS_VG or {nc.DEFAULT_VG})",
    )
    parser.add_argument(
        "--master-lv",
        default=nc.resolve_default_master_lv(),
        help=f"Master LV (default: NAS_MASTER_LV or {nc.DEFAULT_MASTER_LV})",
    )
    parser.add_argument(
        "--thinpool",
        default=nc.resolve_default_thinpool_lv(),
        help=f"Thin pool LV (default: NAS_THINPOOL_LV or {nc.DEFAULT_THINPOOL_LV})",
    )
    parser.add_argument(
        "--clones",
        default=nc.resolve_default_clones_csv(),
        help=f"Comma-separated thin clones (default: NAS_CLONES or {','.join(nc.DEFAULT_CLONES)})",
    )
    parser.add_argument(
        "--mount-dir",
        default=nc.resolve_default_mount_dir(),
        help=f"Mountpoint (default: NAS_MOUNT_DIR or {nc.DEFAULT_MOUNT_DIR})",
    )
    parser.add_argument(
        "--hoyo-subdir",
        default=nc.resolve_default_hoyo_subdir(),
        help=f"HoYo folder inside master LV (default: NAS_HOYO_SUBDIR or {nc.DEFAULT_HOYO_SUBDIR})",
    )
    parser.add_argument(
        "--agl-subdir",
        default=nc.resolve_default_agl_subdir(),
        help=(
            "Anime Games Launcher data root inside master LV "
            f"(default: NAS_AGL_SUBDIR or {nc.DEFAULT_AGL_SUBDIR})"
        ),
    )
    parser.add_argument(
        "--steam-subdir",
        default=nc.resolve_default_steam_subdir(),
        help=f"SteamLibrary folder inside master LV (default: NAS_STEAM_SUBDIR or {nc.DEFAULT_STEAM_SUBDIR})",
    )
    parser.add_argument(
        "--vm-name",
        default=nc.resolve_default_vm_name(),
        help=f"Incus VM name that shares master LV (default: NAS_VM_NAME or {nc.DEFAULT_VM_NAME})",
    )
    parser.add_argument(
        "--run-as",
        default=nc.resolve_default_run_as(),
        help="Non-root user running SteamCMD & HoYoPlay (default: from .env NAS_RUN_AS_USER / auto-detected)",
    )
    parser.add_argument(
        "--steam-user",
        default=nc.resolve_env_value("STEAM_USER", "auto"),
        help="Steam account username or 'auto' (default: from .env STEAM_USER or 'auto')",
    )
    parser.add_argument(
        "--lock-file",
        default=nc.DEFAULT_LOCK_FILE,
        help=f"Shared lock file (default: {nc.DEFAULT_LOCK_FILE})",
    )
    parser.add_argument(
        "--lock-wait",
        type=float,
        default=None,
        help=(
            "Wait up to N seconds for the updater lock if busy (< 0 waits indefinitely; "
            "--process-queue defaults to 30s, other modes default to 0)"
        ),
    )

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--steam",
        action="store_true",
        help="Jump straight to the Steam management menu after mounting",
    )
    mode_group.add_argument(
        "--hoyo",
        action="store_true",
        help="Jump straight to the HoYoPlay management menu after mounting",
    )
    mode_group.add_argument(
        "--agl",
        action="store_true",
        help="Jump straight to the Anime Games Launcher (AGL) management menu after mounting",
    )
    mode_group.add_argument(
        "--fco",
        action="store_true",
        help="Jump straight to the FC Online GPipe TUI (testing) after mounting",
    )
    mode_group.add_argument(
        "--list-steam-branches",
        metavar="APPID",
        help="List available branches and build IDs for a Steam AppID (read-only, no mount needed)",
    )
    mode_group.add_argument(
        "--process-queue",
        action="store_true",
        help="Drain queued game install/uninstall/batch jobs inside one safe mount session",
    )
    parser.add_argument(
        "--queue-file",
        default=None,
        help="Optional path to the install queue JSON file (defaults to paired --lock-file queue)",
    )
    parser.add_argument(
        "--install-steam",
        metavar="APPID",
        help="Non-interactively install Steam game or DLC AppID(s) (comma-separated) into SteamLibrary",
    )
    parser.add_argument(
        "--uninstall-steam",
        metavar="APPID",
        help="Non-interactively uninstall Steam AppID(s) (comma-separated) from SteamLibrary",
    )
    parser.add_argument(
        "--install-hoyo",
        metavar="BIZ_OR_ID",
        help="Non-interactively install HoYo game(s) (comma-separated, e.g. nap_global,hkrpg_global)",
    )
    parser.add_argument(
        "--uninstall-hoyo",
        metavar="BIZ_OR_ID",
        help="Non-interactively uninstall HoYo game(s) (comma-separated, e.g. nap_global,hkrpg_global)",
    )
    parser.add_argument(
        "--install-agl",
        metavar="GAME[:EDITION]",
        help="Non-interactively install/update AGL game(s) (comma-separated, e.g. silver-palace,arknights:global)",
    )
    parser.add_argument(
        "--uninstall-agl",
        metavar="GAME",
        help="Non-interactively uninstall AGL game(s) (comma-separated)",
    )
    parser.add_argument(
        "--garena-action",
        choices=("install", "update", "verify", "repair"),
        default=None,
        help="Non-interactively install, update, verify (SHA-1), or repair FC Online via Garena GPipe",
    )
    parser.add_argument(
        "--garena-subdir",
        default=nc.resolve_default_garena_subdir(),
        help=f"Relative FC Online folder on master drive (default: NAS_GARENA_SUBDIR or {nc.DEFAULT_GARENA_SUBDIR})",
    )

    parser.set_defaults(branch_explicit=False)
    parser.add_argument(
        "--branch",
        default="public",
        action=usl._StoreExplicitBranch,
        help="Steam branch used with --install-steam (default: public)",
    )
    parser.add_argument(
        "--beta-password",
        default=None,
        help="Optional beta password for password-protected branches (or set STEAM_BETA_PASSWORD)",
    )
    parser.add_argument(
        "--beta-password-file",
        default=None,
        help="Path to a 0600 file containing the Steam beta password (read and unlinked immediately)",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Verify files when using --install-steam",
    )
    parser.add_argument(
        "--language",
        default=None,
        help="Steam depot language (e.g. english, japanese, tchinese) used with --install-steam",
    )
    parser.add_argument(
        "--audio",
        default="ja-jp",
        help="Voice pack(s) used with --install-hoyo (default: ja-jp)",
    )
    parser.add_argument(
        "--hoyo-regions",
        default=None,
        help="Comma-separated HoYoPlay regions (e.g. OSREL, CNREL, OSREL,CNREL)",
    )
    refresh_group = parser.add_mutually_exclusive_group()
    refresh_group.add_argument(
        "--refresh-clones",
        action="store_true",
        help="Automatically refresh idle PC clones after safely unmounting",
    )
    refresh_group.add_argument(
        "--no-refresh-clones",
        action="store_true",
        help="Skip prompting/refreshing PC clones after unmounting",
    )
    parser.add_argument(
        "--no-fstrim",
        action="store_true",
        help="Skip fstrim before unmounting",
    )
    return parser


def _consume_beta_password_file(raw_path: str | None) -> str | None:
    """Read a short-lived secret file without following symlinks and unlink it immediately."""
    if not raw_path:
        return None
    path = Path(raw_path)
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            chunks: list[bytes] = []
            remaining = 4096
            while remaining > 0:
                buf = os.read(fd, remaining)
                if not buf:
                    break
                chunks.append(buf)
                remaining -= len(buf)
        finally:
            os.close(fd)
        return b"".join(chunks).decode("utf-8", errors="replace").rstrip("\r\n")
    except OSError:
        return None
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def run_garena_action_cli(
    cfg: uag.OrchestratorConfig,
    mnt: Path,
    logger: nc.RunLogger,
    *,
    action: str,
    subdir: str,
) -> tuple[int, bool]:
    """Run Garena GPipe install/update/verify/repair on mounted `mnt`. Returns `(exit_code, changed)`."""
    script = cfg.repo_dir / "fco" / "fco_gpipe_tui.py"
    if not script.is_file():
        logger.log(f"[ERROR] Missing GPipe client script: {script}")
        return 1, False

    clean_subdir = nc.validate_relative_subdir(subdir, label="--garena-subdir")
    target_dir = uag._resolve_case_insensitive_relpath(mnt, clean_subdir)
    if action != "verify":
        ensure_user_writable_dir(target_dir, cfg.run_as_user)

    mode_flag = "--verify" if action == "verify" else ("--repair" if action == "repair" else "--sync")
    logger.log(f"=== [Garena] Starting {action} in {target_dir} ===")

    tmp_dir = Path(tempfile.mkdtemp(prefix="nas-garena-state-"))
    tmp_state = tmp_dir / "garena_state.json"
    try:
        if os.geteuid() == 0 and cfg.run_as_user and cfg.run_as_user != "root":
            try:
                uid, gid, _ = nc.lookup_user_info(cfg.run_as_user)
                os.chown(tmp_dir, uid, gid)
            except (KeyError, OSError):
                pass
        cmd = [
            cfg.python_bin,
            str(script),
            "--dir",
            str(target_dir),
            mode_flag,
            "--progress-markers",
            "--state-file",
            str(tmp_state),
            "--subdir",
            clean_subdir,
        ]
        if action != "verify":
            cmd.extend(["--changed-exit-code", str(uag.CHANGED_EXIT_CODE)])
        rc = run_user_interactive(
            cmd,
            run_as_user=cfg.run_as_user,
            extra_env={"PYTHONUNBUFFERED": "1"},
        )
        uag._persist_garena_state_from_temp(
            tmp_state, getattr(cfg, "clone_state_dir", None), logger
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if action == "verify":
        # Exit 0 = clean, exit 10 = repair/update needed (both are successful verification runs)
        if rc in (0, 10):
            return 0, False
        return rc, False
    if rc == uag.CHANGED_EXIT_CODE:
        return 0, True
    return rc, False


def _execute_selected_ops(
    cfg: uag.OrchestratorConfig,
    mnt: Path,
    logger: nc.RunLogger,
    selected_ops: list[tuple[str, str, str]],
    *,
    explicit_install_branch: str | None = None,
    validate: bool = False,
    beta_password: str = "",
    steam_language: str | None = None,
    audio_langs: str = "ja-jp",
    hoyo_regions: str | None = None,
    session_state: dict[str, bool] | None = None,
) -> tuple[int, bool]:
    """Execute one or more Steam/HoYo install or uninstall phases on mounted `mnt`."""
    rc = 0
    changed = False
    phase_results: list[tuple[str, int]] = []
    total_phases = len(selected_ops)
    for p_idx, (op_name, _op_type, op_ids) in enumerate(selected_ops, start=1):
        if total_phases > 1:
            logger.log(f"=== [Batch {p_idx}/{total_phases}] {op_name}: {op_ids} ===")
        if op_name == "uninstall-steam":
            steam_dir = uag.resolve_case_insensitive_subdir(mnt, cfg.steam_subdir)
            phase_rc = run_steam_uninstall_cli(cfg, steam_dir, op_ids)
        elif op_name == "uninstall-hoyo":
            hoyo_dir = uag.resolve_case_insensitive_subdir(mnt, cfg.hoyo_subdir)
            phase_rc = run_hoyo_uninstall_cli(cfg, hoyo_dir, op_ids, regions=hoyo_regions)
        elif op_name == "uninstall-agl":
            phase_rc = run_agl_uninstall_cli(cfg, mnt, op_ids)
        elif op_name == "install-steam":
            steam_dir = uag.resolve_case_insensitive_subdir(mnt, cfg.steam_subdir)
            install_kwargs: dict[str, Any] = {
                "branch": explicit_install_branch,
                "validate": validate,
                "beta_password": beta_password,
            }
            if steam_language:
                install_kwargs["language"] = steam_language
            phase_rc = run_steam_install_cli(cfg, steam_dir, op_ids, **install_kwargs)
        elif op_name == "install-agl":
            phase_rc = run_agl_install_cli(cfg, mnt, op_ids)
        else:  # install-hoyo
            hoyo_dir = uag.resolve_case_insensitive_subdir(mnt, cfg.hoyo_subdir)
            phase_rc = run_hoyo_install_cli(
                cfg,
                hoyo_dir,
                op_ids,
                audio_langs=audio_langs,
                regions=hoyo_regions,
            )
        phase_results.append((op_name, phase_rc))
        if phase_rc == 0:
            changed = True
            _record_session_change(session_state)
        elif rc == 0:
            rc = phase_rc
    if total_phases > 1:
        for op_name, phase_rc in phase_results:
            status_lbl = "OK" if phase_rc == 0 else f"FAILED (exit {phase_rc})"
            logger.log(f"  Batch | {op_name:<16} | {status_lbl}")
    return rc, changed


def _build_ops_for_queue_item(
    item: dict[str, Any],
) -> tuple[list[tuple[str, str, str]], dict[str, Any], str]:
    """Validate and expand a queued job dict into `(selected_ops, opts, error)`."""
    kind = str(item.get("kind") or "").strip().lower()
    params = item.get("params") if isinstance(item.get("params"), dict) else {}
    target_id = str(item.get("target_id") or "").strip()

    def _join_list(val: Any) -> str:
        if isinstance(val, list):
            return ",".join(str(x).strip() for x in val if str(x).strip())
        return str(val or "").strip()

    selected_ops: list[tuple[str, str, str]] = []
    if kind == "install-steam":
        raw_ids = _join_list(params.get("appids")) or target_id
        norm = _normalize_numeric_appid_list(raw_ids)
        if not norm:
            return [], {}, f"Invalid Steam AppID(s): {raw_ids!r}"
        selected_ops.append(("install-steam", "steam", norm))
    elif kind == "uninstall-steam":
        raw_ids = _join_list(params.get("appids")) or target_id
        norm = _normalize_numeric_appid_list(raw_ids)
        if not norm:
            return [], {}, f"Invalid Steam AppID(s): {raw_ids!r}"
        blocked = [aid for aid in norm.split(",") if aid in usl.SHARED_REDIST_APPIDS]
        if blocked:
            return (
                [],
                {},
                f"Refusing to uninstall Steamworks Common Redistributables (AppID {','.join(blocked)}).",
            )
        selected_ops.append(("uninstall-steam", "steam", norm))
    elif kind == "install-hoyo":
        raw_biz = _join_list(params.get("biz_list")) or target_id
        norm = _normalize_hoyo_target_list(raw_biz)
        if not norm:
            return [], {}, f"Invalid HoYoPlay game ID(s): {raw_biz!r}"
        selected_ops.append(("install-hoyo", "hoyo", norm))
    elif kind == "uninstall-hoyo":
        raw_biz = _join_list(params.get("biz_list")) or target_id
        norm = _normalize_hoyo_target_list(raw_biz)
        if not norm:
            return [], {}, f"Invalid HoYoPlay game ID(s): {raw_biz!r}"
        selected_ops.append(("uninstall-hoyo", "hoyo", norm))
    elif kind in ("install-agl", "uninstall-agl"):
        raw_agl = _join_list(params.get("agl_games")) or _join_list(params.get("game")) or target_id
        norm = _normalize_agl_target_list(raw_agl)
        if not norm:
            return [], {}, f"Invalid AGL game/edition spec: {raw_agl!r}"
        selected_ops.append((kind, "agl", norm))
    elif kind == "batch-manage":
        raw_us = _join_list(params.get("uninstall_steam"))
        if raw_us:
            norm_us = _normalize_numeric_appid_list(raw_us)
            if not norm_us:
                return [], {}, f"Invalid --uninstall-steam AppID(s): {raw_us!r}"
            blocked = [aid for aid in norm_us.split(",") if aid in usl.SHARED_REDIST_APPIDS]
            if blocked:
                return (
                    [],
                    {},
                    f"Refusing to uninstall Steamworks Common Redistributables (AppID {','.join(blocked)}).",
                )
            selected_ops.append(("uninstall-steam", "steam", norm_us))
        raw_uh = _join_list(params.get("uninstall_hoyo"))
        if raw_uh:
            norm_uh = _normalize_hoyo_target_list(raw_uh)
            if not norm_uh:
                return [], {}, f"Invalid --uninstall-hoyo game ID(s): {raw_uh!r}"
            selected_ops.append(("uninstall-hoyo", "hoyo", norm_uh))
        raw_is = _join_list(params.get("install_steam"))
        if raw_is:
            norm_is = _normalize_numeric_appid_list(raw_is)
            if not norm_is:
                return [], {}, f"Invalid --install-steam AppID(s): {raw_is!r}"
            selected_ops.append(("install-steam", "steam", norm_is))
        raw_ih = _join_list(params.get("install_hoyo"))
        if raw_ih:
            norm_ih = _normalize_hoyo_target_list(raw_ih)
            if not norm_ih:
                return [], {}, f"Invalid --install-hoyo game ID(s): {raw_ih!r}"
            selected_ops.append(("install-hoyo", "hoyo", norm_ih))
        if not selected_ops:
            return [], {}, "Batch queue item contains no operations."
    else:
        return [], {}, f"Unsupported queue item kind: {kind!r}"

    raw_branch = str(params.get("branch") or "").strip()
    explicit_branch: str | None = raw_branch or None
    raw_lang = str(params.get("language") or "").strip()
    raw_audio = params.get("audio")
    audio_csv = _join_list(raw_audio) if isinstance(raw_audio, list) else (str(raw_audio or "").strip() or "ja-jp")
    raw_regions = params.get("regions")
    regions_csv = _join_list(raw_regions) if isinstance(raw_regions, list) else str(raw_regions or "").strip()

    opts = {
        "explicit_install_branch": explicit_branch,
        "validate": bool(params.get("validate")),
        "steam_language": raw_lang or None,
        "audio_langs": audio_csv,
        "hoyo_regions": regions_csv or None,
    }
    return selected_ops, opts, ""


def _release_stranded_starting_worker(queue_path: Path) -> None:
    """Reset queue worker_state from 'starting' to 'idle' if no active worker owns it."""

    def _mut(data: dict[str, Any]) -> None:
        if data.get("worker_state") == "starting" and not data.get("worker_pid"):
            data["worker_state"] = "idle"
            data["worker_active"] = False
            data["worker_unit"] = ""
            data["worker_pid"] = None
            data["worker_starting_at"] = None
            data["worker_exiting_at"] = time.time()
            data["worker_launch_token"] = ""

    try:
        nc.update_install_queue(queue_path, _mut)
    except Exception:
        pass


def _run_queue_worker(
    cfg: uag.OrchestratorConfig,
    args: argparse.Namespace,
    logger: nc.RunLogger,
    tracker: nc.ProgressTracker,
    queue_path: Path,
) -> int:
    """Drain queued game install/uninstall/batch jobs inside minimal mount sessions."""
    unit_name = uag.detect_systemd_unit()
    my_pid = os.getpid()
    claimed_worker = False
    startup_launch_token = ""
    released_cleanly = False
    current_item_id: str | None = None
    total_processed = 0
    succeeded = 0
    failed = 0
    last_item_name = ""
    refresh_failed = False
    finished_progress = False
    cancelled = False
    fatal_error: str | None = None

    def _owns_worker_slot(data: dict[str, Any]) -> bool:
        if claimed_worker and data.get("worker_pid") == my_pid:
            return True
        if (
            startup_launch_token
            and data.get("worker_state") == "starting"
            and data.get("worker_launch_token") == startup_launch_token
        ):
            return True
        return False

    def _claim_worker() -> bool:
        def _mut(data: dict[str, Any]) -> tuple[bool, str]:
            tok = str(data.get("worker_launch_token") or "")
            now = time.time()
            for entry in data["items"]:
                if entry.get("status") == "running":
                    entry["status"] = "failed"
                    entry["error"] = "Previous worker stopped unexpectedly before finishing."
                    entry["finished_at"] = now
            data["worker_state"] = "running"
            data["worker_active"] = True
            data["worker_unit"] = unit_name
            data["worker_pid"] = my_pid
            data["worker_starting_at"] = None
            data["worker_exiting_at"] = None
            data["worker_launch_token"] = ""
            return any(entry.get("status") == "pending" for entry in data["items"]), tok

        nonlocal claimed_worker, startup_launch_token
        _, (has_pending, tok) = nc.update_install_queue(queue_path, _mut)
        startup_launch_token = tok
        claimed_worker = True
        return bool(has_pending)

    def _pop_next_pending() -> dict[str, Any] | None:
        def _mut(data: dict[str, Any]) -> dict[str, Any] | None:
            now = time.time()
            for entry in data["items"]:
                if entry.get("status") == "pending":
                    entry["status"] = "running"
                    entry["started_at"] = now
                    entry["finished_at"] = None
                    entry["exit_code"] = None
                    entry["error"] = None
                    return dict(entry)
            return None

        _, popped = nc.update_install_queue(queue_path, _mut)
        return popped

    def _mark_item(
        item_id: str,
        status: str,
        *,
        exit_code: int | None = None,
        error: str | None = None,
    ) -> None:
        def _mut(data: dict[str, Any]) -> None:
            now = time.time()
            for entry in data["items"]:
                if entry.get("id") == item_id:
                    entry["status"] = status
                    entry["exit_code"] = exit_code
                    entry["error"] = error
                    entry["finished_at"] = now
                    break

        nc.update_install_queue(queue_path, _mut)

    def _release_if_empty() -> bool:
        def _mut(data: dict[str, Any]) -> tuple[bool, bool]:
            has_pending = any(entry.get("status") == "pending" for entry in data["items"])
            if not has_pending:
                if _owns_worker_slot(data):
                    data["worker_state"] = "idle"
                    data["worker_active"] = False
                    data["worker_unit"] = ""
                    data["worker_pid"] = None
                    data["worker_starting_at"] = None
                    data["worker_exiting_at"] = time.time()
                    data["worker_launch_token"] = ""
                return False, True
            return True, False

        _, (has_pending, released) = nc.update_install_queue(queue_path, _mut)
        if released:
            nonlocal released_cleanly
            released_cleanly = True
        return bool(has_pending)

    def _force_release(reason: str | None = None, mark_cancelled: bool = False) -> None:
        def _mut(data: dict[str, Any]) -> None:
            now = time.time()
            if current_item_id:
                for entry in data["items"]:
                    if entry.get("id") == current_item_id and entry.get("status") == "running":
                        entry["status"] = "cancelled" if mark_cancelled else "failed"
                        entry["error"] = reason or (
                            "Cancelled by user" if mark_cancelled else "Worker stopped unexpectedly."
                        )
                        entry["finished_at"] = now
                        break
            if _owns_worker_slot(data):
                data["worker_state"] = "idle"
                data["worker_active"] = False
                data["worker_unit"] = ""
                data["worker_pid"] = None
                data["worker_starting_at"] = None
                data["worker_exiting_at"] = now
                data["worker_launch_token"] = ""

        try:
            nc.update_install_queue(queue_path, _mut)
        except Exception as exc:
            logger.log(f"[WARN] Could not update install queue state on exit: {exc}")

    try:
        has_pending = _claim_worker()
        if not has_pending:
            logger.log("[QUEUE] Install queue is empty — nothing to run.")
            _release_if_empty()
            tracker.finish("completed", message="Install queue is empty")
            finished_progress = True
            return 0

        import maintenance_mount as mm

        while True:
            if mm.is_managed(
                mm.MASTER_TARGET,
                cfg.vg,
                getattr(cfg, "maintenance_state_dir", None),
                master_lv=cfg.master_lv,
            ):
                raise nc.SafetyAbortError(
                    f"Master volume {cfg.vg}/{cfg.master_lv} is maintenance-mounted on the host. "
                    "Unmount the maintenance mount before running Game Manager."
                )
            vm_state = nc.get_incus_vm_state(cfg.vm_name, cfg.run_as_user)
            logger.log(f"[PREFLIGHT] Incus VM '{cfg.vm_name}' state: {vm_state}")
            if not nc.is_vm_quiescent_state(vm_state):
                raise nc.SafetyAbortError(
                    f"VM '{cfg.vm_name}' is '{vm_state}' (expected 'STOPPED' or not present). "
                    "Stop tiny10 before mounting the game drive."
                )

            session_changed = False
            session_refresh = False
            mount_entered = False
            interrupted_or_error = False
            with cs.MasterIscsiQuiesce(cfg, logger) as master_iscsi:
                try:
                    with uag.MasterVolumeMount(cfg, logger) as mnt:
                        mount_entered = True
                        while True:
                            item = _pop_next_pending()
                            if item is None:
                                break
                            current_item_id = str(item["id"])
                            item_kind = str(item.get("kind") or "")
                            target_type = str(item.get("target_type") or "")
                            target_id = str(item.get("target_id") or "")
                            target_name = str(item.get("target_name") or target_id or item_kind)
                            last_item_name = target_name
                            total_processed += 1

                            selected_ops, opts, val_err = _build_ops_for_queue_item(item)
                            if val_err:
                                nc.delete_queue_item_secret(queue_path, current_item_id)
                                logger.log(f"[ERROR] Queue item {current_item_id} invalid: {val_err}")
                                _mark_item(current_item_id, "failed", exit_code=2, error=val_err)
                                failed += 1
                                current_item_id = None
                                continue

                            is_uninstall_only = all(
                                op_name in ("uninstall-steam", "uninstall-hoyo")
                                for op_name, _, _ in selected_ops
                            )
                            try:
                                nc.check_thinpool_headroom(cfg, logger)
                            except nc.SafetyAbortError as exc:
                                if is_uninstall_only:
                                    logger.log(
                                        f"[WARN] {exc} Proceeding because queued item '{target_name}' is uninstall-only."
                                    )
                                else:
                                    nc.delete_queue_item_secret(queue_path, current_item_id)
                                    logger.log(f"[ABORT] Queue item '{target_name}': {exc}")
                                    _mark_item(current_item_id, "failed", exit_code=1, error=str(exc))
                                    failed += 1
                                    current_item_id = None
                                    continue

                            item_beta_pw = nc.consume_queue_item_secret(queue_path, current_item_id) or ""
                            tracker.reset_target(
                                action=item_kind,
                                target_type=target_type,
                                target_id=target_id,
                                target_name=target_name,
                                stage="starting",
                                message=f"Starting {target_name}...",
                                queue_item_id=current_item_id,
                            )
                            logger.log(
                                f"=== [Queue] Starting {item_kind}: {target_name} ({current_item_id}) ==="
                            )
                            item_rc, item_changed = _execute_selected_ops(
                                cfg,
                                mnt,
                                logger,
                                selected_ops,
                                explicit_install_branch=opts["explicit_install_branch"],
                                validate=opts["validate"],
                                beta_password=item_beta_pw,
                                steam_language=opts["steam_language"],
                                audio_langs=opts["audio_langs"],
                                hoyo_regions=opts["hoyo_regions"],
                            )
                            if item_changed:
                                session_changed = True
                            if item_rc == 0:
                                succeeded += 1
                                _mark_item(current_item_id, "completed", exit_code=0, error=None)
                                if item.get("refresh_clones") is True and not args.no_refresh_clones:
                                    session_refresh = True
                                logger.log(f"=== [Queue] Completed: {target_name} ===")
                            else:
                                failed += 1
                                _mark_item(
                                    current_item_id,
                                    "failed",
                                    exit_code=item_rc,
                                    error=f"Exited with code {item_rc}",
                                )
                                logger.log(
                                    f"=== [Queue] Failed: {target_name} (exit {item_rc}) ==="
                                )
                            current_item_id = None
                except BaseException:
                    interrupted_or_error = True
                    raise
                finally:
                    if mount_entered:
                        _finalize_master_mutation(
                            cfg,
                            logger,
                            changed=session_changed,
                            updated_by="manage_games:queue",
                            path_prefixes=(cfg.hoyo_subdir, cfg.steam_subdir),
                            raise_on_quiesce_error=not interrupted_or_error,
                        )

                if session_refresh and session_changed:
                    if master_iscsi.has_detached:
                        results = rc_mod.refresh_all_clones(cfg, logger, defer_lio_save=True)
                    else:
                        results = rc_mod.refresh_all_clones(cfg, logger)
                    for r in results:
                        logger.log(f"  Clone | {r.name:<14} | {r.status:<8} | {r.detail}")
                    if any(r.status == "OK" for r in results):
                        master_iscsi.mark_lio_save_needed()
                    if any(r.status == "FAILED" for r in results):
                        refresh_failed = True

            if _release_if_empty():
                logger.log(
                    "[QUEUE] New game(s) arrived while unmounting/refreshing — continuing queue..."
                )
                continue
            break

        if total_processed == 0:
            summary_msg = "Install queue is empty"
            rc = 0
        elif total_processed == 1:
            if failed == 0 and not refresh_failed:
                summary_msg = f"{last_item_name} completed"
                rc = 0
            elif failed == 0 and refresh_failed:
                summary_msg = f"{last_item_name} completed, but clone refresh failed"
                rc = 1
            else:
                summary_msg = f"{last_item_name} failed"
                rc = 1
        elif failed == 0 and not refresh_failed:
            summary_msg = f"Queue completed ({succeeded} succeeded)"
            rc = 0
        elif failed == 0 and refresh_failed:
            summary_msg = f"Queue completed ({succeeded} succeeded), clone refresh failed"
            rc = 1
        else:
            summary_msg = f"Queue finished ({succeeded} succeeded, {failed} failed)"
            rc = 1

        tracker.finish(
            "completed" if rc == 0 else "failed",
            message=summary_msg,
            error=None if rc == 0 else summary_msg,
        )
        finished_progress = True
        return rc
    except KeyboardInterrupt:
        cancelled = True
        logger.log("\n[WARN] Interrupted — drive safely unmounted; remaining queued games kept.")
        if current_item_id:
            nc.delete_queue_item_secret(queue_path, current_item_id)
        _force_release("Cancelled by user", mark_cancelled=True)
        current_item_id = None
        tracker.finish("cancelled", message="Cancelled by user; pending queue items preserved")
        finished_progress = True
        return 130
    except SystemExit:
        cancelled = True
        if current_item_id:
            nc.delete_queue_item_secret(queue_path, current_item_id)
        _force_release("Cancelled by user", mark_cancelled=True)
        current_item_id = None
        if not finished_progress:
            tracker.finish("cancelled", message="Cancelled by user; pending queue items preserved")
            finished_progress = True
        raise
    except nc.SafetyAbortError as exc:
        fatal_error = str(exc)
        logger.log(f"[ABORT] {exc}")
        if current_item_id:
            nc.delete_queue_item_secret(queue_path, current_item_id)
        _force_release(fatal_error, mark_cancelled=False)
        current_item_id = None
        if not finished_progress:
            tracker.finish("failed", error=fatal_error)
            finished_progress = True
        return 1
    except RuntimeError as exc:
        fatal_error = str(exc)
        logger.log(f"[ERROR] {exc}")
        if current_item_id:
            nc.delete_queue_item_secret(queue_path, current_item_id)
        _force_release(fatal_error, mark_cancelled=False)
        current_item_id = None
        if not finished_progress:
            tracker.finish("failed", error=fatal_error)
            finished_progress = True
        return 1
    except Exception as exc:
        fatal_error = str(exc)
        if current_item_id:
            nc.delete_queue_item_secret(queue_path, current_item_id)
        _force_release(fatal_error, mark_cancelled=False)
        current_item_id = None
        if not finished_progress:
            tracker.finish("failed", error=fatal_error)
            finished_progress = True
        raise
    finally:
        if not cancelled and not fatal_error and not released_cleanly:
            _force_release(None, mark_cancelled=False)


def run_manager(
    cfg: uag.OrchestratorConfig,
    args: argparse.Namespace,
    logger: nc.RunLogger,
) -> int:
    file_beta_password = _consume_beta_password_file(
        getattr(args, "beta_password_file", None)
    )
    if os.geteuid() != 0:
        logger.log(
            "[ERROR] Must run via sudo (e.g. `sudo ./manage_games.py`) to safely mount/unmount "
            f"{cfg.master_dev_path}. Game installers automatically drop privileges to '{cfg.run_as_user}'."
        )
        return 1

    uninstall_steam_arg = getattr(args, "uninstall_steam", None)
    uninstall_hoyo_arg = getattr(args, "uninstall_hoyo", None)
    install_agl_arg = getattr(args, "install_agl", None)
    uninstall_agl_arg = getattr(args, "uninstall_agl", None)
    garena_action = getattr(args, "garena_action", None)
    garena_subdir_raw = getattr(args, "garena_subdir", None) or getattr(
        cfg, "garena_subdir", nc.DEFAULT_GARENA_SUBDIR
    )
    hoyo_regions = getattr(args, "hoyo_regions", None)
    process_queue = bool(getattr(args, "process_queue", False))
    has_non_interactive = bool(
        args.install_steam
        or uninstall_steam_arg
        or args.install_hoyo
        or uninstall_hoyo_arg
        or install_agl_arg
        or uninstall_agl_arg
        or garena_action
    )
    if process_queue and (
        has_non_interactive
        or getattr(args, "steam", False)
        or getattr(args, "hoyo", False)
        or getattr(args, "agl", False)
        or getattr(args, "fco", False)
        or getattr(args, "list_steam_branches", None)
    ):
        logger.log(
            "[ERROR] Cannot combine --process-queue with interactive, read-only, or direct batch flags."
        )
        return 1
    if has_non_interactive and (
        getattr(args, "steam", False)
        or getattr(args, "hoyo", False)
        or getattr(args, "agl", False)
        or getattr(args, "fco", False)
        or getattr(args, "list_steam_branches", None)
    ):
        logger.log(
            "[ERROR] Cannot combine interactive/read-only mode flags with batch install/uninstall flags."
        )
        return 1

    if process_queue:
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        has_sighup = hasattr(signal, "SIGHUP")
        prev_sighup = signal.getsignal(signal.SIGHUP) if has_sighup else None
        install_sighup = has_sighup and prev_sighup != signal.SIG_IGN

        def _handle_term_signal(signum, frame):  # pragma: no cover - signal path
            raise SystemExit(128 + signum)

        signal.signal(signal.SIGTERM, _handle_term_signal)
        if install_sighup:
            signal.signal(signal.SIGHUP, _handle_term_signal)

        global _ACTIVE_STREAM_LOGGER
        prev_stream_logger = _ACTIVE_STREAM_LOGGER
        _ACTIVE_STREAM_LOGGER = logger
        queue_path = (
            Path(args.queue_file).expanduser()
            if getattr(args, "queue_file", None)
            else nc.install_queue_file_for_lock(cfg.lock_file)
        )
        tracker = nc.ProgressTracker(
            nc.progress_file_for_lock(cfg.lock_file),
            action="process-queue",
            target_type="queue",
            target_id="",
            unit=uag.detect_systemd_unit(),
        )
        logger.set_progress_tracker(tracker)
        tracker.start("Starting install queue...")
        try:
            return _run_queue_worker(cfg, args, logger, tracker, queue_path)
        finally:
            logger.set_progress_tracker(None)
            _ACTIVE_STREAM_LOGGER = prev_stream_logger
            signal.signal(signal.SIGTERM, prev_sigterm)
            if install_sighup and prev_sighup is not None:
                signal.signal(signal.SIGHUP, prev_sighup)
    is_uninstall_only = bool(
        uninstall_steam_arg or uninstall_hoyo_arg or uninstall_agl_arg
    ) and not bool(
        args.install_steam or args.install_hoyo or install_agl_arg or garena_action
    )
    is_read_only_garena = bool(
        garena_action == "verify"
        and not (
            args.install_steam
            or uninstall_steam_arg
            or args.install_hoyo
            or uninstall_hoyo_arg
            or install_agl_arg
            or uninstall_agl_arg
        )
    )

    try:
        import maintenance_mount as mm

        if mm.is_managed(
            mm.MASTER_TARGET,
            cfg.vg,
            getattr(cfg, "maintenance_state_dir", None),
            master_lv=cfg.master_lv,
        ):
            raise nc.SafetyAbortError(
                f"Master volume {cfg.vg}/{cfg.master_lv} is maintenance-mounted on the host. "
                "Unmount the maintenance mount before running Game Manager."
            )
        try:
            nc.check_thinpool_headroom(cfg, logger)
        except nc.SafetyAbortError as exc:
            if is_uninstall_only or is_read_only_garena:
                logger.log(
                    f"[WARN] {exc} Proceeding because operation is read-only / uninstall-only."
                )
            else:
                raise
        vm_state = nc.get_incus_vm_state(cfg.vm_name, cfg.run_as_user)
        logger.log(f"[PREFLIGHT] Incus VM '{cfg.vm_name}' state: {vm_state}")
        if not nc.is_vm_quiescent_state(vm_state):
            raise nc.SafetyAbortError(
                f"VM '{cfg.vm_name}' is '{vm_state}' (expected 'STOPPED' or not present). "
                "Stop tiny10 before mounting the game drive."
            )
    except nc.SafetyAbortError as exc:
        logger.log(f"[ABORT] {exc}")
        return 1

    normalized_install_steam: str | None = None
    if args.install_steam:
        normalized_install_steam = _normalize_numeric_appid_list(str(args.install_steam))
        if normalized_install_steam is None:
            logger.log(
                f"[ERROR] --install-steam AppID(s) must be numeric, got '{args.install_steam}'."
            )
            return 1

    normalized_uninstall_steam: str | None = None
    if uninstall_steam_arg:
        normalized_uninstall_steam = _normalize_numeric_appid_list(str(uninstall_steam_arg))
        if normalized_uninstall_steam is None:
            logger.log(
                f"[ERROR] --uninstall-steam AppID(s) must be numeric, got '{uninstall_steam_arg}'."
            )
            return 1
        blocked_redist = [
            aid for aid in normalized_uninstall_steam.split(",") if aid in usl.SHARED_REDIST_APPIDS
        ]
        if blocked_redist:
            logger.log(
                f"[ERROR] Refusing to uninstall Steamworks Common Redistributables (AppID {','.join(blocked_redist)})."
            )
            return 1

    normalized_install_hoyo: str | None = None
    if args.install_hoyo:
        normalized_install_hoyo = _normalize_hoyo_target_list(str(args.install_hoyo))
        if normalized_install_hoyo is None:
            logger.log("[ERROR] --install-hoyo game ID(s) must not be empty.")
            return 1

    normalized_uninstall_hoyo: str | None = None
    if uninstall_hoyo_arg:
        normalized_uninstall_hoyo = _normalize_hoyo_target_list(str(uninstall_hoyo_arg))
        if normalized_uninstall_hoyo is None:
            logger.log("[ERROR] --uninstall-hoyo game ID(s) must not be empty.")
            return 1

    normalized_install_agl: str | None = None
    if install_agl_arg:
        normalized_install_agl = _normalize_agl_target_list(str(install_agl_arg))
        if normalized_install_agl is None:
            logger.log(f"[ERROR] Invalid --install-agl game/edition spec: '{install_agl_arg}'.")
            return 1

    normalized_uninstall_agl: str | None = None
    if uninstall_agl_arg:
        normalized_uninstall_agl = _normalize_agl_target_list(str(uninstall_agl_arg))
        if normalized_uninstall_agl is None:
            logger.log(f"[ERROR] Invalid --uninstall-agl game/edition spec: '{uninstall_agl_arg}'.")
            return 1

    normalized_garena_subdir: str | None = None
    if garena_action:
        try:
            normalized_garena_subdir = nc.validate_relative_subdir(
                str(garena_subdir_raw), label="--garena-subdir"
            )
        except ValueError as exc:
            logger.log(f"[ERROR] {exc}")
            return 1

    prev_sigterm = signal.getsignal(signal.SIGTERM)
    has_sighup = hasattr(signal, "SIGHUP")
    prev_sighup = signal.getsignal(signal.SIGHUP) if has_sighup else None
    install_sighup = has_sighup and prev_sighup != signal.SIG_IGN

    def _handle_term_signal(signum, frame):  # pragma: no cover - signal path
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _handle_term_signal)
    if install_sighup:
        signal.signal(signal.SIGHUP, _handle_term_signal)

    prev_stream_logger = _ACTIVE_STREAM_LOGGER
    _ACTIVE_STREAM_LOGGER = logger

    selected_ops: list[tuple[str, str, str]] = []
    if normalized_uninstall_steam:
        selected_ops.append(("uninstall-steam", "steam", normalized_uninstall_steam))
    if normalized_uninstall_hoyo:
        selected_ops.append(("uninstall-hoyo", "hoyo", normalized_uninstall_hoyo))
    if normalized_uninstall_agl:
        selected_ops.append(("uninstall-agl", "agl", normalized_uninstall_agl))
    if normalized_install_steam:
        selected_ops.append(("install-steam", "steam", normalized_install_steam))
    if normalized_install_hoyo:
        selected_ops.append(("install-hoyo", "hoyo", normalized_install_hoyo))
    if normalized_install_agl:
        selected_ops.append(("install-agl", "agl", normalized_install_agl))
    if garena_action and normalized_garena_subdir:
        selected_ops.append((f"garena-{garena_action}", "garena", normalized_garena_subdir))

    if len(selected_ops) == 1:
        prog_action, prog_type, prog_id = selected_ops[0]
    elif len(selected_ops) > 1:
        prog_action = "batch-manage"
        prog_type = "batch"
        prog_id = ",".join(f"{t}:{v}" for _, t, v in selected_ops)
    else:
        prog_action, prog_type, prog_id = "manage-interactive", "", ""

    tracker = nc.ProgressTracker(
        nc.progress_file_for_lock(cfg.lock_file),
        action=prog_action,
        target_type=prog_type,
        target_id=prog_id,
        unit=uag.detect_systemd_unit(),
    )
    logger.set_progress_tracker(tracker)
    tracker.start("Preparing master volume...")

    beta_password = getattr(args, "beta_password", None)
    if beta_password is None:
        beta_password = file_beta_password
    if beta_password is None:
        beta_password = os.environ.get("STEAM_BETA_PASSWORD", "")
    explicit_install_branch: str | None = (
        args.branch
        if getattr(args, "branch_explicit", False) or args.branch != "public"
        else None
    )
    steam_language: str | None = getattr(args, "language", None)

    rc = 0
    changed = False
    finished_progress = False
    session_state: dict[str, bool] = {"changed": False}
    prefixes = [cfg.hoyo_subdir, cfg.agl_subdir, cfg.steam_subdir]
    if normalized_garena_subdir:
        prefixes.append(normalized_garena_subdir)
    try:
        with cs.MasterIscsiQuiesce(cfg, logger) as master_iscsi:
            mount_entered = False
            interrupted_or_error = False
            try:
                mount_mgr = (
                    uag.MasterVolumeMount(cfg, logger, read_only=True)
                    if is_read_only_garena
                    else uag.MasterVolumeMount(cfg, logger)
                )
                with mount_mgr as mnt:
                    mount_entered = True
                    if selected_ops:
                        non_garena_ops = [op for op in selected_ops if op[1] != "garena"]
                        garena_ops = [op for op in selected_ops if op[1] == "garena"]
                        if non_garena_ops:
                            rc, changed = _execute_selected_ops(
                                cfg,
                                mnt,
                                logger,
                                non_garena_ops,
                                explicit_install_branch=explicit_install_branch,
                                validate=args.validate,
                                beta_password=beta_password,
                                steam_language=steam_language,
                                audio_langs=args.audio,
                                hoyo_regions=hoyo_regions,
                                session_state=session_state,
                            )
                        for op_name, _op_type, op_subdir in garena_ops:
                            g_act = op_name.removeprefix("garena-")
                            g_rc, g_changed = run_garena_action_cli(
                                cfg, mnt, logger, action=g_act, subdir=op_subdir
                            )
                            if g_changed:
                                changed = True
                                _record_session_change(session_state)
                            if g_rc != 0 and rc == 0:
                                rc = g_rc
                        if not changed and rc == 0 and hasattr(mount_mgr, "skip_fstrim_reason"):
                            mount_mgr.skip_fstrim_reason = "no game files changed"
                    else:
                        initial_area = (
                            "steam"
                            if args.steam
                            else (
                                "hoyo"
                                if args.hoyo
                                else (
                                    "agl"
                                    if getattr(args, "agl", False)
                                    else ("fco" if getattr(args, "fco", False) else None)
                                )
                            )
                        )
                        changed = interactive_main_menu(
                            cfg,
                            mnt,
                            logger,
                            initial_area=initial_area,
                            session_state=session_state,
                        )
                        if changed:
                            _record_session_change(session_state)
                    if changed and rc == 0:
                        try:
                            import ai_advisor as aia

                            if aia.is_ai_active(getattr(cfg, "clone_state_dir", None)):
                                aia.detect_new_games_on_mount(
                                    mnt,
                                    steam_subdir=cfg.steam_subdir,
                                    hoyo_subdir=cfg.hoyo_subdir,
                                    trigger="new_game_install",
                                    base=getattr(cfg, "clone_state_dir", None),
                                    vm_name=cfg.vm_name,
                                    run_as_user=cfg.run_as_user,
                                    logger=logger,
                                )
                        except Exception as exc:
                            logger.log(f"[AI][WARN] Post-install new game detection failed: {exc}")
            except KeyboardInterrupt:
                interrupted_or_error = True
                logger.log("\n[WARN] Interrupted — drive safely unmounted.")
                rc = 130
                tracker.finish("cancelled", message="Cancelled by user")
                finished_progress = True
            except BaseException:
                interrupted_or_error = True
                raise
            finally:
                changed = bool(changed or session_state["changed"])
                if mount_entered:
                    _finalize_master_mutation(
                        cfg,
                        logger,
                        changed=changed,
                        updated_by="manage_games",
                        path_prefixes=tuple(prefixes),
                        raise_on_quiesce_error=not interrupted_or_error,
                    )

            # Optionally refresh idle PC clones now that lv_game_master is closed
            should_refresh = False
            if args.no_refresh_clones or rc not in (0,) or not cfg.clones:
                should_refresh = False
            elif args.refresh_clones:
                should_refresh = True
            elif changed and sys.stdin.isatty() and sys.stdout.isatty():
                try:
                    should_refresh = prompt_yes_no(
                        f"\nRefresh idle PC thin clones ({', '.join(cfg.clones)}) now?",
                        default=False,
                    )
                except KeyboardInterrupt:
                    logger.log("\n[WARN] Interrupted before clone refresh.")
                    rc = 130
                    tracker.finish("cancelled", message="Cancelled by user")
                    finished_progress = True
                    should_refresh = False

            if should_refresh:
                if master_iscsi.has_detached:
                    results = rc_mod.refresh_all_clones(cfg, logger, defer_lio_save=True)
                else:
                    results = rc_mod.refresh_all_clones(cfg, logger)
                for r in results:
                    logger.log(f"  Clone | {r.name:<14} | {r.status:<8} | {r.detail}")
                if any(r.status == "OK" for r in results):
                    master_iscsi.mark_lio_save_needed()
                if any(r.status == "FAILED" for r in results):
                    rc = 1
        if not finished_progress:
            tracker.finish(
                "completed" if rc == 0 else ("cancelled" if rc in (130, 143) else "failed"),
                message="Completed" if rc == 0 else "Operation failed",
                error=None if rc == 0 else f"Exited with code {rc}",
            )
            finished_progress = True
    except SystemExit:
        if not finished_progress:
            tracker.finish("cancelled", message="Cancelled by user")
            finished_progress = True
        raise
    except nc.SafetyAbortError as exc:
        logger.log(f"[ABORT] {exc}")
        if not finished_progress:
            tracker.finish("failed", error=str(exc))
            finished_progress = True
        return 1
    except RuntimeError as exc:
        logger.log(f"[ERROR] {exc}")
        if not finished_progress:
            tracker.finish("failed", error=str(exc))
            finished_progress = True
        return 1
    except Exception as exc:
        if not finished_progress:
            tracker.finish("failed", error=str(exc))
            finished_progress = True
        raise
    finally:
        logger.set_progress_tracker(None)
        _ACTIVE_STREAM_LOGGER = prev_stream_logger
        signal.signal(signal.SIGTERM, prev_sigterm)
        if install_sighup and prev_sighup is not None:
            signal.signal(signal.SIGHUP, prev_sighup)

    return rc


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    clones = tuple(c.strip() for c in args.clones.split(",") if c.strip())

    cfg = uag.OrchestratorConfig(
        vg=args.vg,
        master_lv=args.master_lv,
        thinpool_lv=args.thinpool,
        clones=clones,
        mount_dir=Path(args.mount_dir),
        hoyo_subdir=args.hoyo_subdir,
        agl_subdir=getattr(args, "agl_subdir", nc.resolve_default_agl_subdir()),
        steam_subdir=args.steam_subdir,
        garena_subdir=getattr(args, "garena_subdir", nc.resolve_default_garena_subdir()),
        vm_name=args.vm_name,
        run_as_user=args.run_as,
        steam_user=args.steam_user,
        lock_file=Path(args.lock_file),
        run_fstrim=not args.no_fstrim,
    )

    if getattr(args, "list_steam_branches", None):
        raw_bid = str(args.list_steam_branches).strip()
        if not raw_bid.isdigit() or int(raw_bid) <= 0:
            parser.error(f"--list-steam-branches AppID must be a positive integer, got '{args.list_steam_branches}'.")
        payload = fetch_steam_branches_best_effort(raw_bid, cfg=cfg)
        if payload is None:
            print(f"[ERROR] Could not retrieve branches for AppID {raw_bid}.", file=sys.stderr)
            return 1
        usl.print_branches_table(payload)
        return 0

    raw_lock_wait = getattr(args, "lock_wait", None)
    if raw_lock_wait is not None:
        lock_wait = float(raw_lock_wait)
    elif getattr(args, "process_queue", False):
        lock_wait = 30.0
    else:
        lock_wait = 0.0

    lock = nc.ExclusiveLock(cfg.lock_file)
    if lock_wait != 0:
        acquired = lock.acquire()
        if not acquired:
            target_lock = lock.active_path or cfg.lock_file
            if lock_wait < 0:
                print(f"[INFO] Waiting for lock {target_lock} ...", flush=True)
            else:
                print(
                    f"[INFO] Waiting up to {lock_wait:g}s for lock {target_lock} ...",
                    flush=True,
                )
            try:
                acquired = lock.acquire(timeout=lock_wait, poll_interval=0.25)
            except TypeError:
                acquired = lock.acquire(timeout=lock_wait)
    else:
        acquired = lock.acquire()

    if not acquired:
        if getattr(args, "process_queue", False):
            queue_path = (
                Path(args.queue_file).expanduser()
                if getattr(args, "queue_file", None)
                else nc.install_queue_file_for_lock(cfg.lock_file)
            )
            _release_stranded_starting_worker(queue_path)
        print(
            f"[ERROR] Another updater or manager session holds {lock.active_path}. Exiting.",
            file=sys.stderr,
        )
        return 1

    logger = nc.RunLogger(
        cfg.log_dir,
        retention=cfg.log_retention,
        owner_user=cfg.run_as_user,
        file_prefix="manage",
    )
    try:
        logger.open()
        return run_manager(cfg, args, logger)
    finally:
        logger.close()
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
