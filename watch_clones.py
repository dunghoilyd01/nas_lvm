#!/usr/bin/env python3
"""
iSCSI Disconnect Watcher & Auto-Clone Refresher (`watch_clones.py`)
===================================================================
Lightweight daemon designed to run under systemd (`nas-clone-watcher.service`)
on `nas-host`.

Monitors active iSCSI sessions for each configured LVM thin clone
(`lv_game_pc1`, `lv_game_pc2`, `lv_game_pc3`). Whenever a client transitions
from CONNECTED -> DISCONNECTED and stays disconnected for `--debounce` seconds
(default 5s — short enough to finish refreshing before a restarting Windows or
Linux PC completes POST), it triggers:

    update_all_games.py --refresh-only --clones <clone_lv>

Safety guarantees:
  - Uses the same exclusive lock (`/run/lock/nas-game-updater.lock`) as
    `update_all_games.py` and `manage_games.py`. If a scheduled game update or
    `tiny10` VM run holds the lock, the refresh is deferred and retried every
    `--lock-retry-interval` seconds while the clone remains disconnected.
  - Never refreshes clones that are already idle at daemon startup (only
    refreshes after observing an ACTIVE -> DISCONNECTED transition).
  - If a client reconnects during the debounce window (or before a deferred
    retry runs), the pending refresh is cancelled automatically.
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import update_all_games as uag

SCRIPT_DIR = Path(__file__).resolve().parent
ORCHESTRATOR_PATH = SCRIPT_DIR / "update_all_games.py"

DEFAULT_POLL_INTERVAL = 2.0
DEFAULT_DEBOUNCE_SEC = 5.0
DEFAULT_LOCK_RETRY_SEC = 15.0
DEFAULT_REFRESH_TIMEOUT_SEC = 180


@dataclass
class WatcherConfig:
    vg: str = uag.DEFAULT_VG
    master_lv: str = uag.DEFAULT_MASTER_LV
    thinpool_lv: str = uag.DEFAULT_THINPOOL_LV
    clones: tuple[str, ...] = uag.DEFAULT_CLONES
    vm_name: str = uag.DEFAULT_VM_NAME
    run_as_user: str = field(default_factory=uag.resolve_default_run_as)
    lock_file: Path = Path(uag.DEFAULT_LOCK_FILE)
    log_dir: Path = SCRIPT_DIR / "logs"
    poll_interval: float = DEFAULT_POLL_INTERVAL
    debounce_sec: float = DEFAULT_DEBOUNCE_SEC
    lock_retry_sec: float = DEFAULT_LOCK_RETRY_SEC
    refresh_timeout_sec: int = DEFAULT_REFRESH_TIMEOUT_SEC
    dry_run: bool = False
    orchestrator_path: Path = ORCHESTRATOR_PATH
    python_bin: str = sys.executable


@dataclass
class CloneWatchState:
    """Per-clone connection & pending-refresh state."""

    state: str = "IDLE"  # "IDLE" | "ACTIVE" | "DISCONNECTING" | "RETRY_WAIT"
    disconnected_at: float | None = None
    next_retry_at: float | None = None
    last_sessions: tuple[str, ...] = ()


def log_msg(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    for line in str(message).splitlines() or [""]:
        print(f"[{stamp}] {line}", flush=True)


def query_clone_sessions_lio(
    vg: str,
    clones: tuple[str, ...],
    rtslib_mod: Any | None = None,
    configfs_root: Path = Path("/sys/kernel/config/target"),
) -> dict[str, list[str]] | None:
    """
    Query active LIO iSCSI sessions for each clone LV in a single RTSRoot pass.
    Returns None if `rtslib_fb` is unavailable.
    """
    if rtslib_mod is None:
        rtslib_mod = uag._import_rtslib()
    if rtslib_mod is None:
        return None

    result: dict[str, list[str]] = {c: [] for c in clones}
    clone_id_sets = {c: uag.clone_dev_identities(vg, c) for c in clones}

    root = rtslib_mod.RTSRoot()

    # Map each LIO storage object (plugin, name) -> matching clone LV name(s)
    so_to_clones: dict[tuple[str, str], list[str]] = {}
    for so in list(root.storage_objects):
        udev_path = getattr(so, "udev_path", None)
        if not udev_path:
            continue
        so_ids = uag.canonical_dev_identities(str(udev_path))
        matched = [c for c, c_ids in clone_id_sets.items() if c_ids & so_ids]
        if matched:
            key = (str(getattr(so, "plugin", "")), str(getattr(so, "name", "")))
            so_to_clones[key] = matched

    if not so_to_clones:
        return result

    for target in list(root.targets):
        for tpg in list(target.tpgs):
            tpg_clones: set[str] = set()
            for lun in list(tpg.luns):
                lun_so = getattr(lun, "storage_object", None)
                if lun_so is None:
                    continue
                key = (str(getattr(lun_so, "plugin", "")), str(getattr(lun_so, "name", "")))
                for c in so_to_clones.get(key, ()):
                    tpg_clones.add(c)

            if not tpg_clones:
                continue

            node_acls = list(getattr(tpg, "node_acls", []))
            sessions = uag.check_lio_tpg_active_sessions(
                target_wwn=str(target.wwn),
                tpg_tag=int(tpg.tag),
                configfs_root=configfs_root,
                node_acls=node_acls,
            )
            if sessions:
                label = f"{target.wwn}/tpg{int(tpg.tag)} ({', '.join(sessions)})"
                for c in tpg_clones:
                    if label not in result[c]:
                        result[c].append(label)

    return result


def query_clone_sessions_tgt(
    vg: str,
    clones: tuple[str, ...],
) -> dict[str, list[str]] | None:
    """Fallback query for `tgtd` (`tgtadm`) active I_T nexus sessions."""
    if not shutil.which("tgtadm"):
        return None
    res = uag.run_capture(
        ["tgtadm", "--lld", "iscsi", "--op", "show", "--mode", "target"],
        timeout=15,
    )
    if res.returncode != 0:
        return None

    luns = uag.parse_tgtadm_targets(res.stdout)
    result: dict[str, list[str]] = {c: [] for c in clones}
    clone_id_sets = {c: uag.clone_dev_identities(vg, c) for c in clones}

    for lun in luns:
        if not lun.active_sessions:
            continue
        lun_ids = uag.canonical_dev_identities(lun.backing_store)
        for c, c_ids in clone_id_sets.items():
            if c_ids & lun_ids:
                label = f"tgt:{lun.target_iqn} ({', '.join(lun.active_sessions)})"
                if label not in result[c]:
                    result[c].append(label)
    return result


def query_all_clone_sessions(
    cfg: WatcherConfig,
) -> dict[str, list[str]]:
    """
    Query active iSCSI sessions for all configured clones across LIO (primary)
    and `tgtadm` (fallback).
    """
    lio = query_clone_sessions_lio(cfg.vg, cfg.clones)
    if lio is not None:
        return lio
    tgt = query_clone_sessions_tgt(cfg.vg, cfg.clones)
    if tgt is not None:
        return tgt
    return {c: [] for c in cfg.clones}


def is_updater_lock_busy(lock_file: Path) -> bool:
    """Non-blocking probe to see if another updater holds the exclusive lock."""
    lock = uag.ExclusiveLock(lock_file)
    try:
        acquired = lock.acquire()
    except RuntimeError:
        return False
    if acquired:
        lock.release()
        return False
    return True


def trigger_clone_refresh(cfg: WatcherConfig, clone_lv: str) -> str:
    """
    Invoke `update_all_games.py --refresh-only --clones <clone_lv>`.

    Returns:
      - "OK"        : refresh succeeded (or dry-run succeeded)
      - "LOCK_BUSY" : lock is currently held by another updater run; caller should retry
      - "FAILED"    : refresh failed with an error
    """
    if is_updater_lock_busy(cfg.lock_file):
        log_msg(
            f"[WATCH] Lock {cfg.lock_file} is busy (another updater is running); "
            f"deferring refresh for {clone_lv}."
        )
        return "LOCK_BUSY"

    cmd = [
        cfg.python_bin,
        str(cfg.orchestrator_path),
        "--refresh-only",
        "--vg",
        cfg.vg,
        "--master-lv",
        cfg.master_lv,
        "--thinpool",
        cfg.thinpool_lv,
        "--clones",
        clone_lv,
        "--vm-name",
        cfg.vm_name,
        "--run-as",
        cfg.run_as_user,
        "--lock-file",
        str(cfg.lock_file),
        "--log-dir",
        str(cfg.log_dir),
    ]
    if cfg.dry_run:
        cmd.append("--dry-run")

    log_msg(f"[WATCH] Refreshing disconnected clone {cfg.vg}/{clone_lv} ...")
    try:
        proc = subprocess.run(
            cmd,
            text=True,
            capture_output=True,
            timeout=cfg.refresh_timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired:
        log_msg(
            f"[ERROR] Refresh for {cfg.vg}/{clone_lv} timed out after {cfg.refresh_timeout_sec}s."
        )
        return "FAILED"
    except OSError as exc:
        log_msg(f"[ERROR] Failed to launch updater for {clone_lv}: {exc}")
        return "FAILED"

    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
    if "Skipping overlapping run" in combined:
        log_msg(
            f"[WATCH] Another updater acquired {cfg.lock_file} concurrently; "
            f"will retry {clone_lv} shortly."
        )
        return "LOCK_BUSY"

    if proc.returncode == 0:
        log_msg(f"[WATCH] Clone {cfg.vg}/{clone_lv} refresh completed successfully.")
        return "OK"

    tail = "\n".join(combined.splitlines()[-8:]) if combined else "(no output)"
    log_msg(
        f"[ERROR] Clone {cfg.vg}/{clone_lv} refresh exited with code {proc.returncode}:\n{tail}"
    )
    return "FAILED"


class CloneDisconnectWatcher:
    """
    Stateful disconnect watcher for LVM/iSCSI thin clones.
    Designed with injectable clock/query/refresh callbacks for deterministic testing.
    """

    def __init__(
        self,
        cfg: WatcherConfig,
        query_fn: Callable[[WatcherConfig], dict[str, list[str]]] = query_all_clone_sessions,
        refresh_fn: Callable[[WatcherConfig, str], str] = trigger_clone_refresh,
        clock_fn: Callable[[], float] = time.monotonic,
        logger_fn: Callable[[str], None] = log_msg,
    ) -> None:
        self.cfg = cfg
        self.query_fn = query_fn
        self.refresh_fn = refresh_fn
        self.clock_fn = clock_fn
        self.log = logger_fn
        self.states: dict[str, CloneWatchState] = {c: CloneWatchState() for c in cfg.clones}
        self._initialized = False

    def step(self) -> list[tuple[str, str]]:
        """
        Execute one poll & transition cycle.
        Returns a list of `(clone_lv, outcome)` for any refreshes attempted in this step.
        """
        now = self.clock_fn()
        sessions_by_clone = self.query_fn(self.cfg)
        outcomes: list[tuple[str, str]] = []

        for clone_lv in self.cfg.clones:
            st = self.states[clone_lv]
            active = tuple(sessions_by_clone.get(clone_lv, ()))
            is_connected = bool(active)

            if not self._initialized:
                if is_connected:
                    st.state = "ACTIVE"
                    st.last_sessions = active
                    self.log(f"[WATCH] Initial state: {clone_lv} is ACTIVE ({'; '.join(active)})")
                else:
                    st.state = "IDLE"
                    self.log(f"[WATCH] Initial state: {clone_lv} is IDLE")
                continue

            if is_connected:
                if st.state == "DISCONNECTING":
                    self.log(
                        f"[WATCH] {clone_lv} reconnected within debounce window "
                        f"({'; '.join(active)}); cancelling pending refresh."
                    )
                elif st.state == "RETRY_WAIT":
                    self.log(
                        f"[WATCH] {clone_lv} reconnected before deferred refresh ran "
                        f"({'; '.join(active)}); cancelling retry."
                    )
                elif st.state == "IDLE":
                    self.log(f"[WATCH] {clone_lv} connected ({'; '.join(active)}).")

                st.state = "ACTIVE"
                st.disconnected_at = None
                st.next_retry_at = None
                st.last_sessions = active
                continue

            # Not connected:
            if st.state == "ACTIVE":
                st.state = "DISCONNECTING"
                st.disconnected_at = now
                st.next_retry_at = None
                self.log(
                    f"[WATCH] {clone_lv} disconnected; waiting {self.cfg.debounce_sec:.1f}s "
                    "debounce before refreshing."
                )
            elif st.state == "DISCONNECTING":
                assert st.disconnected_at is not None
                if (now - st.disconnected_at) >= self.cfg.debounce_sec:
                    outcome = self.refresh_fn(self.cfg, clone_lv)
                    outcomes.append((clone_lv, outcome))
                    if outcome == "LOCK_BUSY":
                        st.state = "RETRY_WAIT"
                        st.next_retry_at = now + self.cfg.lock_retry_sec
                    else:
                        st.state = "IDLE"
                        st.disconnected_at = None
                        st.next_retry_at = None
                        st.last_sessions = ()
            elif st.state == "RETRY_WAIT":
                assert st.next_retry_at is not None
                if now >= st.next_retry_at:
                    outcome = self.refresh_fn(self.cfg, clone_lv)
                    outcomes.append((clone_lv, outcome))
                    if outcome == "LOCK_BUSY":
                        st.next_retry_at = now + self.cfg.lock_retry_sec
                    else:
                        st.state = "IDLE"
                        st.disconnected_at = None
                        st.next_retry_at = None
                        st.last_sessions = ()

        if not self._initialized:
            self._initialized = True

        return outcomes


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Watch LIO/tgt iSCSI sessions for LVM game clones and automatically "
            "refresh each clone shortly after its client disconnects."
        )
    )
    parser.add_argument("--vg", default=uag.DEFAULT_VG, help=f"LVM VG (default: {uag.DEFAULT_VG})")
    parser.add_argument(
        "--master-lv",
        default=uag.DEFAULT_MASTER_LV,
        help=f"Master thin LV name (default: {uag.DEFAULT_MASTER_LV})",
    )
    parser.add_argument(
        "--thinpool",
        default=uag.DEFAULT_THINPOOL_LV,
        help=f"Thin pool LV name (default: {uag.DEFAULT_THINPOOL_LV})",
    )
    parser.add_argument(
        "--clones",
        default=",".join(uag.DEFAULT_CLONES),
        help=f"Comma-separated thin clone LV names to watch (default: {','.join(uag.DEFAULT_CLONES)})",
    )
    parser.add_argument(
        "--vm-name",
        default=uag.DEFAULT_VM_NAME,
        help=f"Incus Windows updater VM name (default: {uag.DEFAULT_VM_NAME})",
    )
    parser.add_argument(
        "--run-as",
        default=uag.resolve_default_run_as(),
        help="Non-root Linux user passed to update_all_games.py (default: nasuser)",
    )
    parser.add_argument(
        "--lock-file",
        default=uag.DEFAULT_LOCK_FILE,
        help=f"Shared lock file path (default: {uag.DEFAULT_LOCK_FILE})",
    )
    parser.add_argument(
        "--log-dir",
        default=str(SCRIPT_DIR / "logs"),
        help=f"Log directory passed to update_all_games.py (default: {SCRIPT_DIR / 'logs'})",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL,
        help=f"Seconds between iSCSI session polls (default: {DEFAULT_POLL_INTERVAL})",
    )
    parser.add_argument(
        "--debounce",
        type=float,
        default=DEFAULT_DEBOUNCE_SEC,
        help=f"Seconds a clone must stay disconnected before refreshing (default: {DEFAULT_DEBOUNCE_SEC})",
    )
    parser.add_argument(
        "--lock-retry-interval",
        type=float,
        default=DEFAULT_LOCK_RETRY_SEC,
        help=f"Seconds between retries if updater lock is busy (default: {DEFAULT_LOCK_RETRY_SEC})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Pass --dry-run to update_all_games.py when a disconnect triggers a refresh",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single status poll and exit (useful for diagnostics)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    clones = tuple(c.strip() for c in args.clones.split(",") if c.strip())
    if not clones:
        log_msg("[ERROR] --clones must specify at least one LV name.")
        return 2
    if args.poll_interval <= 0:
        log_msg("[ERROR] --poll-interval must be > 0.")
        return 2
    if args.debounce < 0:
        log_msg("[ERROR] --debounce must be >= 0.")
        return 2
    if args.lock_retry_interval <= 0:
        log_msg("[ERROR] --lock-retry-interval must be > 0.")
        return 2

    cfg = WatcherConfig(
        vg=args.vg,
        master_lv=args.master_lv,
        thinpool_lv=args.thinpool,
        clones=clones,
        vm_name=args.vm_name,
        run_as_user=args.run_as,
        lock_file=Path(args.lock_file),
        log_dir=Path(args.log_dir),
        poll_interval=args.poll_interval,
        debounce_sec=args.debounce,
        lock_retry_sec=args.lock_retry_interval,
        dry_run=args.dry_run,
    )

    if not cfg.dry_run and not args.once and os.geteuid() != 0:
        log_msg("[ERROR] watch_clones.py must run as root (via sudo or systemd service).")
        return 1

    log_msg(
        f"[WATCH] Starting NAS clone disconnect watcher "
        f"(vg={cfg.vg}, clones={','.join(cfg.clones)}, "
        f"poll={cfg.poll_interval}s, debounce={cfg.debounce_sec}s, dry_run={cfg.dry_run})"
    )

    watcher = CloneDisconnectWatcher(cfg)

    if args.once:
        watcher.step()
        return 0

    stop_requested = False

    def _handle_stop(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True
        log_msg(f"[WATCH] Received signal {signum}; shutting down cleanly...")

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    while not stop_requested:
        try:
            watcher.step()
        except Exception as exc:
            log_msg(f"[ERROR] Unexpected watcher poll error: {exc}")

        # Sleep in short slices so SIGTERM stops promptly
        deadline = time.monotonic() + cfg.poll_interval
        while not stop_requested:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.5, remaining))

    log_msg("[WATCH] Stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
