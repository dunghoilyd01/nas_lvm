#!/usr/bin/env python3
"""
HoYoPlay Sophon NAS Auto-Updater & Interactive Terminal UI (TUI)

Features:
  1. Scans a NAS games directory for all installed HoYoverse games (Genshin Impact,
     Honkai: Star Rail, Zenless Zone Zero, Honkai Impact 3rd, and future HoYoPlay titles).
  2. Immediately updates any outdated game when live main.tag > local config.ini version.
  3. Immediately extracts/applies cached predownloads as soon as server maintenance starts.
  4. Immediately downloads newly opened predownloads into .sophon_cache without touching
     live playable game files.
  5. Interactive terminal TUI (--tui) fetching the live HoYoPlay game catalog to install
     new games (with voice-pack selection & sizes), update, predownload, or uninstall.

Zero external Python package dependencies (Python 3.10+ standard library only).
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import signal
import sys
import time

from hoyo_nas.api import REGIONS, HoyoApiClient, HoyoApiError
from hoyo_nas.backends import BackendError, resolve_backend, terminate_active_subprocesses
from hoyo_nas.engine import (
    EXIT_ACTION_NEEDED,
    EXIT_ERROR,
    EXIT_OK,
    FileLock,
    GameAction,
    GameStatusPlan,
    HoyoNasEngine,
)
from hoyo_nas.scanner import (
    ARMED_MARKER_FILENAME,
    CACHE_DIRNAME,
    DEFAULT_AUDIO_LANG,
    clear_predownload_state,
    find_incomplete_game_dirs,
    normalize_audio_langs,
    refresh_armed_marker,
)


def _resolve_default_threads() -> int:
    raw = os.environ.get("HOYO_THREADS", "").strip()
    if raw:
        try:
            val = int(raw)
            if val >= 0:
                return val
        except ValueError:
            pass
    return 0


def log_stdout(msg: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {msg}", flush=True)


def print_status_table(plans: list[GameStatusPlan], installed_only: bool = False) -> None:
    rows = [p for p in plans if (p.installed is not None or not installed_only)]
    if not rows:
        print("No installed HoYoPlay games detected in target directory.")
        return

    hdr = (
        f"{'GAME':<26} {'BIZ':<14} {'LOCAL':<9} {'LIVE':<9} "
        f"{'PREDL':<9} {'ACTION':<20} {'DETAIL'}"
    )
    print(hdr)
    print("-" * len(hdr))
    for p in rows:
        inst = p.installed
        loc = inst.local_version if inst else "-"
        live = p.catalog.main_branch.tag if p.catalog.main_branch else "-"
        pre = p.catalog.pre_download_branch.tag if p.catalog.pre_download_branch else "-"
        print(
            f"{p.catalog.name[:25]:<26} {p.catalog.biz:<14} {loc:<9} {live:<9} "
            f"{pre:<9} {p.action.value:<20} {p.detail}"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="HoYoPlay Sophon NAS Auto-Updater & Interactive Terminal UI",
    )
    parser.add_argument(
        "games_dir",
        nargs="?",
        type=Path,
        help="Root directory containing HoYoPlay game folders (e.g. /mnt/game_master/HoYoPlay)",
    )
    parser.add_argument(
        "-c",
        "--cli",
        "-a",
        "--auto",
        "--sync",
        dest="cli_auto",
        action="store_true",
        help=(
            "Run headlessly in the terminal on <games_dir>: automatically check and execute "
            "updates, predownloads, and maintenance predownload extractions"
        ),
    )
    parser.add_argument(
        "--tui",
        action="store_true",
        help="Launch interactive terminal UI to browse, install, update, or remove HoYo games (default on TTY)",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Check updates, predownloads, and maintenance extraction readiness without modifying files",
    )
    parser.add_argument(
        "--fail-on-outdated",
        action="store_true",
        help="With --check-only, exit with code 10 if any update, extraction, or predownload is pending",
    )
    parser.add_argument(
        "--watch-maintenance",
        action="store_true",
        help="Fast-exit in 1ms unless a predownload is staged (.predownload_armed); ideal for */2 cron",
    )
    parser.add_argument(
        "--install",
        metavar="BIZ_OR_ID",
        help="Headlessly download & install a game by biz/short ID (e.g. hk4e_global, hkrpg_global, nap_global)",
    )
    parser.add_argument(
        "--audio",
        default=DEFAULT_AUDIO_LANG,
        help=(
            f"Comma-separated voice packs for --install (default: {DEFAULT_AUDIO_LANG}; "
            "e.g. ja-jp,en-us,zh-cn,ko-kr or shorthands jp,en,cn,kr)"
        ),
    )
    parser.add_argument(
        "--uninstall",
        metavar="BIZ_OR_ID",
        help="Remove/uninstall an installed game by biz/short ID",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip confirmation prompt when using --uninstall",
    )
    parser.add_argument(
        "--games",
        help="Comma-separated biz/short IDs to restrict sync/check to (e.g. hk4e_global,nap_global)",
    )
    parser.add_argument(
        "--regions",
        default="OSREL",
        help="Comma-separated HoYoPlay regions to query: OSREL (Global), CNREL (China), or OSREL,CNREL",
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "sophon-tools", "sophon-downloader"),
        default="auto",
        help="Sophon execution backend (default: auto)",
    )
    parser.add_argument(
        "--sophon-bin",
        help="Explicit path to sophon-tools or Sophon.Downloader binary/dll",
    )
    parser.add_argument(
        "--threads",
        type=int,
        default=_resolve_default_threads(),
        help="Concurrent download worker threads passed to Sophon backend (default: HOYO_THREADS env or 0 = backend default)",
    )
    parser.add_argument(
        "--staging-reflink",
        action="store_true",
        help="Clone via CoW reflink (Btrfs/XFS) before patching and swap atomically (auto-falls back on NTFS/ext4)",
    )
    parser.add_argument(
        "--changed-exit-code",
        type=int,
        default=0,
        help="Exit code to return instead of 0 when one or more games were updated/predownloaded (0 = disabled, or 2..125 excluding 10)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    has_headless_flag = bool(
        args.cli_auto
        or args.check_only
        or args.watch_maintenance
        or args.install
        or args.uninstall
    )
    if args.tui and has_headless_flag:
        parser.error(
            "Cannot combine --tui with headless CLI flags "
            "(--cli/--auto, --check-only, --watch-maintenance, --install, --uninstall)."
        )
    if args.install and args.uninstall:
        parser.error("Cannot combine --install with --uninstall.")
    if args.check_only and (args.install or args.uninstall):
        parser.error("Cannot combine --check-only with --install or --uninstall.")
    if args.threads < 0:
        parser.error("--threads must be >= 0.")
    if args.changed_exit_code != 0 and (
        args.changed_exit_code < 2
        or args.changed_exit_code > 125
        or args.changed_exit_code == EXIT_ACTION_NEEDED
    ):
        parser.error(
            f"--changed-exit-code must be 0 or between 2 and 125 (excluding {EXIT_ACTION_NEEDED})."
        )

    # Decide TUI vs headless terminal CLI mode:
    # - Explicit --cli / --auto / --sync (or other headless flags) always runs in terminal CLI mode.
    # - Explicit --tui, or interactive TTY without headless flags, launches the TUI.
    is_interactive_tty = sys.stdin.isatty() and sys.stdout.isatty()
    use_tui = bool(args.tui or (not has_headless_flag and is_interactive_tty))

    if not use_tui and args.games_dir is None:
        parser.error("a folder path (games_dir) is required when running in terminal CLI mode (e.g. --cli /path/to/folder).")

    games_root: Path = (args.games_dir if args.games_dir is not None else Path.cwd()).expanduser()
    regions = list(dict.fromkeys(r.strip().upper() for r in args.regions.split(",") if r.strip()))
    if not regions:
        parser.error("--regions must specify at least one region (OSREL, CNREL).")
    invalid_regions = [r for r in regions if r not in REGIONS]
    if invalid_regions:
        parser.error(
            f"Unknown region(s): {', '.join(invalid_regions)}. Valid regions: {', '.join(REGIONS)}."
        )
    only_biz = (
        {g.strip().lower() for g in args.games.split(",") if g.strip()}
        if args.games
        else None
    )

    # Ultra-fast exit for 2-minute maintenance watcher cron when no predownload is staged
    if args.watch_maintenance:
        armed_file = games_root / CACHE_DIRNAME / ARMED_MARKER_FILENAME
        if not armed_file.is_file():
            return EXIT_OK

    api = HoyoApiClient()
    engine = HoyoNasEngine(
        games_root=games_root,
        api=api,
        regions=regions,
        staging_reflink=args.staging_reflink,
    )

    def _handle_term_signal(signum: int, _frame) -> None:
        raise SystemExit(128 + signum)

    prev_sigterm = None
    prev_sighup = None
    try:
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _handle_term_signal)
        if hasattr(signal, "SIGHUP"):
            sighup_cur = signal.getsignal(signal.SIGHUP)
            if sighup_cur != signal.SIG_IGN:
                prev_sighup = sighup_cur
                signal.signal(signal.SIGHUP, _handle_term_signal)
    except (ValueError, OSError):
        prev_sigterm = None
        prev_sighup = None

    try:
        if use_tui:
            from hoyo_nas.tui import HoyoNasTui

            tui = HoyoNasTui(
                engine=engine,
                backend_choice=args.backend,
                sophon_bin=args.sophon_bin,
                threads=args.threads,
            )
            return tui.run()

        with FileLock(games_root):
            # Headless --install (single or comma-separated batch install / voice-pack merge)
            if args.install:
                raw_targets = [t.strip() for t in str(args.install).split(",") if t.strip()]
                targets: list[str] = []
                seen_targets: set[str] = set()
                for t in raw_targets:
                    key = t.lower()
                    if key not in seen_targets:
                        seen_targets.add(key)
                        targets.append(t)
                if not targets:
                    print("Error: --install requires at least one HoYoPlay game ID.", file=sys.stderr)
                    return EXIT_ERROR
                plans = engine.build_status_plans()
                langs = normalize_audio_langs(args.audio.split(",")) or [DEFAULT_AUDIO_LANG]
                backend = resolve_backend(args.backend, args.sophon_bin, args.threads)
                errors = 0
                total_targets = len(targets)
                for idx, raw_target in enumerate(targets, start=1):
                    target_key = raw_target.lower()
                    match_plan = next(
                        (
                            p
                            for p in plans
                            if target_key
                            in (p.catalog.biz.lower(), p.catalog.short_id.lower(), p.catalog.game_id.lower())
                        ),
                        None,
                    )
                    if not match_plan:
                        errors += 1
                        print(
                            f"Error: Game '{raw_target}' not found in {regions} catalog.",
                            file=sys.stderr,
                        )
                        continue
                    if total_targets > 1:
                        log_stdout(
                            f"[PROGRESS] hoyo {idx}/{total_targets} biz={match_plan.catalog.biz} name={match_plan.catalog.name}"
                        )
                    try:
                        engine.install_or_add_voice_packs(
                            match_plan, langs, backend, log_stdout, merge_existing=True
                        )
                    except Exception as exc:
                        errors += 1
                        log_stdout(
                            f"ERROR installing {match_plan.catalog.name} ({match_plan.catalog.biz}): {exc}"
                        )
                return EXIT_ERROR if errors else EXIT_OK

            # Headless --uninstall (single or comma-separated batch uninstall)
            if args.uninstall:
                raw_targets = [t.strip() for t in str(args.uninstall).split(",") if t.strip()]
                targets = []
                seen_targets = set()
                for t in raw_targets:
                    key = t.lower()
                    if key not in seen_targets:
                        seen_targets.add(key)
                        targets.append(t)
                if not targets:
                    print("Error: --uninstall requires at least one HoYoPlay game ID.", file=sys.stderr)
                    return EXIT_ERROR
                plans = engine.build_status_plans()
                errors = 0
                total_targets = len(targets)
                for idx, raw_target in enumerate(targets, start=1):
                    target_key = raw_target.lower()
                    match_plan = next(
                        (
                            p
                            for p in plans
                            if p.installed is not None
                            and target_key
                            in (p.catalog.biz.lower(), p.catalog.short_id.lower(), p.catalog.game_id.lower())
                        ),
                        None,
                    )
                    if not match_plan or match_plan.installed is None:
                        # Also allow cleaning up incomplete/cancelled installs matching biz/game_id.
                        incomplete_match = next(
                            (
                                (d, meta)
                                for d, meta in find_incomplete_game_dirs(games_root)
                                if target_key
                                in (
                                    str(meta.get("biz") or "").strip().lower(),
                                    str(meta.get("biz") or "").strip().lower().split("_", 1)[0],
                                    str(meta.get("game_id") or "").strip().lower(),
                                    d.name.lower(),
                                )
                            ),
                            None,
                        )
                        if incomplete_match is None:
                            errors += 1
                            print(
                                f"Error: Installed game '{raw_target}' not found in {games_root}.",
                                file=sys.stderr,
                            )
                            continue
                        inc_dir, inc_meta = incomplete_match
                        inc_name = str(inc_meta.get("name") or inc_dir.name)
                        inc_biz = str(inc_meta.get("biz") or raw_target)
                        if not args.yes:
                            try:
                                ans = input(
                                    f"Delete incomplete '{inc_name}' at {inc_dir}? [y/N]: "
                                ).strip().lower()
                            except EOFError:
                                print(
                                    "Aborted (non-interactive stdin; pass --yes to confirm).",
                                    file=sys.stderr,
                                )
                                return EXIT_ERROR
                            if ans != "y":
                                print(f"Skipped '{inc_name}'.")
                                continue
                        if total_targets > 1:
                            log_stdout(f"[PROGRESS] hoyo {idx}/{total_targets} biz={inc_biz} name={inc_name}")
                        try:
                            engine.uninstall_incomplete_dir(inc_dir, inc_name, log_stdout)
                            clear_predownload_state(games_root, inc_biz)
                        except Exception as exc:
                            errors += 1
                            log_stdout(f"ERROR removing incomplete '{inc_name}': {exc}")
                        continue
                    inst = match_plan.installed
                    if not args.yes:
                        try:
                            ans = input(f"Delete '{inst.name}' at {inst.install_path}? [y/N]: ").strip().lower()
                        except EOFError:
                            print(
                                "Aborted (non-interactive stdin; pass --yes to confirm).",
                                file=sys.stderr,
                            )
                            return EXIT_ERROR
                        if ans != "y":
                            print(f"Skipped '{inst.name}'.")
                            continue
                    if total_targets > 1:
                        log_stdout(f"[PROGRESS] hoyo {idx}/{total_targets} biz={inst.biz} name={inst.name}")
                    try:
                        engine.uninstall_game(inst, log_stdout)
                    except Exception as exc:
                        errors += 1
                        log_stdout(f"ERROR uninstalling {inst.name} ({inst.biz}): {exc}")
                return EXIT_ERROR if errors else EXIT_OK

            # Default: Check & Auto-Sync all installed games in games_dir
            plans = engine.build_status_plans(only_biz=only_biz)
            print_status_table(plans, installed_only=True)

            # Priority order: 1) Extract ready predownloads (maintenance!) -> 2) Live updates -> 3) New predownloads
            priority = {
                GameAction.EXTRACT_PREDOWNLOAD: 0,
                GameAction.UPDATE_AVAILABLE: 1,
                GameAction.PREDOWNLOAD_AVAILABLE: 2,
            }
            actionable = sorted(
                [p for p in plans if p.needs_sync_work],
                key=lambda p: priority.get(p.action, 99),
            )

            if args.check_only:
                if actionable and args.fail_on_outdated:
                    return EXIT_ACTION_NEEDED
                return EXIT_OK

            # Clean stale predownload caches for games that are already up to date (e.g. updated externally)
            # or no longer installed when running an unfiltered scan.
            for plan in plans:
                if (
                    plan.action == GameAction.UP_TO_DATE
                    and plan.installed is not None
                    and plan.installed.predownload is not None
                ):
                    clear_predownload_state(games_root, plan.catalog.biz)
                elif not only_biz and plan.action == GameAction.NOT_INSTALLED:
                    clear_predownload_state(games_root, plan.catalog.biz)
            if args.watch_maintenance or not only_biz:
                refresh_armed_marker(games_root)

            if not actionable:
                log_stdout("All installed HoYoPlay games are up to date (no pending updates or predownloads).")
                return EXIT_OK

            backend = resolve_backend(args.backend, args.sophon_bin, args.threads)
            log_stdout(f"Using Sophon backend: {backend.name} ({len(actionable)} game(s) require action)")

            errors = 0
            changed_live = 0
            changed_cache = 0
            for plan in actionable:
                try:
                    engine.execute_plan(plan, backend, log_stdout)
                    if plan.action in (GameAction.EXTRACT_PREDOWNLOAD, GameAction.UPDATE_AVAILABLE):
                        changed_live += 1
                    else:
                        changed_cache += 1
                except Exception as exc:
                    errors += 1
                    log_stdout(f"ERROR processing {plan.catalog.name} ({plan.catalog.biz}): {exc}")

            if errors:
                if args.changed_exit_code and changed_live:
                    log_stdout(
                        f"[WARN] {changed_live} live game(s) updated despite {errors} error(s); "
                        f"returning exit code {args.changed_exit_code} so master state stays in sync."
                    )
                    return args.changed_exit_code
                return EXIT_ERROR
            if args.changed_exit_code and (changed_live or changed_cache):
                return args.changed_exit_code
            return EXIT_OK

    except (KeyboardInterrupt, SystemExit) as exc:
        code = exc.code if isinstance(exc, SystemExit) and isinstance(exc.code, int) else 130
        print(f"\nInterrupted (exit={code}).", file=sys.stderr)
        return code if code else 143
    except (HoyoApiError, BackendError, RuntimeError, ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        terminate_active_subprocesses()
        try:
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if prev_sighup is not None:
                signal.signal(signal.SIGHUP, prev_sighup)
        except (ValueError, OSError):
            pass


if __name__ == "__main__":
    sys.exit(main())
