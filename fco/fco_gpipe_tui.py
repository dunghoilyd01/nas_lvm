#!/usr/bin/env python3
"""Interactive Terminal UI (TUI) & CLI for Testing Garena GPipe FC Online Download/Update.

TUI-only testing interface (not exposed in Cockpit) that lets you:
  - Browse or type any target folder (or jump to auto-detected FC Online folders)
  - Check live FC Online build version & file diff via Garena's unauthenticated GPipe API
  - Deep-verify local game files by SHA-1
  - Download / install FC Online fresh or incrementally update an existing install
    (preserving Windows `mojitodata/` NTFS symlinks and writing `.gpipe/` metadata)
  - Run a quick 1-file smoke download (`t` key or `--test-file`) to verify end-to-end
    torrent metadata + LZ4 piece download + SHA-1 check in ~1 second without pulling 28 GiB

Usage:
  ./fco/fco_gpipe_tui.py                         # Interactive TUI (prompts to pick folder)
  ./fco/fco_gpipe_tui.py --dir /path/to/32837    # Open TUI directly on target folder
  ./fco/fco_gpipe_tui.py --browse-root /mnt/game_master
  ./fco/fco_gpipe_tui.py --dir /path/to/32837 --check
  ./fco/fco_gpipe_tui.py --dir /path/to/32837 --sync
  ./fco/fco_gpipe_tui.py --dir /tmp/fco-smoke --test-file launcher_update.bat
"""

from __future__ import annotations

import argparse
from collections import deque
import curses
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import signal
import sys
import threading
import time
from typing import Callable

