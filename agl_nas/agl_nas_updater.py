#!/usr/bin/env python3
"""Headless CLI for Anime Games Launcher (AGL) integrations on the NAS."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import signal
import sys
import time
from typing import Any

if os.geteuid() == 0:
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from agl_nas.catalog import fetch_catalog
from agl_nas.engine import AglEngineError, AglNasEngine, normalize_game_spec
from agl_nas.runner import terminate_active_subprocesses

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_ACTION_NEEDED = 10


def log_stdout(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {message}", flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Headless Anime Games Launcher integration manager (Option A runtime bridge)",
    )
    parser.add_argument(
        "games_root",
        nargs="?",
        type=Path,
        help="AGL data root on the mounted master volume (e.g. /mnt/game_master/AnimeGames)",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List games published in the AGL registry",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON for --list/--check-only",
    )
    parser.add_argument(
        "--refresh-catalog",
        action="store_true",
        help="Ignore the cached catalog and fetch a fresh copy from upstream",
    )
    parser.add_argument(
        "--registry-url",
        default=None,
        help="Override AGL registry URL (or set AGL_REGISTRY_URL)",
    )
    parser.add_argument(
        "-c",
        "--cli",
        "-a",
        "--auto",
        "--sync",
        dest="cli_auto",
        action="store_true",
        help="Check/update every installed AGL game under games_root",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Check AGL games without downloading or modifying files",
    )
    parser.add_argument(
        "--fail-on-outdated",
        action="store_true",
        help="With --check-only, exit 10 if an update/install action is available",
    )
    parser.add_argument(
        "--install",
        metavar="GAME[:EDITION]",
        help="Install/update AGL game(s), comma-separated",
    )
    parser.add_argument(
        "--edition",
        default=None,
        help="Default edition for --install when not encoded as game:edition",
    )
    parser.add_argument(
        "--uninstall",
        metavar="GAME",
        help="Uninstall AGL game(s), comma-separated",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip confirmation prompt for --uninstall",
    )
    parser.add_argument(
        "--games",
        help="Comma-separated game IDs to restrict --cli/--check-only to",
    )
    parser.add_argument(
        "--set-setting",
        nargs=3,
        metavar=("GAME", "PROPERTY", "VALUE_JSON"),
        help="Set one AGL integration setting (VALUE_JSON is parsed as JSON, falling back to raw string)",
    )
    parser.add_argument(
        "--changed-exit-code",
        type=int,
        default=0,
        help="Exit code returned when game files were updated/predownloaded (0 disables; 2..125 except 10)",
    )
    return parser


def _parse_json_value(raw: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _print_catalog_rows(rows: list[dict[str, Any]]) -> None:
    hdr = f"{'GAME':<28} {'ID':<22} {'PUBLISHER':<20} {'STATUS':<13} {'SOURCE'}"
    print(hdr)
    print("-" * len(hdr))
    for row in rows:
        title = str(row.get("title") or row.get("id") or "")[:27]
        gid = str(row.get("id") or "")[:21]
        pub = str(row.get("publisher") or row.get("developer") or "")[:19]
        status = str(row.get("status") or ("installed" if row.get("installed") else "available"))[:12]
        source = "HoYoPlay tab" if row.get("hoyo_managed") else "AGL"
        print(f"{title:<28} {gid:<22} {pub:<20} {status:<13} {source}")


def _print_actions(results: list[Any]) -> None:
    hdr = f"{'GAME':<28} {'EDITION':<12} {'RESULT':<14} {'PIPELINE'}"
    print(hdr)
    print("-" * len(hdr))
    for result in results:
        game = result.game
        print(
            f"{str(game.title)[:27]:<28} {str(result.edition or '-'):<12} "
            f"{str(result.message or ('updated' if result.changed else 'ok'))[:13]:<14} "
            f"{result.pipeline_title or '-'}"
        )


def _run_main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.changed_exit_code != 0 and (
        args.changed_exit_code < 2
        or args.changed_exit_code > 125
        or args.changed_exit_code == EXIT_ACTION_NEEDED
    ):
        parser.error(
            f"--changed-exit-code must be 0 or between 2 and 125 (excluding {EXIT_ACTION_NEEDED})."
        )

    games_root: Path | None = args.games_root.expanduser() if args.games_root else None

    if args.list:
        try:
            cache_dir = (games_root / ".cache") if games_root is not None else None
            games = fetch_catalog(
                args.registry_url,
                cache_dir=cache_dir,
                force_refresh=bool(args.refresh_catalog),
            )
        except Exception as exc:
            print(f"[ERROR] Failed to load AGL catalog: {exc}", file=sys.stderr)
            return EXIT_ERROR
        rows = []
        for game in games:
            row = game.to_dict()
            row.update(
                {
                    "installed": False,
                    "managed_by": "hoyo" if game.hoyo_managed else "agl",
                    "status": "hoyo_managed" if game.hoyo_managed else "available",
                }
            )
            rows.append(row)
        if args.json:
            print(json.dumps({"ok": True, "games": rows}, indent=2))
        else:
            _print_catalog_rows(rows)
        return EXIT_OK

    if args.set_setting:
        if games_root is None:
            parser.error("games_root is required for --set-setting")
        target, prop, raw_value = args.set_setting
        engine = AglNasEngine(games_root, repo_dir=REPO_DIR, registry_url=args.registry_url, log_cb=log_stdout)
        try:
            engine.set_setting(target, prop, _parse_json_value(raw_value))
        except AglEngineError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return EXIT_ERROR
        print(f"[AGL] Setting {prop!r} updated for {target}.")
        return EXIT_OK

    if args.install:
        if games_root is None:
            parser.error("games_root is required for --install")
        engine = AglNasEngine(games_root, repo_dir=REPO_DIR, registry_url=args.registry_url, log_cb=log_stdout)
        try:
            settings = {name: prop for name, prop in [("refresh_catalog", args.refresh_catalog)]}
            catalog = engine.load_catalog(force_refresh=bool(settings.get("refresh_catalog")))
        except AglEngineError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return EXIT_ERROR
        targets = [part.strip() for part in str(args.install).split(",") if part.strip()]
        if not targets:
            parser.error("--install requires at least one game")
        rc = EXIT_OK
        changed_any = False
        for raw_target in targets:
            try:
                game_id, edition = normalize_game_spec(raw_target)
                resolved = engine.resolve_game(game_id)
                if edition is None and args.edition:
                    edition = args.edition
                result = engine.sync_game(resolved.id, edition=edition, perform=True)
                changed_any = changed_any or result.changed
                _print_actions([result])
            except AglEngineError as exc:
                log_stdout(f"[ERROR] {raw_target}: {exc}")
                rc = EXIT_ERROR
        if rc == EXIT_OK and changed_any and args.changed_exit_code:
            return args.changed_exit_code
        return rc

    if args.uninstall:
        if games_root is None:
            parser.error("games_root is required for --uninstall")
        engine = AglNasEngine(games_root, repo_dir=REPO_DIR, registry_url=args.registry_url, log_cb=log_stdout)
        try:
            engine.load_catalog(force_refresh=args.refresh_catalog)
        except AglEngineError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return EXIT_ERROR
        targets = [part.strip() for part in str(args.uninstall).split(",") if part.strip()]
        if not targets:
            parser.error("--uninstall requires at least one game")
        if not args.yes and sys.stdin.isatty():
            answer = input(f"Uninstall {', '.join(targets)} from {games_root}? [y/N]: ").strip().lower()
            if answer not in ("y", "yes"):
                return EXIT_OK
        rc = EXIT_OK
        changed_any = False
        for raw_target in targets:
            try:
                game_id, _edition = normalize_game_spec(raw_target)
                result = engine.uninstall_game(game_id)
                changed_any = changed_any or result.changed
                _print_actions([result])
            except AglEngineError as exc:
                log_stdout(f"[ERROR] {raw_target}: {exc}")
                rc = EXIT_ERROR
        if rc == EXIT_OK and changed_any and args.changed_exit_code:
            return args.changed_exit_code
        return rc

    if games_root is None:
        parser.error("games_root is required for --cli/--check-only actions (or use --list)")

    only = [x.strip() for x in args.games.split(",") if x.strip()] if args.games else None
    engine = AglNasEngine(games_root, repo_dir=REPO_DIR, registry_url=args.registry_url, log_cb=log_stdout)
    try:
        engine.load_catalog(force_refresh=args.refresh_catalog)
    except AglEngineError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return EXIT_ERROR

    if args.check_only:
        rows: list[dict[str, Any]] = []
        any_action = False
        installed = engine.installed_games()
        targets: list[str] = []
        if only:
            targets = only
        else:
            targets = list(installed.keys())
        for target in targets:
            try:
                game = engine.resolve_game(target)
                if game.hoyo_managed:
                    row = game.to_dict()
                    row.update({"installed": False, "managed_by": "hoyo", "status": "hoyo_managed"})
                    rows.append(row)
                    continue
                edition = None
                if not only:
                    info = installed.get(game.id)
                    if info:
                        edition = str(info.get("edition") or "") or None
                result = engine.check_game(game.id, edition=edition)
                any_action = any_action or result.had_pipeline
                row = game.to_dict()
                info = installed.get(game.id)
                row.update(
                    {
                        "installed": bool(info),
                        "managed_by": "agl",
                        "edition": (info or {}).get("edition") or "",
                        "data_dir": (info or {}).get("data_dir") or "",
                        "status": "update_available" if result.had_pipeline else ("installed" if info else "available"),
                        "pipeline_title": result.pipeline_title,
                        "actions": result.actions or [],
                        "action_available": result.had_pipeline,
                    }
                )
                rows.append(row)
            except AglEngineError as exc:
                log_stdout(f"[ERROR] {target}: {exc}")
                if args.json:
                    print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
                return EXIT_ERROR
        if args.json:
            print(json.dumps({"ok": True, "games": rows, "action_available": any_action}, indent=2))
        else:
            _print_catalog_rows(rows)
            if any_action:
                log_stdout("At least one AGL game has an install/update pipeline available.")
        if args.fail_on_outdated and any_action:
            return EXIT_ACTION_NEEDED
        return EXIT_OK

    # Default/--cli: update all installed AGL games.
    log_stdout(f"Syncing installed AGL games in {games_root} ...")
    try:
        results = engine.sync_installed(perform=True, only=only)
    except AglEngineError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return EXIT_ERROR
    if not results:
        log_stdout("No installed AGL games found; nothing to do.")
        return EXIT_OK
    _print_actions(results)
    if any(str(r.message).startswith("error:") for r in results):
        return EXIT_ERROR
    changed = any(r.changed for r in results)
    if changed and args.changed_exit_code:
        return args.changed_exit_code
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    """Run the CLI with signal-safe cleanup of any active AGL runner tree."""
    prev_sigterm: Any = None
    prev_sighup: Any = None
    handlers_installed = False

    def _handle_term_signal(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    try:
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _handle_term_signal)
        if hasattr(signal, "SIGHUP"):
            current_sighup = signal.getsignal(signal.SIGHUP)
            if current_sighup != signal.SIG_IGN:
                prev_sighup = current_sighup
                signal.signal(signal.SIGHUP, _handle_term_signal)
        handlers_installed = True
    except (ValueError, OSError):
        prev_sigterm = None
        prev_sighup = None

    try:
        return _run_main(argv)
    except KeyboardInterrupt:
        return 130
    except SystemExit as exc:
        # Preserve argparse's --help/validation exit semantics, while making
        # signal-driven cancellation (128+signum) explicit.
        if isinstance(exc.code, int) and exc.code in {130, 143, 129}:
            return exc.code
        raise
    finally:
        terminate_active_subprocesses()
        if handlers_installed:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
                if prev_sighup is not None and hasattr(signal, "SIGHUP"):
                    signal.signal(signal.SIGHUP, prev_sighup)
            except (ValueError, OSError):
                pass


if __name__ == "__main__":
    raise SystemExit(main())
