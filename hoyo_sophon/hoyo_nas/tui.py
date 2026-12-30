"""Interactive curses Terminal UI (TUI) for browsing, installing, updating, and removing HoYo games."""

from __future__ import annotations

from collections import deque
import curses
from pathlib import Path
import threading
import time
from typing import Callable

from .api import (
    HoyoApiError,
    RemoteGameCatalogEntry,
    SophonCategoryManifest,
    classify_sophon_manifests,
    format_bytes,
)
from .backends import BackendError, resolve_backend, terminate_active_subprocesses
from .engine import FileLock, GameAction, GameStatusPlan, HoyoNasEngine
from .scanner import AUDIO_CODE_TO_MARKER, DEFAULT_AUDIO_LANG, InstalledGame, directory_size_bytes

STANDARD_AUDIO_LABELS: dict[str, str] = {
    "ja-jp": "Japanese (Default)",
    "en-us": "English (US)",
    "zh-cn": "Chinese (Simplified)",
    "ko-kr": "Korean",
}

PREFERRED_AUDIO_ORDER: tuple[str, ...] = ("ja-jp", "en-us", "zh-cn", "ko-kr")

REGION_MODES: list[list[str]] = [
    ["OSREL"],
    ["CNREL"],
    ["OSREL", "CNREL"],
]