if os.geteuid() == 0:
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent
for _p in (str(SCRIPT_DIR), str(REPO_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import gpipe_client as gp

CHANGED_EXIT_CODE = 20
OUTDATED_EXIT_CODE = 10
DEFAULT_QUICK_TEST_FILE = "launcher_update.bat"


# ==============================================================================
# Folder Browser Helpers (Testable without curses)
# ==============================================================================


@dataclass(frozen=True)
class FolderEntry:
    label: str
    path: Path
    kind: str       # "detected" | "parent" | "dir"
    badge: str = ""


def inspect_dir_badge(path: Path) -> str:
    """Return a short visual tag if `path` looks like an FC Online / Garena directory."""
    tags: list[str] = []
    try:
        if (path / ".gpipe").is_dir():
            tags.append(".gpipe")
        has_exe = any(
            (path / m).exists() or (path / m).is_symlink() or (path / "mojitodata" / m).exists()
            for m in ("fczf.exe", "launch_fco.exe", "fclauncher.exe")
        )
        if has_exe:
            tags.append("FCO")
        if (path / "mojitodata").is_dir():
            tags.append("mojitodata")
    except OSError:
        pass
    return f"[{','.join(tags)}]" if tags else ""


def list_folder_browser_entries(
    current_dir: Path,
    *,
    detected_dirs: list[Path] | None = None,
    show_hidden: bool = False,
) -> list[FolderEntry]:
    """Build sorted folder browser entries for `current_dir` plus optional detected FCO shortcuts."""
    entries: list[FolderEntry] = []
    seen_detected: set[Path] = set()
    if detected_dirs:
        for cand in detected_dirs:
            try:
                resolved = cand.resolve()
            except OSError:
                resolved = cand
            if resolved in seen_detected:
                continue
            seen_detected.add(resolved)
            badge = inspect_dir_badge(cand) or "[FCO]"
            entries.append(
                FolderEntry(
                    label=f"* Detected: {cand}",
                    path=cand,
                    kind="detected",
                    badge=badge,
                )
            )

    parent = current_dir.parent
    if parent != current_dir:
        entries.append(FolderEntry(label="../ (Parent Directory)", path=parent, kind="parent"))

    if current_dir.is_dir():
        subdirs: list[Path] = []
        try:
            for item in current_dir.iterdir():
                if not show_hidden and item.name.startswith("."):
                    continue
                if item.is_symlink():
                    continue
                try:
                    if item.is_dir():
                        subdirs.append(item)
                except OSError:
                    continue
        except OSError:
            pass
        subdirs.sort(key=lambda p: p.name.lower())
        for d in subdirs:
            entries.append(
                FolderEntry(
                    label=f"{d.name}/",
                    path=d,
                    kind="dir",
                    badge=inspect_dir_badge(d),
                )
            )
    return entries


def resolve_disk_free_str(path: Path) -> str:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        return f"{gp.format_bytes(usage.free)} free / {gp.format_bytes(usage.total)}"
    except OSError:
        return "N/A"


def validate_new_subfolder_name(name: str) -> str:
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("Folder name cannot be empty.")
    if "/" in cleaned or "\\" in cleaned or cleaned in (".", "..") or "\x00" in cleaned:
        raise ValueError("Enter a single subfolder name (no slashes or '..').")
    return cleaned


# ==============================================================================
# Interactive Curses TUI
# ==============================================================================


class FcoGPipeTui:
    """Full-screen curses TUI for selecting a folder, checking updates, and syncing FC Online."""

    def __init__(
        self,
        client: gp.GPipeClient,
        *,
        target_dir: Path | None = None,
        browse_root: Path | None = None,
        changed_exit_code: int = 0,
    ) -> None:
        self.client = client
        self.target_dir: Path | None = target_dir.expanduser() if target_dir else None
        self.browse_root: Path = (
            browse_root.expanduser()
            if browse_root
            else (self.target_dir.parent if self.target_dir else Path.cwd())
        )
        self.changed_exit_code = int(changed_exit_code)
        self.changed: bool = False

        self.plan: gp.DiffPlan | None = None
        self.raw_depots: dict[int, bytes] | None = None
        self.progress: gp.ProgressSnapshot | None = None
        self.last_error: str = ""

        self.logs: deque[str] = deque(maxlen=400)
        self.log_lock = threading.Lock()
        self.state_lock = threading.Lock()

        self.busy: bool = False
        self.busy_title: str = ""
        self.cancel_event = threading.Event()
        self.spinner_idx: int = 0
        self._has_colors: bool = False
        self._worker_thread: threading.Thread | None = None

    def log(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        with self.log_lock:
            for line in str(msg).splitlines():
                if line.strip():
                    self.logs.append(f"[{stamp}] {line}")

    def run(self) -> int:
        try:
            rc = curses.wrapper(self._main_loop)
        finally:
            self.cancel_event.set()
            worker = self._worker_thread
            if worker is not None and worker.is_alive():
                worker.join(timeout=3.0)
        if rc == 0 and self.changed and self.changed_exit_code:
            return self.changed_exit_code
        return rc

    def _color(self, pair_id: int) -> int:
        return curses.color_pair(pair_id) if self._has_colors else 0

    def _init_colors(self) -> None:
        if not curses.has_colors():
            self._has_colors = False
            return
        try:
            curses.start_color()
            try:
                curses.use_default_colors()
                bg = -1
            except curses.error:
                bg = curses.COLOR_BLACK
            curses.init_pair(1, curses.COLOR_GREEN, bg)    # Up to date / OK
            curses.init_pair(2, curses.COLOR_YELLOW, bg)   # Update / repair needed
            curses.init_pair(3, curses.COLOR_CYAN, bg)     # Active / info
            curses.init_pair(4, curses.COLOR_RED, bg)      # Error / danger
            curses.init_pair(5, curses.COLOR_BLACK, curses.COLOR_CYAN)   # Header bar
            curses.init_pair(6, curses.COLOR_BLACK, curses.COLOR_WHITE)  # Highlighted row
            self._has_colors = True
        except curses.error:
            self._has_colors = False

    def _safe_addstr(self, win: curses.window, y: int, x: int, text: str, attr: int = 0) -> None:
        h, w = win.getmaxyx()
        if y < 0 or y >= h or x < 0 or x >= w:
            return
        max_len = max(0, w - x - 1)
        if max_len <= 0:
            return
        try:
            win.addstr(y, x, text[:max_len], attr)
        except curses.error:
            pass

    def _status_badge_and_attr(self) -> tuple[str, int]:
        with self.state_lock:
            busy = self.busy
            err = self.last_error
            plan = self.plan
            target = self.target_dir
        if busy:
            return ("WORKING", self._color(3) | curses.A_BOLD)
        if target is None:
            return ("NO FOLDER SELECTED", self._color(2) | curses.A_BOLD)
        if err and plan is None:
            return ("ERROR", self._color(4) | curses.A_BOLD)
        if plan is None:
            return ("UNCHECKED", curses.A_DIM)
        label = plan.status_label
        if label == "UP TO DATE":
            return (label, self._color(1) | curses.A_BOLD)
        if label in ("UPDATE AVAILABLE", "REPAIR / SYNC NEEDED", "METADATA / CLEANUP"):
            return (label, self._color(2) | curses.A_BOLD)
        return (label, self._color(3) | curses.A_BOLD)

    # ---- Background Workers ----

    def _start_worker(self, title: str, fn: Callable[[], None]) -> bool:
        with self.state_lock:
            if self.busy:
                self.log("Task already running; press 'x' to cancel it first.")
                return False
            self.busy = True
            self.busy_title = title
            self.last_error = ""
            self.cancel_event.clear()

        def _runner() -> None:
            try:
                fn()
            except gp.GPipeCancelled:
                self.log("Operation cancelled by user.")
                with self.state_lock:
                    self.progress = None
            except Exception as exc:
                self.log(f"ERROR: {exc}")
                with self.state_lock:
                    self.last_error = str(exc)
            finally:
                with self.state_lock:
                    self.busy = False
                    self.busy_title = ""

        t = threading.Thread(target=_runner, daemon=True)
        self._worker_thread = t
        t.start()
        return True

    def _on_progress(self, snap: gp.ProgressSnapshot) -> None:
        with self.state_lock:
            self.progress = snap

    def _check_async(self, *, deep_verify: bool = False) -> None:
        target = self.target_dir
        if target is None:
            self.log("Select a target folder first ('f').")
            return
        mode = "Deep SHA-1 verification" if deep_verify else "Checking for updates"

        def _work() -> None:
            self.log(f"{mode} for {target}...")
            plan, raw_depots = self.client.build_diff_plan(
                target,
                deep_verify=deep_verify,
                progress_cb=self._on_progress,
                cancel_event=self.cancel_event,
            )
            with self.state_lock:
                self.plan = plan
                self.raw_depots = raw_depots
                self.progress = None
            self.log(
                f"Check complete [{plan.status_label}]: "
                f"Live build {plan.remote.build_id} ({plan.remote.build_name}) | "
                f"missing={len(plan.missing_files)}, modified={len(plan.modified_files)}, "
                f"unchanged={len(plan.unchanged_files)}, obsolete={len(plan.obsolete_files)}, "
                f"download={gp.format_bytes(plan.download_bytes)}."
            )

        self._start_worker(f"{mode}...", _work)

    def _sync_async(self, *, only_paths: set[str] | None = None) -> None:
        target = self.target_dir
        if target is None:
            self.log("Select a target folder first ('f').")
            return
        with self.state_lock:
            cached_plan = self.plan if (self.plan and self.plan.target_dir == target) else None
            cached_depots = self.raw_depots if cached_plan is not None else None

        title = (
            f"Quick test download ({', '.join(sorted(only_paths))})..."
            if only_paths
            else f"Syncing FC Online -> {target}..."
        )

        def _work() -> None:
            changed, _ = self.client.sync_game(
                target,
                plan=cached_plan,
                raw_depots=cached_depots,
                only_paths=only_paths,
                progress_cb=self._on_progress,
                log_cb=self.log,
                cancel_event=self.cancel_event,
            )
            if changed:
                self.changed = True
            # Refresh plan state after sync
            new_plan, new_depots = self.client.build_diff_plan(
                target,
                deep_verify=False,
                progress_cb=self._on_progress,
                cancel_event=self.cancel_event,
            )
            with self.state_lock:
                self.plan = new_plan
                self.raw_depots = new_depots
                self.progress = None

        self._start_worker(title, _work)

    # ---- Drawing ----

    def _draw(self, stdscr: curses.window) -> None:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        if h < 12 or w < 44:
            self._safe_addstr(stdscr, 0, 0, "Terminal too small (min 44x12)", curses.A_BOLD)
            stdscr.refresh()
            return

        with self.state_lock:
            target = self.target_dir
            plan = self.plan
            prog = self.progress
            busy = self.busy
            busy_title = self.busy_title
            last_err = self.last_error

        spinner = "|/-\\"[self.spinner_idx % 4] if busy else "*"
        header = (
            f" {spinner} FC Online GPipe Tester (TUI Only) | "
            f"App {self.client.app_id}/{self.client.branch_id} ({self.client.country}) | "
            f"LZ4: {self.client.lz4_backend_name} "
        )
        self._safe_addstr(stdscr, 0, 0, header.ljust(max(1, w - 1)), self._color(5) | curses.A_BOLD)

        badge_text, badge_attr = self._status_badge_and_attr()
        y = 2
        self._safe_addstr(stdscr, y, 1, "Target Folder : ", curses.A_BOLD)
        target_str = str(target) if target is not None else "<None — press 'f' to choose folder>"
        self._safe_addstr(stdscr, y, 17, target_str, self._color(3) if target else self._color(2))

        y += 1
        self._safe_addstr(stdscr, y, 1, "Status        : ", curses.A_BOLD)
        self._safe_addstr(stdscr, y, 17, f"[{badge_text}]", badge_attr)
        if target is not None:
            free_str = resolve_disk_free_str(target)
            self._safe_addstr(stdscr, y, 17 + len(badge_text) + 4, f"Disk: {free_str}", curses.A_DIM)

        y += 1
        if plan is not None:
            r = plan.remote
            loc = plan.local
            local_ver = (
                f"build {loc.local_build_id} ({loc.local_build_name})"
                if loc.local_build_id is not None
                else ("detected files (no .gpipe)" if loc.detected_game_files else "not installed")
            )
            self._safe_addstr(stdscr, y, 1, "Local Build   : ", curses.A_BOLD)
            self._safe_addstr(stdscr, y, 17, local_ver)
            if loc.has_mojitodata:
                self._safe_addstr(
                    stdscr,
                    y,
                    min(w - 22, 17 + len(local_ver) + 2),
                    "[mojitodata-safe]",
                    self._color(3),
                )
            y += 1
            self._safe_addstr(stdscr, y, 1, "Live Build    : ", curses.A_BOLD)
            self._safe_addstr(
                stdscr,
                y,
                17,
                f"build {r.build_id} ({r.build_name}) — {len(plan.depot_entries)} files "
                f"({gp.format_bytes(plan.total_build_bytes)})",
                self._color(1),
            )
            y += 1
            self._safe_addstr(stdscr, y, 1, "Diff Summary  : ", curses.A_BOLD)
            diff_line = (
                f"Missing: {len(plan.missing_files)}  |  Modified: {len(plan.modified_files)}  |  "
                f"Unchanged: {len(plan.unchanged_files)}  |  Obsolete: {len(plan.obsolete_files)}  |  "
                f"Download: {gp.format_bytes(plan.download_bytes)}"
            )
            diff_attr = self._color(2) | curses.A_BOLD if plan.download_bytes > 0 else self._color(1)
            self._safe_addstr(stdscr, y, 17, diff_line, diff_attr)
            y += 1
            cdn_str = ", ".join(f"{ep.base_url} (@{ep.concurrency})" for ep in r.cdn_endpoints)
            self._safe_addstr(stdscr, y, 1, "GPipe CDN     : ", curses.A_BOLD)
            self._safe_addstr(stdscr, y, 17, cdn_str, curses.A_DIM)
        else:
            self._safe_addstr(stdscr, y, 1, "Build Info    : ", curses.A_BOLD)
            if last_err:
                self._safe_addstr(stdscr, y, 17, last_err, self._color(4))
            else:
                self._safe_addstr(
                    stdscr,
                    y,
                    17,
                    "Press 'c' to check live FC Online build or 'f' to select a folder.",
                    curses.A_DIM,
                )
            y += 3

        # Progress bar area
        y += 1
        self._safe_addstr(stdscr, y, 0, "-" * max(1, w - 1), curses.A_DIM)
        y += 1
        if busy or prog is not None:
            msg = (prog.message if prog and prog.message else busy_title) or "Working..."
            self._safe_addstr(stdscr, y, 1, f"{spinner} {msg}", self._color(3) | curses.A_BOLD)
            y += 1
            if prog and prog.bytes_total > 0:
                pct = min(100.0, (prog.bytes_done / prog.bytes_total) * 100.0)
                bar_w = max(12, min(48, w - 42))
                filled = int((pct / 100.0) * bar_w)
                bar = "[" + ("=" * filled) + (">" if filled < bar_w else "") + ("." * max(0, bar_w - filled - 1)) + "]"
                stats = (
                    f" {bar} {pct:5.1f}%  {gp.format_bytes(prog.bytes_done)} / {gp.format_bytes(prog.bytes_total)}  "
                    f"{gp.format_bytes(prog.speed_bps)}/s  ETA {gp.format_duration(prog.eta_sec)}"
                )
                self._safe_addstr(stdscr, y, 1, stats, self._color(1) | curses.A_BOLD)
                y += 1
                self._safe_addstr(
                    stdscr,
                    y,
                    1,
                    f"Files: {prog.files_done}/{prog.files_total}  Current: {prog.current_file}",
                    curses.A_DIM,
                )
            elif prog and prog.files_total > 0:
                pct = min(100.0, (prog.files_done / prog.files_total) * 100.0)
                bar_w = max(12, min(48, w - 35))
                filled = int((pct / 100.0) * bar_w)
                bar = "[" + ("=" * filled) + ("." * max(0, bar_w - filled)) + "]"
                self._safe_addstr(
                    stdscr,
                    y,
                    1,
                    f" {bar} {pct:5.1f}%  ({prog.files_done}/{prog.files_total}) {prog.current_file}",
                    self._color(3),
                )
                y += 1
            else:
                y += 1
        else:
            self._safe_addstr(
                stdscr,
                y,
                1,
                "Idle — Ready. Tip: press 't' for a 1-file (~2 KB) live download smoke test.",
                curses.A_DIM,
            )
            y += 2

        # Activity Log Panel
        footer_y = h - 2
        y += 1
        if y < footer_y - 1:
            self._safe_addstr(stdscr, y, 0, " Activity Log ".ljust(max(1, w - 1), "-"), curses.A_BOLD)
            y += 1
            log_rows = max(0, footer_y - y)
            with self.log_lock:
                recent = list(self.logs)[-log_rows:] if log_rows > 0 else []
            for idx, line in enumerate(recent):
                attr = self._color(4) if "ERROR" in line else (self._color(1) if "complete" in line.lower() or " OK " in line else 0)
                self._safe_addstr(stdscr, y + idx, 1, line, attr)

        # Footer hotkeys
        self._safe_addstr(stdscr, footer_y, 0, "-" * max(1, w - 1), curses.A_DIM)
        if busy:
            keys = " [x] Cancel active operation   [q] Quit "
        else:
            keys = " [f] Folder  [c] Check  [v] Verify SHA-1  [u/Enter] Install/Update  [d] Diff  [t] 1-File Test  [q] Quit "
        self._safe_addstr(stdscr, footer_y + 1, 0, keys, self._color(5) | curses.A_BOLD)
        stdscr.refresh()

    # ---- Modals ----

    def _prompt_text_modal(self, stdscr: curses.window, title: str, prompt: str, initial: str = "") -> str | None:
        h, w = stdscr.getmaxyx()
        mh = min(h, max(6, min(h - 2, 7)))
        mw = min(w, max(20, min(w - 4, 86)))
        my = max(0, (h - mh) // 2)
        mx = max(0, (w - mw) // 2)
        win = curses.newwin(mh, mw, my, mx)
        win.keypad(True)
        buf = list(initial)
        curses.curs_set(1)
        try:
            while True:
                win.erase()
                win.box()
                self._safe_addstr(win, 0, 2, f" {title} ", self._color(5) | curses.A_BOLD)
                self._safe_addstr(win, 2, 2, prompt)
                field_w = max(1, mw - 6)
                val = "".join(buf)
                shown = val[-field_w:] if len(val) > field_w else val
                self._safe_addstr(win, 3, 2, shown.ljust(field_w), curses.A_UNDERLINE)
                self._safe_addstr(win, min(5, mh - 2), 2, "Enter: Confirm   Esc: Cancel", curses.A_DIM)
                try:
                    win.move(min(3, mh - 2), min(max(2, mw - 3), 2 + len(shown)))
                except curses.error:
                    pass
                win.refresh()

                ch = win.getch()
                if ch in (27,):  # Esc
                    return None
                if ch in (10, 13, curses.KEY_ENTER):
                    return "".join(buf).strip()
                if ch in (curses.KEY_BACKSPACE, 127, 8):
                    if buf:
                        buf.pop()
                elif 32 <= ch <= 126:
                    buf.append(chr(ch))
        finally:
            try:
                curses.curs_set(0)
            except curses.error:
                pass

    def _confirm_modal(self, stdscr: curses.window, title: str, lines: list[str]) -> bool:
        h, w = stdscr.getmaxyx()
        mh = min(h, max(6, min(h - 2, max(8, len(lines) + 6))))
        mw = min(w, max(20, min(w - 4, 82)))
        my = max(0, (h - mh) // 2)
        mx = max(0, (w - mw) // 2)
        win = curses.newwin(mh, mw, my, mx)
        win.keypad(True)
        while True:
            win.erase()
            win.box()
            self._safe_addstr(win, 0, 2, f" {title} ", self._color(5) | curses.A_BOLD)
            for idx, ln in enumerate(lines[: max(0, mh - 5)]):
                self._safe_addstr(win, 2 + idx, 2, ln)
            self._safe_addstr(
                win,
                max(1, mh - 2),
                2,
                "[y / Enter] Proceed     [n / Esc] Cancel",
                self._color(2) | curses.A_BOLD,
            )
            win.refresh()
            ch = win.getch()
            if ch in (ord("y"), ord("Y"), 10, 13, curses.KEY_ENTER):
                return True
            if ch in (ord("n"), ord("N"), 27, ord("q"), ord("Q")):
                return False

    def _diff_modal(self, stdscr: curses.window) -> None:
        with self.state_lock:
            plan = self.plan
        if plan is None:
            self.log("Run Check ('c') first to view the file diff.")
            return

        rows: list[tuple[str, str, int]] = []
        for f in sorted(plan.missing_files, key=lambda x: x.size, reverse=True):
            rows.append(("MISSING ", f"{f.rel_path}  [{f.sha1[:10]}]", self._color(3)))
        for f in sorted(plan.modified_files, key=lambda x: x.size, reverse=True):
            rows.append(("MODIFIED", f"{f.rel_path}  [{f.sha1[:10]}]", self._color(2)))
        for rel in sorted(plan.obsolete_files):
            rows.append(("OBSOLETE", rel, self._color(4)))
        if not rows:
            rows.append(("CLEAN   ", "All files match live build (nothing to download or delete).", self._color(1)))

        # Attach sizes cleanly for display
        size_map = {f.rel_path: gp.format_bytes(f.size) for f in plan.files_to_download}
        display_rows: list[tuple[str, int]] = []
        for tag, desc, attr in rows:
            rel_only = desc.split("  [", 1)[0]
            sz = size_map.get(rel_only, "")
            line = f" {tag}  {sz:>10}  {desc}" if sz else f" {tag}  {'':>10}  {desc}"
            display_rows.append((line, attr))

        h, w = stdscr.getmaxyx()
        mh = min(h, max(6, h - 4))
        mw = min(w, max(20, w - 4))
        my = max(0, (h - mh) // 2)
        mx = max(0, (w - mw) // 2)
        win = curses.newwin(mh, mw, my, mx)
        win.keypad(True)
        top = 0
        body_h = max(1, mh - 4)
        while True:
            win.erase()
            win.box()
            self._safe_addstr(
                win,
                0,
                2,
                f" Diff List — {len(plan.files_to_download)} to download ({gp.format_bytes(plan.download_bytes)}), {len(plan.obsolete_files)} obsolete ",
                self._color(5) | curses.A_BOLD,
            )
            for idx, (text, attr) in enumerate(display_rows[top : top + body_h]):
                self._safe_addstr(win, 1 + idx, 1, text, attr)
            self._safe_addstr(
                win,
                mh - 2,
                2,
                f"Showing {top + 1}-{min(len(display_rows), top + body_h)} of {len(display_rows)} | Up/Down/PgUp/PgDn: Scroll | q/Esc: Close",
                curses.A_DIM,
            )
            win.refresh()
            ch = win.getch()
            if ch in (27, ord("q"), ord("Q"), 10, 13):
                return
            if ch in (curses.KEY_UP, ord("k")):
                top = max(0, top - 1)
            elif ch in (curses.KEY_DOWN, ord("j")):
                top = min(max(0, len(display_rows) - body_h), top + 1)
            elif ch == curses.KEY_PPAGE:
                top = max(0, top - body_h)
            elif ch == curses.KEY_NPAGE:
                top = min(max(0, len(display_rows) - body_h), top + body_h)

    def _folder_picker_modal(self, stdscr: curses.window) -> Path | None:
        cur = self.target_dir if (self.target_dir and self.target_dir.is_dir()) else self.browse_root
        if not cur.is_dir():
            cur = Path.home() if Path.home().is_dir() else Path("/")

        detected = gp.detect_existing_fco_dirs(self.browse_root, max_depth=3)
        selected = 0
        scroll = 0
        status_note = ""

        while True:
            entries = list_folder_browser_entries(cur, detected_dirs=detected)
            if selected >= len(entries):
                selected = max(0, len(entries) - 1)

            h, w = stdscr.getmaxyx()
            mh = min(h, max(6, h - 2))
            mw = min(w, max(20, w - 4))
            my = max(0, (h - mh) // 2)
            mx = max(0, (w - mw) // 2)
            win = curses.newwin(mh, mw, my, mx)
            win.keypad(True)
            body_top = 4
            body_h = max(1, mh - 7)

            if selected < scroll:
                scroll = selected
            elif selected >= scroll + body_h:
                scroll = selected - body_h + 1

            win.erase()
            win.box()
            self._safe_addstr(
                win, 0, 2, " Select FC Online Target Folder (Install / Update) ", self._color(5) | curses.A_BOLD
            )
            self._safe_addstr(win, 1, 2, f"Current : {cur}", self._color(3) | curses.A_BOLD)
            self._safe_addstr(win, 2, 2, f"Storage : {resolve_disk_free_str(cur)}", curses.A_DIM)
            self._safe_addstr(win, 3, 1, "-" * max(1, mw - 2), curses.A_DIM)

            visible = entries[scroll : scroll + body_h]
            for rel_i, ent in enumerate(visible):
                abs_i = scroll + rel_i
                is_sel = abs_i == selected
                prefix = "> " if is_sel else "  "
                line = f"{prefix}{ent.label}"
                if ent.badge:
                    line += f"  {ent.badge}"
                if is_sel:
                    attr = self._color(6) | curses.A_BOLD
                elif ent.kind == "detected":
                    attr = self._color(1) | curses.A_BOLD
                elif ent.badge:
                    attr = self._color(2)
                else:
                    attr = 0
                self._safe_addstr(win, body_top + rel_i, 1, line.ljust(max(1, mw - 3)), attr)

            if status_note:
                self._safe_addstr(win, mh - 3, 2, status_note, self._color(2))
            self._safe_addstr(
                win,
                mh - 2,
                2,
                "Enter:Open  Space:Select Highlighted  s:Select Current  n:New Folder  p:Type Path  Esc:Cancel",
                self._color(5),
            )
            win.refresh()

            ch = win.getch()
            status_note = ""
            if ch in (27, ord("q"), ord("Q")):
                return None
            elif ch in (curses.KEY_UP, ord("k")):
                selected = max(0, selected - 1)
            elif ch in (curses.KEY_DOWN, ord("j")):
                selected = min(max(0, len(entries) - 1), selected + 1)
            elif ch in (curses.KEY_BACKSPACE, 127, 8, curses.KEY_LEFT):
                if cur.parent != cur:
                    cur = cur.parent
                    selected = 0
                    scroll = 0
            elif ch in (10, 13, curses.KEY_ENTER, curses.KEY_RIGHT):
                if entries:
                    ent = entries[selected]
                    if ent.kind == "detected":
                        return ent.path
                    if ent.path.is_dir():
                        cur = ent.path
                        selected = 0
                        scroll = 0
            elif ch == ord(" "):
                if entries:
                    ent = entries[selected]
                    if ent.kind == "parent":
                        return cur
                    return ent.path
                return cur
            elif ch in (ord("s"), ord("S")):
                return cur
            elif ch in (ord("n"), ord("N")):
                sub = self._prompt_text_modal(
                    stdscr, "Create New Subfolder", f"New folder inside {cur}:", initial="32837"
                )
                if sub:
                    try:
                        clean = validate_new_subfolder_name(sub)
                        new_dir = cur / clean
                        new_dir.mkdir(parents=True, exist_ok=True)
                        cur = new_dir
                        selected = 0
                        scroll = 0
                        status_note = f"Created and entered {new_dir} (press 's' to select it)."
                    except Exception as exc:
                        status_note = f"Could not create folder: {exc}"
            elif ch in (ord("p"), ord("P")):
                raw_path = self._prompt_text_modal(
                    stdscr, "Enter Target Folder Path", "Absolute path (created on install if missing):", initial=str(cur)
                )
                if raw_path:
                    chosen = Path(raw_path).expanduser()
                    if not chosen.is_absolute():
                        chosen = (cur / chosen).resolve()
                    return chosen

    # ---- Main Event Loop ----

    def _main_loop(self, stdscr: curses.window) -> int:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.nodelay(True)
        stdscr.keypad(True)
        self._init_colors()

        # If no target folder was supplied on CLI, immediately prompt user to select one!
        if self.target_dir is None:
            while True:
                h, w = stdscr.getmaxyx()
                self._draw(stdscr)
                if h >= 12 and w >= 44:
                    break
                ch = stdscr.getch()
                if ch in (ord("q"), ord("Q"), 27):
                    return 0
                time.sleep(0.08)
            chosen = self._folder_picker_modal(stdscr)
            if chosen is None:
                return 0
            self.target_dir = chosen
            self.log(f"Selected target folder: {chosen}")
            self._check_async(deep_verify=False)
        else:
            self.log(f"Target folder: {self.target_dir}")
            self._check_async(deep_verify=False)

        while True:
            self.spinner_idx += 1
            self._draw(stdscr)
            ch = stdscr.getch()
            if ch == -1:
                time.sleep(0.08)
                continue

            with self.state_lock:
                busy = self.busy
                plan = self.plan

            if ch in (ord("q"), ord("Q")):
                if busy:
                    if self._confirm_modal(
                        stdscr,
                        "Operation In Progress",
                        [
                            "A check or download is currently running.",
                            "Cancel it and quit? (Already completed files stay saved for resume.)",
                        ],
                    ):
                        self.cancel_event.set()
                        return 0
                    continue
                return 0

            if ch in (ord("x"), ord("X")):
                if busy:
                    self.cancel_event.set()
                    self.log("Cancelling active operation...")
                continue

            if busy:
                continue

            if ch in (ord("f"), ord("F")):
                chosen = self._folder_picker_modal(stdscr)
                if chosen is not None:
                    with self.state_lock:
                        self.target_dir = chosen
                        self.plan = None
                        self.raw_depots = None
                        self.last_error = ""
                    self.log(f"Switched target folder: {chosen}")
                    self._check_async(deep_verify=False)
            elif ch in (ord("c"), ord("C")):
                self._check_async(deep_verify=False)
            elif ch in (ord("v"), ord("V")):
                self._check_async(deep_verify=True)
            elif ch in (ord("d"), ord("D")):
                self._diff_modal(stdscr)
            elif ch in (ord("u"), ord("U"), 10, 13, curses.KEY_ENTER):
                if self.target_dir is None:
                    self.log("Select a folder first ('f').")
                    continue
                if plan is None:
                    self.log("Run Check ('c') first so download size can be verified.")
                    self._check_async(deep_verify=False)
                    continue
                if not plan.needs_action:
                    self.log(f"Already up to date (build {plan.remote.build_id}). Nothing to do.")
                    continue
                lines = [
                    f"Target folder : {self.target_dir}",
                    f"Remote build  : {plan.remote.build_id} ({plan.remote.build_name})",
                    f"Files to fetch: {len(plan.files_to_download)} ({gp.format_bytes(plan.download_bytes)})",
                    f"Obsolete clean: {len(plan.obsolete_files)} file(s)",
                    f"Disk space    : {resolve_disk_free_str(self.target_dir)}",
                ]
                if self._confirm_modal(stdscr, "Confirm FC Online Install / Update", lines):
                    self._sync_async(only_paths=None)
            elif ch in (ord("t"), ord("T")):
                if self.target_dir is None:
                    self.log("Select a folder first ('f').")
                    continue
                default_name = DEFAULT_QUICK_TEST_FILE
                if plan is not None and plan.depot_entries:
                    # Prefer DEFAULT_QUICK_TEST_FILE if present, else smallest non-empty file
                    names = {e.rel_path.lower(): e.rel_path for e in plan.depot_entries}
                    if default_name in names:
                        default_name = names[default_name]
                    else:
                        smallest = min(
                            (e for e in plan.depot_entries if e.size > 0),
                            key=lambda e: e.size,
                            default=plan.depot_entries[0],
                        )
                        default_name = smallest.rel_path
                picked = self._prompt_text_modal(
                    stdscr,
                    "Quick 1-File GPipe Smoke Test",
                    "Relative path in depot index to download & SHA-1 verify:",
                    initial=default_name,
                )
                if picked:
                    self._sync_async(only_paths={picked})


# ==============================================================================
# CLI Entrypoint
# ==============================================================================


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Garena GPipe FC Online Downloader & Updater (native Linux torrent/piece CDN client)."
        )
    )
    parser.add_argument(
        "--dir",
        default=None,
        help="Target FC Online install folder (if omitted in TUI, opens interactive folder picker)",
    )
    parser.add_argument(
        "--browse-root",
        default=None,
        help="Initial root directory for the interactive folder browser",
    )
    parser.add_argument("--app-id", type=int, default=gp.DEFAULT_APP_ID, help=f"Garena AppID (default: {gp.DEFAULT_APP_ID})")
    parser.add_argument("--branch-id", type=int, default=gp.DEFAULT_BRANCH_ID, help=f"Garena BranchID (default: {gp.DEFAULT_BRANCH_ID})")
    parser.add_argument("--country", default=gp.DEFAULT_COUNTRY, help=f"Region/country code (default: {gp.DEFAULT_COUNTRY})")
    parser.add_argument("--language", default=gp.DEFAULT_LANGUAGE, help=f"API language (default: {gp.DEFAULT_LANGUAGE})")
    parser.add_argument("--workers", type=int, default=0, help="Concurrent HTTP CDN workers (0 = auto from server @N)")
    parser.add_argument("--changed-exit-code", type=int, default=0, help="Exit code when files were modified (e.g. 20)")
    parser.add_argument(
        "--progress-markers",
        action="store_true",
        help="Emit structured [GARENA_PROGRESS] JSON lines to stdout for NAS ProgressTracker / Cockpit",
    )
    parser.add_argument(
        "--state-file",
        default=None,
        help="Optional path to persist JSON status snapshot (e.g. /var/lib/nas-game-updater/garena_state.json)",
    )
    parser.add_argument(
        "--subdir",
        default="",
        help="Relative subdir on NAS master drive recorded inside --state-file",
    )

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--tui", action="store_true", help="Launch interactive curses TUI (default)")
    mode.add_argument("--check", action="store_true", help="CLI check only (exits 0 up-to-date, 10 update/install needed)")
    mode.add_argument("--verify", action="store_true", help="CLI deep SHA-1 verify (exits 0 clean, 10 repair/update needed)")
    mode.add_argument("--sync", action="store_true", help="CLI install / update target folder non-interactively")
    mode.add_argument(
        "--repair",
        action="store_true",
        help="CLI deep SHA-1 verify + repair (re-downloads missing or corrupted files)",
    )
    mode.add_argument(
        "--test-file",
        metavar="REL_PATH",
        help="CLI quick smoke test: download & SHA-1 verify a single file (e.g. launcher_update.bat)",
    )
    return parser


def _run_cli_mode(client: gp.GPipeClient, args: argparse.Namespace) -> int:
    if not args.dir:
        print(
            "[ERROR] --dir is required in CLI mode (--check / --verify / --sync / --repair / --test-file).",
            file=sys.stderr,
        )
        return 2
    target = Path(args.dir).expanduser()
    state_file = Path(args.state_file).expanduser() if getattr(args, "state_file", None) else None
    subdir = str(getattr(args, "subdir", "") or "")
    emit_markers = bool(getattr(args, "progress_markers", False))
    cancel_event = threading.Event()
    last_marker = {"phase": "", "ts": 0.0}

    def _on_term(_signum: int, _frame: Any) -> None:
        cancel_event.set()

    prev_sigterm = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGTERM, _on_term)
    except (OSError, ValueError):
        prev_sigterm = None

    def _print_progress(snap: gp.ProgressSnapshot) -> None:
        if emit_markers:
            now = time.monotonic()
            phase_changed = snap.phase != last_marker["phase"]
            finished = snap.phase in ("done", "error", "cancelled") or (
                snap.bytes_total > 0 and snap.bytes_done >= snap.bytes_total
            )
            if phase_changed or finished or (now - last_marker["ts"]) >= 0.35:
                last_marker["phase"] = snap.phase
                last_marker["ts"] = now
                print(gp.format_progress_marker(snap), flush=True)
            return
        if sys.stdout.isatty() and snap.phase in ("download", "verify") and snap.bytes_total > 0:
            pct = (snap.bytes_done / snap.bytes_total) * 100.0
            tag = "VER" if snap.phase == "verify" else "DL"
            sys.stdout.write(
                f"\r[{tag}] {pct:5.1f}%  {gp.format_bytes(snap.bytes_done)}/{gp.format_bytes(snap.bytes_total)}  "
                f"{gp.format_bytes(snap.speed_bps)}/s  ETA {gp.format_duration(snap.eta_sec)}  "
                f"({snap.files_done}/{snap.files_total}) {snap.current_file[:36]:<36}"
            )
            sys.stdout.flush()

    progress_cb = _print_progress if (emit_markers or sys.stdout.isatty()) else None

    try:
        if args.check or args.verify:
            plan, _ = client.build_diff_plan(
                target,
                deep_verify=bool(args.verify),
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
            if sys.stdout.isatty() and not emit_markers:
                print()
            if emit_markers:
                _print_progress(
                    gp.ProgressSnapshot(
                        phase="done",
                        message=f"{plan.status_label}: build {plan.remote.build_id} ({plan.remote.build_name})",
                        bytes_done=plan.total_build_bytes if args.verify else 0,
                        bytes_total=plan.total_build_bytes if args.verify else 0,
                        files_done=len(plan.depot_entries),
                        files_total=len(plan.depot_entries),
                        verified_files=len(plan.unchanged_files),
                    )
                )
            print(f"Target Folder : {target}")
            print(f"Status        : {plan.status_label}")
            print(
                f"Local Build   : {plan.local.local_build_id or '-'} ({plan.local.local_build_name or 'not installed'})"
            )
            print(
                f"Live Build    : {plan.remote.build_id} ({plan.remote.build_name}) "
                f"— {len(plan.depot_entries)} files ({gp.format_bytes(plan.total_build_bytes)})"
            )
            print(
                f"Diff          : missing={len(plan.missing_files)}, modified={len(plan.modified_files)}, "
                f"unchanged={len(plan.unchanged_files)}, obsolete={len(plan.obsolete_files)}, "
                f"download={gp.format_bytes(plan.download_bytes)}"
            )
            print(f"LZ4 Backend   : {client.lz4_backend_name}")
            if state_file is not None:
                gp.write_state_file(
                    state_file,
                    gp.build_state_dict(
                        plan,
                        subdir=subdir,
                        post_sync=False,
                        deep_verified=bool(args.verify),
                        action="verify" if args.verify else "check",
                    ),
                )
            return OUTDATED_EXIT_CODE if plan.needs_action else 0

        only_paths = {args.test_file} if args.test_file else None
        is_repair = bool(getattr(args, "repair", False))
        changed, plan = client.sync_game(
            target,
            deep_verify=is_repair,
            only_paths=only_paths,
            progress_cb=progress_cb,
            log_cb=lambda m: print(f"\n[*] {m}" if (sys.stdout.isatty() and not emit_markers) else f"[*] {m}", flush=True),
            cancel_event=cancel_event,
        )
        if sys.stdout.isatty() and not emit_markers:
            print()
        if state_file is not None and only_paths is None:
            action_name = "repair" if is_repair else ("install" if not plan.local.is_installed else "update")
            gp.write_state_file(
                state_file,
                gp.build_state_dict(
                    plan,
                    subdir=subdir,
                    post_sync=True,
                    deep_verified=is_repair or plan.deep_verified,
                    action=action_name,
                ),
            )
        if changed and args.changed_exit_code:
            return int(args.changed_exit_code)
        return 0
    except (KeyboardInterrupt, gp.GPipeCancelled):
        if emit_markers:
            print(gp.format_progress_marker(gp.ProgressSnapshot(phase="cancelled", message="Cancelled by user")), flush=True)
        print("\n[WARN] Cancelled by user.", file=sys.stderr)
        return 130
    except gp.GPipeError as exc:
        if emit_markers:
            print(gp.format_progress_marker(gp.ProgressSnapshot(phase="error", message=str(exc))), flush=True)
        print(f"\n[ERROR] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        if emit_markers:
            print(gp.format_progress_marker(gp.ProgressSnapshot(phase="error", message=str(exc))), flush=True)
        print(f"\n[ERROR] Unexpected error: {exc}", file=sys.stderr)
        return 1
    finally:
        if prev_sigterm is not None:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    client = gp.GPipeClient(
        app_id=args.app_id,
        branch_id=args.branch_id,
        country=args.country,
        language=args.language,
        max_workers=args.workers,
    )

    if args.check or args.verify or args.sync or args.repair or args.test_file:
        return _run_cli_mode(client, args)

    tui = FcoGPipeTui(
        client,
        target_dir=Path(args.dir) if args.dir else None,
        browse_root=Path(args.browse_root) if args.browse_root else None,
        changed_exit_code=args.changed_exit_code,
    )
    return tui.run()


if __name__ == "__main__":
    sys.exit(main())