class HoyoNasTui:
    """Full-screen terminal interface for NAS HoYoPlay game management."""

    def __init__(
        self,
        engine: HoyoNasEngine,
        backend_choice: str = "auto",
        sophon_bin: str | None = None,
        threads: int = 0,
    ) -> None:
        self.engine = engine
        self.backend_choice = backend_choice
        self.sophon_bin = sophon_bin
        self.threads = threads

        self.plans: list[GameStatusPlan] = []
        self.selected_idx: int = 0
        self.scroll_offset: int = 0
        self.logs: deque[str] = deque(maxlen=300)
        self.log_lock = threading.Lock()
        self.state_lock = threading.Lock()

        self.busy: bool = False
        self.busy_title: str = ""
        self.spinner_idx: int = 0
        self.build_cache: dict[tuple[str, str, str], list[SophonCategoryManifest]] = {}
        self._has_colors: bool = False
        self._worker_thread: threading.Thread | None = None
        self._stopping = threading.Event()

        # Match initial region mode index
        self.region_mode_idx = 0
        for idx, rlist in enumerate(REGION_MODES):
            if [r.upper() for r in engine.regions] == rlist:
                self.region_mode_idx = idx
                break

    def log(self, msg: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        with self.log_lock:
            for line in str(msg).splitlines():
                if line.strip():
                    self.logs.append(f"[{stamp}] {line}")

    def run(self) -> int:
        self._stopping.clear()
        try:
            return curses.wrapper(self._main_loop)
        finally:
            self._stopping.set()
            terminate_active_subprocesses()
            with self.state_lock:
                worker = self._worker_thread
            if worker is not None and worker.is_alive():
                worker.join(timeout=3.0)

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
            curses.init_pair(1, curses.COLOR_GREEN, bg)    # Up to date
            curses.init_pair(2, curses.COLOR_YELLOW, bg)   # Update available
            curses.init_pair(3, curses.COLOR_CYAN, bg)     # Predownload available / staged
            curses.init_pair(4, curses.COLOR_MAGENTA, bg)  # Extract predownload (maintenance!)
            curses.init_pair(5, curses.COLOR_RED, bg)      # Danger / error
            curses.init_pair(6, curses.COLOR_BLACK, curses.COLOR_CYAN)  # Header / highlight bar
            self._has_colors = True
        except curses.error:
            self._has_colors = False

    def _status_badge_and_color(self, action: GameAction) -> tuple[str, int]:
        if action == GameAction.EXTRACT_PREDOWNLOAD:
            return ("EXTRACT READY", self._color(4) | curses.A_BOLD)
        if action == GameAction.UPDATE_AVAILABLE:
            return ("UPDATE AVAIL ", self._color(2) | curses.A_BOLD)
        if action == GameAction.PREDOWNLOAD_AVAILABLE:
            return ("PREDL AVAIL  ", self._color(3) | curses.A_BOLD)
        if action == GameAction.PREDOWNLOAD_STAGED:
            return ("PREDOWNLOADED", self._color(3))
        if action == GameAction.UP_TO_DATE:
            return ("UP TO DATE   ", self._color(1))
        return ("NOT INSTALLED", curses.A_DIM)

    def _refresh_catalog_async(self) -> None:
        def worker() -> None:
            try:
                plans = self.engine.build_status_plans()
                if not self._stopping.is_set():
                    with self.state_lock:
                        self.plans = plans
                        if self.selected_idx >= len(self.plans):
                            self.selected_idx = max(0, len(self.plans) - 1)
                    self.log(
                        f"Loaded {len(plans)} HoYoPlay games "
                        f"({sum(1 for p in plans if p.installed)} installed in {self.engine.games_root})."
                    )
            except Exception as exc:
                self.log(f"ERROR fetching catalog: {exc}")
            finally:
                with self.state_lock:
                    self.busy = False
                    self.busy_title = ""
                    if self._worker_thread is threading.current_thread():
                        self._worker_thread = None

        thread = threading.Thread(target=worker, daemon=True)
        with self.state_lock:
            if self.busy or self._stopping.is_set():
                return
            self.busy = True
            self.busy_title = f"Fetching HoYoPlay catalog ({'+'.join(self.engine.regions)})..."
            self._worker_thread = thread
        thread.start()

    def _run_background_task(self, title: str, fn: Callable[[], None]) -> None:
        def worker() -> None:
            try:
                with FileLock(self.engine.games_root):
                    fn()
            except Exception as exc:
                self.log(f"ERROR: {exc}")
            finally:
                if not self._stopping.is_set():
                    try:
                        plans = self.engine.build_status_plans()
                        with self.state_lock:
                            self.plans = plans
                            if self.selected_idx >= len(self.plans):
                                self.selected_idx = max(0, len(self.plans) - 1)
                    except Exception as refresh_exc:
                        self.log(f"Refresh error: {refresh_exc}")
                with self.state_lock:
                    self.busy = False
                    self.busy_title = ""
                    if self._worker_thread is threading.current_thread():
                        self._worker_thread = None

        thread = threading.Thread(target=worker, daemon=True)
        with self.state_lock:
            if self.busy or self._stopping.is_set():
                if self.busy:
                    self.log("Busy with current task; please wait for completion.")
                return
            self.busy = True
            self.busy_title = title
            self._worker_thread = thread
        thread.start()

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

    def _draw(self, stdscr: curses.window) -> None:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        if h < 6 or w < 20:
            self._safe_addstr(stdscr, 0, 0, "Terminal too small", curses.A_BOLD)
            stdscr.refresh()
            return

        with self.state_lock:
            plans = list(self.plans)
            busy = self.busy
            busy_title = self.busy_title
            reg_str = "+".join(self.engine.regions)
            if plans:
                self.selected_idx = min(max(0, self.selected_idx), len(plans) - 1)
            else:
                self.selected_idx = 0
            selected_idx = self.selected_idx

        # Top title bar
        spinner = "|/-\\"[self.spinner_idx % 4] if busy else "*"
        header = (
            f" {spinner} HoYoPlay Sophon NAS Manager | Dir: {self.engine.games_root} "
            f"| Regions: {reg_str} | Backend: {self.backend_choice} "
        )
        self._safe_addstr(stdscr, 0, 0, header.ljust(max(1, w - 1)), self._color(6) | curses.A_BOLD)

        # Layout heights (adapt cleanly for short terminals so log panel never overlaps footer)
        detail_h = 4
        footer_h = 2
        table_top = 2
        foot_y = h - footer_h
        avail_body = max(1, foot_y - table_top)
        if avail_body <= detail_h + 3:
            log_h = 0
            table_h = max(1, avail_body - detail_h)
        else:
            log_h = max(3, min(11, avail_body // 3))
            table_h = max(1, avail_body - detail_h - log_h)

        # Column headers
        col_hdr = (
            f" {'STATUS':<13}  {'GAME':<26} {'REG':<5} {'LOCAL':<9} "
            f"{'LIVE':<9} {'PREDL':<9} {'AUDIO'}"
        )
        self._safe_addstr(stdscr, 1, 0, col_hdr.ljust(max(1, w - 1)), curses.A_BOLD | curses.A_UNDERLINE)

        # Adjust scroll window
        if selected_idx < self.scroll_offset:
            self.scroll_offset = selected_idx
        elif selected_idx >= self.scroll_offset + table_h:
            self.scroll_offset = selected_idx - table_h + 1

        if not plans:
            msg = " Loading catalog..." if busy else " No games loaded. Press 'r' to retry."
            self._safe_addstr(stdscr, table_top, 1, msg, curses.A_DIM)
        else:
            visible = plans[self.scroll_offset : self.scroll_offset + table_h]
            for idx_rel, plan in enumerate(visible):
                row_y = table_top + idx_rel
                abs_idx = self.scroll_offset + idx_rel
                is_sel = abs_idx == selected_idx

                badge, badge_attr = self._status_badge_and_color(plan.action)
                entry = plan.catalog
                inst = plan.installed

                local_v = inst.local_version if inst else "-"
                live_v = entry.main_branch.tag if entry.main_branch else "-"
                pre_v = entry.pre_download_branch.tag if entry.pre_download_branch else "-"
                audio_s = (",".join(inst.audio_langs) or "bundled") if inst else "-"
                gname = entry.name[:25]

                prefix = ">" if is_sel else " "
                row_attr = curses.A_REVERSE if is_sel else 0

                if is_sel:
                    full_line = (
                        f"{prefix}{badge:<13}  {gname:<26} {entry.region:<5} "
                        f"{local_v:<9} {live_v:<9} {pre_v:<9} {audio_s}"
                    )
                    self._safe_addstr(stdscr, row_y, 0, full_line.ljust(max(1, w - 1)), row_attr | curses.A_BOLD)
                else:
                    self._safe_addstr(stdscr, row_y, 0, prefix)
                    self._safe_addstr(stdscr, row_y, 1, f"{badge:<13}", badge_attr)
                    rest = (
                        f"  {gname:<26} {entry.region:<5} {local_v:<9} "
                        f"{live_v:<9} {pre_v:<9} {audio_s}"
                    )
                    self._safe_addstr(stdscr, row_y, 14, rest)

        # Details section
        det_y = table_top + table_h
        if det_y < foot_y:
            self._safe_addstr(stdscr, det_y, 0, "-" * max(1, w - 1), curses.A_DIM)
        if plans and 0 <= selected_idx < len(plans):
            sel = plans[selected_idx]
            path_str = (
                str(sel.installed.install_path)
                if sel.installed
                else f"{self.engine._default_target_dir_for_new_install(sel.catalog)} (not installed)"
            )
            if det_y + 1 < foot_y:
                self._safe_addstr(
                    stdscr,
                    det_y + 1,
                    1,
                    f"Selected: {sel.catalog.name} [{sel.catalog.biz} / id={sel.catalog.game_id}]",
                    curses.A_BOLD,
                )
            if det_y + 2 < foot_y:
                self._safe_addstr(stdscr, det_y + 2, 1, f"Path    : {path_str}")
            if det_y + 3 < foot_y:
                self._safe_addstr(stdscr, det_y + 3, 1, f"State   : {sel.detail}", self._color(3))

        # Log panel
        log_top = det_y + detail_h
        log_lines_avail = max(0, foot_y - (log_top + 1))
        if log_top < foot_y:
            status_title = f" Busy: {busy_title} " if busy else " Activity Log "
            sep = f"---{status_title}".ljust(max(1, w - 1), "-")
            self._safe_addstr(
                stdscr,
                log_top,
                0,
                sep,
                self._color(2) | curses.A_BOLD if busy else curses.A_DIM,
            )

        if log_lines_avail > 0:
            with self.log_lock:
                recent_logs = list(self.logs)[-log_lines_avail:]
            for i, line in enumerate(recent_logs):
                self._safe_addstr(stdscr, log_top + 1 + i, 1, line)

        # Keybindings footer
        self._safe_addstr(stdscr, foot_y, 0, "-" * max(1, w - 1), curses.A_DIM)
        keys_help = (
            " [Enter/i] Install/Voice  [u] Update/Extract  [p] Predownload  "
            "[a] Sync All  [x/Del] Uninstall  [g] Region  [r] Refresh  [q] Quit"
        )
        self._safe_addstr(stdscr, foot_y + 1, 0, keys_help, curses.A_BOLD)
        stdscr.refresh()

    def _prompt_install_modal(
        self,
        stdscr: curses.window,
        plan: GameStatusPlan,
    ) -> list[str] | None:
        """Interactive modal allowing voice-pack multi-select with Sophon getBuild sizes."""
        entry = plan.catalog
        assert entry.main_branch is not None

        # Fetch Sophon getBuild manifests once per (biz, package_id, tag) to display real sizes
        cache_key = (entry.biz, entry.main_branch.package_id, entry.main_branch.tag)
        manifests = self.build_cache.get(cache_key)
        if manifests is None:
            try:
                manifests = self.engine.api.fetch_sophon_build(entry.region, entry.main_branch)
                self.build_cache[cache_key] = manifests
            except HoyoApiError as exc:
                self.log(f"Note: getBuild size lookup skipped ({exc}); using standard language list.")
                manifests = []

        by_field = {m.matching_field.lower(): m for m in manifests}
        core_pkgs, raw_voice_codes = classify_sophon_manifests(manifests, entry.biz)

        base_dl = sum((by_field[p].compressed_size for p in core_pkgs if p in by_field), 0)
        base_unpacked = sum((by_field[p].uncompressed_size for p in core_pkgs if p in by_field), 0)
        core_label = "+".join(core_pkgs)

        # Bundled-audio titles (e.g. Honkai Impact 3rd: game + asb, no separate voice packs)
        if not raw_voice_codes or not entry.supports_voice_packs:
            stdscr.nodelay(False)
            try:
                while True:
                    self._draw(stdscr)
                    h, w = stdscr.getmaxyx()
                    if h < 9 or w < 24:
                        self.log("Terminal too small to display install dialog.")
                        return None
                    mw = min(w - 4, 74)
                    mh = min(h - 2, 9)
                    my = max(1, (h - mh) // 2)
                    mx = max(2, (w - mw) // 2)
                    inner_w = max(1, mw - 4)

                    win = curses.newwin(mh, mw, my, mx)
                    win.keypad(True)
                    win.box()
                    title = f" Install: {entry.name} (v{entry.main_branch.tag}) "[:inner_w]
                    self._safe_addstr(win, 0, max(2, (mw - len(title)) // 2), title, curses.A_BOLD)
                    base_info = (
                        f"Core Packages ({core_label}): {format_bytes(base_dl)} DL / "
                        f"{format_bytes(base_unpacked)} Unpacked"
                        if base_unpacked
                        else f"Core Packages ({core_label}): Required"
                    )
                    self._safe_addstr(win, 2, 2, base_info[:inner_w])
                    self._safe_addstr(
                        win,
                        4,
                        2,
                        "Audio is bundled inside core packages (no separate voice pack selection)."[:inner_w],
                        curses.A_DIM,
                    )
                    self._safe_addstr(
                        win,
                        6,
                        2,
                        "Press Enter to download/install, or Esc / q to cancel."[:inner_w],
                        self._color(3) | curses.A_BOLD,
                    )
                    win.refresh()
                    ch = win.getch()
                    if ch == curses.KEY_RESIZE:
                        continue
                    if ch in (27, ord("q"), ord("Q")):
                        return None
                    if ch in (curses.KEY_ENTER, 10, 13):
                        return []
            finally:
                stdscr.nodelay(True)

        # Collect only true voice-over language codes (excludes ZZZ numeric & quest packs), ja-jp first
        order_rank = {code: idx for idx, code in enumerate(PREFERRED_AUDIO_ORDER)}
        audio_codes = sorted(
            dict.fromkeys(raw_voice_codes),
            key=lambda c: (order_rank.get(c, 99), c),
        )

        existing = set(plan.installed.audio_langs) if plan.installed else {DEFAULT_AUDIO_LANG}
        checked: set[str] = set(existing) & set(audio_codes)
        if not checked and audio_codes:
            checked.add(DEFAULT_AUDIO_LANG if DEFAULT_AUDIO_LANG in audio_codes else audio_codes[0])

        cursor = audio_codes.index(DEFAULT_AUDIO_LANG) if DEFAULT_AUDIO_LANG in audio_codes else 0
        warn_empty = False
        stdscr.nodelay(False)
        try:
            while True:
                self._draw(stdscr)
                h, w = stdscr.getmaxyx()
                if h < 9 or w < 24:
                    self.log("Terminal too small to display install dialog.")
                    return None
                mw = min(w - 4, 74)
                mh = min(h - 2, len(audio_codes) + 10)
                my = max(1, (h - mh) // 2)
                mx = max(2, (w - mw) // 2)
                inner_w = max(1, mw - 4)

                win = curses.newwin(mh, mw, my, mx)
                win.keypad(True)
                win.box()

                title = f" Install / Configure: {entry.name} (v{entry.main_branch.tag}) "[:inner_w]
                self._safe_addstr(win, 0, max(2, (mw - len(title)) // 2), title, curses.A_BOLD)

                base_info = (
                    f"Core Game Package: {format_bytes(base_dl)} DL / {format_bytes(base_unpacked)} Unpacked"
                    if base_unpacked
                    else "Core Game Package: Required"
                )
                self._safe_addstr(win, 2, 2, base_info[:inner_w])
                self._safe_addstr(
                    win,
                    3,
                    2,
                    "Select Voice-Over Packs (Space=Toggle, Enter=Confirm, Esc=Cancel):"[:inner_w],
                    curses.A_DIM,
                )

                # Compute total sizes across ALL checked packs even if rows are clipped
                total_dl = base_dl
                total_unpacked = base_unpacked
                for code in checked:
                    m_info = by_field.get(code)
                    if m_info and m_info.uncompressed_size:
                        total_dl += m_info.compressed_size
                        total_unpacked += m_info.uncompressed_size

                max_visible_rows = max(1, mh - 8)
                scroll = 0
                if cursor >= max_visible_rows:
                    scroll = cursor - max_visible_rows + 1
                visible_codes = audio_codes[scroll : scroll + max_visible_rows]

                for rel_idx, code in enumerate(visible_codes):
                    abs_idx = scroll + rel_idx
                    mark = "[x]" if code in checked else "[ ]"
                    label = STANDARD_AUDIO_LABELS.get(code, code)
                    m_info = by_field.get(code)
                    size_txt = ""
                    if m_info and m_info.uncompressed_size:
                        size_txt = (
                            f" ({format_bytes(m_info.compressed_size)} DL / "
                            f"{format_bytes(m_info.uncompressed_size)})"
                        )

                    line = f" {mark} {code:<7} - {label}{size_txt}"
                    attr = curses.A_REVERSE | curses.A_BOLD if abs_idx == cursor else 0
                    self._safe_addstr(win, 5 + rel_idx, 2, line[:inner_w].ljust(inner_w), attr)

                if warn_empty and mh >= 8:
                    self._safe_addstr(
                        win,
                        mh - 2,
                        2,
                        "Please select at least one voice-over pack (press Space)."[:inner_w],
                        self._color(5) | curses.A_BOLD,
                    )
                elif total_unpacked and mh >= 8:
                    tot_str = (
                        f"Estimated Total: {format_bytes(total_dl)} download / "
                        f"{format_bytes(total_unpacked)} on disk"
                    )
                    self._safe_addstr(win, mh - 2, 2, tot_str[:inner_w], self._color(3) | curses.A_BOLD)

                win.refresh()
                ch = win.getch()
                if ch == curses.KEY_RESIZE:
                    continue
                if ch in (27, ord("q"), ord("Q")):
                    return None
                if ch in (curses.KEY_UP, ord("k")) and cursor > 0:
                    cursor -= 1
                elif ch in (curses.KEY_DOWN, ord("j")) and cursor < len(audio_codes) - 1:
                    cursor += 1
                elif ch == ord(" "):
                    c = audio_codes[cursor]
                    if c in checked:
                        checked.remove(c)
                    else:
                        checked.add(c)
                        warn_empty = False
                elif ch in (curses.KEY_ENTER, 10, 13):
                    if not checked:
                        warn_empty = True
                        continue
                    return sorted(checked)
        finally:
            stdscr.nodelay(True)

    def _prompt_uninstall_modal(self, stdscr: curses.window, plan: GameStatusPlan) -> bool:
        """Confirmation modal before deleting an installed game folder (calculates size asynchronously)."""
        inst = plan.installed
        if inst is None:
            return False

        size_holder: dict[str, int | None] = {"bytes": None}
        stop_event = threading.Event()

        def _calc_size() -> None:
            if stop_event.is_set():
                return
            size_holder["bytes"] = directory_size_bytes(inst.install_path)

        calc_thread = threading.Thread(target=_calc_size, daemon=True)
        calc_thread.start()

        stdscr.nodelay(True)
        try:
            while True:
                self._draw(stdscr)
                h, w = stdscr.getmaxyx()
                if h < 9 or w < 24:
                    self.log("Terminal too small to display uninstall confirmation.")
                    return False
                mw = min(w - 4, 72)
                mh = min(h - 2, 9)
                inner_w = max(1, mw - 4)
                win = curses.newwin(mh, mw, max(1, (h - mh) // 2), max(2, (w - mw) // 2))
                win.keypad(True)
                win.timeout(150)
                win.box()
                title = " Confirm Uninstall / Removal "[:inner_w]
                self._safe_addstr(win, 0, max(2, (mw - len(title)) // 2), title, self._color(5) | curses.A_BOLD)
                self._safe_addstr(win, 2, 2, f"Game : {inst.name} (v{inst.local_version})"[:inner_w], curses.A_BOLD)
                self._safe_addstr(win, 3, 2, f"Path : {inst.install_path}"[:inner_w])
                cur_size = size_holder["bytes"]
                size_label = (
                    f"{format_bytes(cur_size)} (will be permanently deleted)"
                    if cur_size is not None
                    else "Calculating... (will be permanently deleted)"
                )
                self._safe_addstr(win, 4, 2, f"Size : {size_label}"[:inner_w])
                self._safe_addstr(
                    win,
                    6,
                    2,
                    "Press 'y' to DELETE permanently, or any other key to cancel."[:inner_w],
                    self._color(2),
                )
                win.refresh()
                ch = win.getch()
                if ch == -1 or ch == curses.KEY_RESIZE:
                    continue
                return ch in (ord("y"), ord("Y"))
        finally:
            stop_event.set()
            stdscr.nodelay(True)

    def _get_selected_plan(self) -> tuple[bool, GameStatusPlan | None, list[GameStatusPlan]]:
        with self.state_lock:
            busy = self.busy
            plans = list(self.plans)
            sel = plans[self.selected_idx] if plans and 0 <= self.selected_idx < len(plans) else None
            return busy, sel, plans

    def _main_loop(self, stdscr: curses.window) -> int:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self._init_colors()
        stdscr.keypad(True)
        stdscr.nodelay(True)

        self._refresh_catalog_async()

        while True:
            self._draw(stdscr)
            with self.state_lock:
                if self.busy:
                    self.spinner_idx += 1

            ch = stdscr.getch()
            if ch == -1:
                time.sleep(0.08)
                continue

            if ch in (ord("q"), ord("Q")):
                with self.state_lock:
                    is_busy = self.busy
                if is_busy:
                    self.log("Task still running! Wait for completion or press Ctrl+C to abort.")
                else:
                    return 0

            elif ch in (curses.KEY_UP, ord("k")):
                with self.state_lock:
                    if self.selected_idx > 0:
                        self.selected_idx -= 1

            elif ch in (curses.KEY_DOWN, ord("j")):
                with self.state_lock:
                    if self.selected_idx < len(self.plans) - 1:
                        self.selected_idx += 1

            elif ch in (ord("r"), ord("R")):
                self._refresh_catalog_async()

            elif ch in (ord("g"), ord("G")):
                switched = False
                with self.state_lock:
                    if not self.busy:
                        self.region_mode_idx = (self.region_mode_idx + 1) % len(REGION_MODES)
                        self.engine.regions = list(REGION_MODES[self.region_mode_idx])
                        switched = True
                if switched:
                    self._refresh_catalog_async()

            elif ch in (curses.KEY_ENTER, 10, 13, ord("i"), ord("I")):
                busy, sel, _ = self._get_selected_plan()
                if not busy and sel is not None:
                    chosen_langs = self._prompt_install_modal(stdscr, sel)
                    if chosen_langs is not None:
                        task_label = (
                            f"Configuring voice packs for {sel.catalog.name}"
                            if (sel.installed and sel.catalog.supports_voice_packs)
                            else f"Installing {sel.catalog.name}"
                        )

                        def do_install(
                            s: GameStatusPlan = sel,
                            langs: list[str] = chosen_langs,
                        ) -> None:
                            backend = resolve_backend(self.backend_choice, self.sophon_bin, self.threads)
                            self.engine.install_or_add_voice_packs(
                                s, langs, backend, self.log, merge_existing=False
                            )

                        self._run_background_task(task_label, do_install)

            elif ch in (ord("u"), ord("U")):
                busy, sel, _ = self._get_selected_plan()
                if not busy and sel is not None:
                    if sel.action in (GameAction.EXTRACT_PREDOWNLOAD, GameAction.UPDATE_AVAILABLE):
                        def do_upd(s: GameStatusPlan = sel) -> None:
                            backend = resolve_backend(self.backend_choice, self.sophon_bin, self.threads)
                            self.engine.execute_plan(s, backend, self.log)

                        self._run_background_task(f"Updating {sel.catalog.name}", do_upd)
                    else:
                        self.log(f"[{sel.catalog.name}] No live update or maintenance extraction pending.")

            elif ch in (ord("p"), ord("P")):
                busy, sel, _ = self._get_selected_plan()
                if not busy and sel is not None:
                    if sel.action == GameAction.PREDOWNLOAD_AVAILABLE:
                        def do_pre(s: GameStatusPlan = sel) -> None:
                            backend = resolve_backend(self.backend_choice, self.sophon_bin, self.threads)
                            self.engine.execute_plan(s, backend, self.log)

                        self._run_background_task(f"Predownloading {sel.catalog.name}", do_pre)
                    else:
                        self.log(f"[{sel.catalog.name}] No new predownload available ({sel.detail}).")

            elif ch in (ord("a"), ord("A")):
                busy, _, plans = self._get_selected_plan()
                if not busy and plans:
                    priority = {
                        GameAction.EXTRACT_PREDOWNLOAD: 0,
                        GameAction.UPDATE_AVAILABLE: 1,
                        GameAction.PREDOWNLOAD_AVAILABLE: 2,
                    }
                    actionable = sorted(
                        [p for p in plans if p.needs_sync_work],
                        key=lambda p: priority.get(p.action, 99),
                    )
                    if not actionable:
                        self.log("All installed games are already up to date & predownloaded.")
                    else:
                        def do_all(items: list[GameStatusPlan] = actionable) -> None:
                            backend = resolve_backend(self.backend_choice, self.sophon_bin, self.threads)
                            for item in items:
                                if self._stopping.is_set():
                                    break
                                try:
                                    self.engine.execute_plan(item, backend, self.log)
                                except Exception as exc:
                                    self.log(f"ERROR processing {item.catalog.name} ({item.catalog.biz}): {exc}")

                        self._run_background_task(f"Syncing {len(actionable)} game(s)", do_all)

            elif ch in (ord("x"), ord("X"), curses.KEY_DC):
                busy, sel, _ = self._get_selected_plan()
                if not busy and sel is not None:
                    if sel.installed is None:
                        self.log(f"[{sel.catalog.name}] Not installed.")
                    elif self._prompt_uninstall_modal(stdscr, sel):
                        inst = sel.installed

                        def do_rm(target: InstalledGame = inst) -> None:
                            self.engine.uninstall_game(target, self.log)

                        self._run_background_task(f"Removing {inst.name}", do_rm)
