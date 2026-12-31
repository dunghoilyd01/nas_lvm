#!/usr/bin/env python3
"""
iSCSI Disconnect Watcher & Auto-Clone Refresher (`watch_clones.py`)
===================================================================
Lightweight daemon designed to run under systemd (`nas-clone-watcher.service`)
on the NAS host.

Monitors active iSCSI sessions (via `clone_serving.py`) for each configured LVM
thin clone (`lv_game_pc1`, `lv_game_pc2`, `lv_game_pc3`):
  - Clones start and remain in `IDLE` state by default.
  - Whenever a connected client transitions from `ACTIVE` -> disconnected and
    stays disconnected for `--disconnect-delay` / `--debounce` seconds
    (default 5s — short enough to finish refreshing before a restarting Windows
    or Linux PC completes POST), it triggers:

        refresh_clones.py --clones <clone_lv>

Safety guarantees:
  - Uses the shared exclusive lock (`/run/lock/nas-game-updater.lock`). If a
    scheduled game update, manual manager, or `tiny10` VM run holds the lock,
    the refresh is deferred and retried every `--lock-retry-interval` seconds
    while the clone remains disconnected.
  - Never refreshes clones that are already `IDLE` at daemon startup (only
    refreshes after observing an `ACTIVE` -> disconnected transition).
  - If a client reconnects during the disconnect delay (or before a deferred
    retry runs), the pending refresh is cancelled automatically.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
import inspect
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable

# Avoid writing root-owned __pycache__/*.pyc inside the user's repo when invoked via sudo/systemd
if os.geteuid() == 0:
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import clone_serving as cs
import merge_clone_changes as mcc
import nas_common as nc

_ORIG_SUBPROCESS_RUN = subprocess.run
_MAINTENANCE_MASTER_TARGET = "master"
_DEFAULT_MAINTENANCE_STATE_DIR = Path("/var/lib/nas-game-updater/maintenance")
_SAFE_MAINTENANCE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _default_maintenance_state_dir() -> Path:
    mm_mod = sys.modules.get("maintenance_mount")
    if mm_mod is not None:
        return mm_mod.default_state_dir()
    override = nc.resolve_env_value("NAS_MAINTENANCE_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return _DEFAULT_MAINTENANCE_STATE_DIR


def _is_maintenance_managed(
    target: str,
    vg: str,
    state_dir: Path | None = None,
    *,
    master_lv: str | None = None,
) -> bool:
    """Lightweight check matching `maintenance_mount.is_managed()` without eager import."""
    mm_mod = sys.modules.get("maintenance_mount")
    if mm_mod is not None:
        return bool(mm_mod.is_managed(target, vg, state_dir, master_lv=master_lv))
    base = state_dir or _default_maintenance_state_dir()
    master_aliases = {_MAINTENANCE_MASTER_TARGET, nc.DEFAULT_MASTER_LV}
    if master_lv:
        master_aliases.add(master_lv)
    name = _MAINTENANCE_MASTER_TARGET if target in master_aliases else target
    if name != _MAINTENANCE_MASTER_TARGET and (
        not name or name in (".", "..") or not _SAFE_MAINTENANCE_NAME_RE.match(name)
    ):
        return False
    path = base / f"{name}.json"
    if not path.is_file():
        return False
    try:
        with path.open("r", encoding="utf-8") as fp:
            payload = json.load(fp)
    except (OSError, json.JSONDecodeError):
        return True
    if not isinstance(payload, dict):
        return True
    return str(payload.get("vg")) == str(vg)


def _get_aia():
    mod = sys.modules.get("ai_advisor")
    if mod is not None:
        return mod
    import ai_advisor as aia_mod

    return aia_mod


def _is_ai_active_fast(base: Path | str | None = None) -> bool:
    """Avoid importing `ai_advisor` in the 24/7 watcher when AI mode is `off`."""
    mod = sys.modules.get("ai_advisor")
    if mod is not None:
        return bool(mod.is_ai_active(base))
    root = Path(base) if base is not None else mcc.state_dir()
    cfg_path = root / "ai_config.json"
    mode = ""
    if cfg_path.is_file():
        try:
            with cfg_path.open("r", encoding="utf-8") as fp:
                data = json.load(fp)
            if isinstance(data, dict):
                mode = str(data.get("mode") or "").strip().lower()
        except (OSError, json.JSONDecodeError):
            mode = ""
    if not mode:
        mode = nc.resolve_env_value("NAS_AI_MODE", "off").strip().lower()
    return mode in ("advisory", "on")


def _should_run_disconnect_triage_fast(base: Path | str | None = None) -> bool:
    mod = sys.modules.get("ai_advisor")
    if mod is not None:
        return bool(mod.should_run_disconnect_triage(base))
    if not _is_ai_active_fast(base):
        return False
    return bool(_get_aia().should_run_disconnect_triage(base))


def _check_vm_schedule_blocks_ai_fast(base: Path | str | None = None) -> str | None:
    return _get_aia().check_vm_schedule_blocks_ai(base=base)


def __getattr__(name: str) -> Any:
    if name == "mm":
        import maintenance_mount as mm_mod

        globals()["mm"] = mm_mod
        return mm_mod
    if name == "aia":
        import ai_advisor as aia_mod

        globals()["aia"] = aia_mod
        return aia_mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _run_watcher_child(
    cmd: list[str],
    *,
    timeout: int,
    tail_lines: int = 8,
) -> tuple[int, bool, str]:
    """
    Run a child maintenance/merge subprocess while streaming stdout+stderr in O(1)
    memory, retaining only the last `tail_lines` lines and detecting overlap skip.
    """
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        proc = subprocess.run(
            cmd,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part).strip()
        overlapping = "Skipping overlapping " in combined
        tail = "\n".join(combined.splitlines()[-tail_lines:]) if combined else ""
        return proc.returncode, overlapping, tail

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    timed_out = False

    def _kill_child() -> None:
        nonlocal timed_out
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass

    timer = threading.Timer(float(timeout), _kill_child)
    timer.daemon = True
    timer.start()
    ring: deque[str] = deque(maxlen=max(1, tail_lines))
    overlapping = False
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            line = raw_line.rstrip("\r\n")
            if not overlapping and "Skipping overlapping " in line:
                overlapping = True
            if line:
                ring.append(line[:2000])
    finally:
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass
        rc = proc.wait()
        timer.cancel()

    if timed_out:
        raise subprocess.TimeoutExpired(cmd, timeout)
    return rc, overlapping, "\n".join(ring)

REFRESHER_PATH = SCRIPT_DIR / "refresh_clones.py"
AUTO_MERGER_PATH = SCRIPT_DIR / "merge_clone_changes.py"

DEFAULT_POLL_INTERVAL = 2.0
DEFAULT_DEBOUNCE_SEC = nc.DEFAULT_DISCONNECT_DEBOUNCE_SEC
DEFAULT_LOCK_RETRY_SEC = 15.0
DEFAULT_REFRESH_TIMEOUT_SEC = 180
DEFAULT_AUTO_MERGE_TIMEOUT_SEC = 1800

# Re-export serving session query helpers for tests/diagnostics
query_clone_sessions_lio = cs.query_clone_sessions_lio
query_clone_sessions_tgt = cs.query_clone_sessions_tgt
is_updater_lock_busy = nc.is_lock_busy


@dataclass
class WatcherConfig:
    vg: str = field(default_factory=nc.resolve_default_vg)
    master_lv: str = nc.DEFAULT_MASTER_LV
    thinpool_lv: str = nc.DEFAULT_THINPOOL_LV
    clones: tuple[str, ...] = nc.DEFAULT_CLONES
    vm_name: str = nc.DEFAULT_VM_NAME
    run_as_user: str = field(default_factory=nc.resolve_default_run_as)
    lock_file: Path = Path(nc.DEFAULT_LOCK_FILE)
    log_dir: Path = SCRIPT_DIR / "logs"
    poll_interval: float = DEFAULT_POLL_INTERVAL
    debounce_sec: float = DEFAULT_DEBOUNCE_SEC
    lock_retry_sec: float = DEFAULT_LOCK_RETRY_SEC
    refresh_timeout_sec: int = DEFAULT_REFRESH_TIMEOUT_SEC
    auto_merge_timeout_sec: int = DEFAULT_AUTO_MERGE_TIMEOUT_SEC
    dry_run: bool = False
    refresher_path: Path = REFRESHER_PATH
    auto_merger_path: Path = AUTO_MERGER_PATH
    python_bin: str = sys.executable
    clone_state_dir: Path = field(default_factory=mcc.state_dir)
    maintenance_state_dir: Path = field(default_factory=_default_maintenance_state_dir)
    hold_seconds: float = mcc.DEFAULT_HOLD_SECONDS
    storage_backend: str = field(default_factory=nc.resolve_default_storage_backend)
    zfs_snap_keep: int = field(default_factory=nc.resolve_default_zfs_snap_keep)
    zfs_gc_interval_sec: float = 900.0


@dataclass
class CloneWatchState:
    """Per-clone connection & pending-refresh state."""

    state: str = cs.CLONE_STATE_IDLE  # "IDLE" | "ACTIVE" | "DISCONNECTING" | "RETRY_WAIT" | "HOLD_WAIT"
    disconnected_at: float | None = None
    next_retry_at: float | None = None
    hold_until: float | None = None
    pending_action: str = "refresh"  # "refresh" | "auto_merge"
    last_sessions: tuple[str, ...] = ()


def log_msg(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    for line in str(message).splitlines() or [""]:
        print(f"[{stamp}] {line}", flush=True)


def format_duration_sec(seconds: float) -> str:
    """Format seconds concisely, adding a minutes/hours breakdown for delays >= 60s."""
    base = f"{seconds:.1f}s"
    if seconds < 60:
        return base
    total_sec = int(round(seconds))
    hours, rem = divmod(total_sec, 3600)
    mins, secs = divmod(rem, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}h")
    if mins:
        parts.append(f"{mins}m")
    if secs or not parts:
        parts.append(f"{secs}s")
    return f"{base} ({' '.join(parts)})"


def query_all_clone_sessions(
    cfg: WatcherConfig,
    *,
    backend: str | None = None,
) -> dict[str, list[str]]:
    """Query active iSCSI sessions for all configured clones via `clone_serving`."""
    resolved_backend = (
        backend if backend is not None else getattr(cfg, "storage_backend", None)
    )
    try:
        return cs.query_all_clone_sessions(
            cfg.vg,
            cfg.clones,
            backend=resolved_backend,
        )
    except TypeError:
        return cs.query_all_clone_sessions(cfg.vg, cfg.clones)


def trigger_clone_refresh(cfg: WatcherConfig, clone_lv: str) -> str:
    """
    Invoke `refresh_clones.py --clones <clone_lv>`.

    Returns:
      - "OK"        : refresh succeeded (or dry-run succeeded)
      - "LOCK_BUSY" : lock is currently held by another run; caller should retry
      - "FAILED"    : refresh failed with an error
    """
    if nc.is_lock_busy(cfg.lock_file):
        log_msg(
            f"[WATCH] Lock {cfg.lock_file} is busy (another updater/refresh is running); "
            f"deferring refresh for {clone_lv}."
        )
        return "LOCK_BUSY"

    cmd = [
        cfg.python_bin,
        str(cfg.refresher_path),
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
        "--state-dir",
        str(cfg.clone_state_dir),
        "--maintenance-state-dir",
        str(cfg.maintenance_state_dir),
    ]
    storage_backend = getattr(cfg, "storage_backend", None)
    if storage_backend:
        cmd.extend(["--storage-backend", str(storage_backend)])
    if cfg.dry_run:
        cmd.append("--dry-run")

    log_msg(f"[WATCH] Refreshing disconnected clone {cfg.vg}/{clone_lv} ...")
    try:
        rc, overlapping, tail = _run_watcher_child(
            cmd,
            timeout=cfg.refresh_timeout_sec,
            tail_lines=8,
        )
    except subprocess.TimeoutExpired:
        log_msg(
            f"[ERROR] Refresh for {cfg.vg}/{clone_lv} timed out after {cfg.refresh_timeout_sec}s."
        )
        return "FAILED"
    except OSError as exc:
        log_msg(f"[ERROR] Failed to launch refresher for {clone_lv}: {exc}")
        return "FAILED"

    if overlapping:
        log_msg(
            f"[WATCH] Another run acquired {cfg.lock_file} concurrently; "
            f"will retry {clone_lv} shortly."
        )
        return "LOCK_BUSY"

    if rc == 0:
        log_msg(f"[WATCH] Clone {cfg.vg}/{clone_lv} refresh completed successfully.")
        return "OK"

    log_msg(
        f"[ERROR] Clone {cfg.vg}/{clone_lv} refresh exited with code {rc}:\n{tail or '(no output)'}"
    )
    return "FAILED"


def trigger_clone_auto_merge(cfg: WatcherConfig, clone_lv: str) -> str:
    """Scan the clone whitelist and merge eligible changes into the master.

    Returns ``"OK"``, ``"LOCK_BUSY"``, or ``"FAILED"`` (same contract as
    :func:`trigger_clone_refresh`).
    """
    if nc.is_lock_busy(cfg.lock_file):
        log_msg(
            f"[WATCH] Lock {cfg.lock_file} is busy (another updater/scan is running); "
            f"deferring auto-merge for {clone_lv}."
        )
        return "LOCK_BUSY"

    cmd = [
        cfg.python_bin,
        str(cfg.auto_merger_path),
        "--vg",
        cfg.vg,
        "--master-lv",
        cfg.master_lv,
        "--thinpool",
        cfg.thinpool_lv,
        "--vm-name",
        cfg.vm_name,
        "--run-as",
        cfg.run_as_user,
        "--lock-file",
        str(cfg.lock_file),
        "--log-dir",
        str(cfg.log_dir),
        "--state-dir",
        str(cfg.clone_state_dir),
        "--hold-minutes",
        f"{cfg.hold_seconds / 60.0:g}",
    ]
    if getattr(cfg, "maintenance_state_dir", None) is not None:
        cmd.extend(["--maintenance-state-dir", str(cfg.maintenance_state_dir)])
    storage_backend = getattr(cfg, "storage_backend", None)
    if storage_backend:
        cmd.extend(["--storage-backend", str(storage_backend)])
    if cfg.dry_run:
        cmd.append("--dry-run")
    cmd.extend(["auto-merge", "--clone", clone_lv])

    log_msg(f"[WATCH] Auto-merging whitelisted changes from {cfg.vg}/{clone_lv} ...")
    try:
        rc, overlapping, tail = _run_watcher_child(
            cmd,
            timeout=cfg.auto_merge_timeout_sec,
            tail_lines=8,
        )
    except subprocess.TimeoutExpired:
        log_msg(
            f"[ERROR] Auto-merge for {cfg.vg}/{clone_lv} timed out after "
            f"{cfg.auto_merge_timeout_sec}s."
        )
        return "FAILED"
    except OSError as exc:
        log_msg(f"[ERROR] Failed to launch auto-merge for {clone_lv}: {exc}")
        return "FAILED"

    if overlapping:
        log_msg(
            f"[WATCH] Another run acquired {cfg.lock_file} concurrently; "
            f"will retry auto-merge for {clone_lv} shortly."
        )
        return "LOCK_BUSY"

    if rc == 0:
        log_msg(f"[WATCH] Clone {cfg.vg}/{clone_lv} auto-merge completed successfully.")
        return "OK"

    log_msg(
        f"[ERROR] Clone {cfg.vg}/{clone_lv} auto-merge exited with code "
        f"{rc}:\n{tail or '(no output)'}"
    )
    return "FAILED"


def trigger_clone_ai_triage(cfg: WatcherConfig, clone_lv: str) -> str:
    """Invoke ``merge_clone_changes.py ai-triage --clone <clone_lv>``."""
    if nc.is_lock_busy(cfg.lock_file):
        log_msg(
            f"[WATCH] Lock {cfg.lock_file} is busy (another updater/scan is running); "
            f"deferring AI triage for {clone_lv}."
        )
        return "LOCK_BUSY"

    cmd = [
        cfg.python_bin,
        str(cfg.auto_merger_path),
        "--vg",
        cfg.vg,
        "--master-lv",
        cfg.master_lv,
        "--thinpool",
        cfg.thinpool_lv,
        "--vm-name",
        cfg.vm_name,
        "--run-as",
        cfg.run_as_user,
        "--lock-file",
        str(cfg.lock_file),
        "--log-dir",
        str(cfg.log_dir),
        "--state-dir",
        str(cfg.clone_state_dir),
    ]
    if getattr(cfg, "maintenance_state_dir", None) is not None:
        cmd.extend(["--maintenance-state-dir", str(cfg.maintenance_state_dir)])
    storage_backend = getattr(cfg, "storage_backend", None)
    if storage_backend:
        cmd.extend(["--storage-backend", str(storage_backend)])
    if cfg.dry_run:
        cmd.append("--dry-run")
    cmd.extend(["ai-triage", "--clone", clone_lv])

    log_msg(f"[WATCH] Running AI triage for disconnected clone {cfg.vg}/{clone_lv} ...")
    try:
        rc, overlapping, tail = _run_watcher_child(
            cmd,
            timeout=cfg.auto_merge_timeout_sec,
            tail_lines=6,
        )
    except subprocess.TimeoutExpired:
        log_msg(f"[ERROR] AI triage for {cfg.vg}/{clone_lv} timed out.")
        return "FAILED"
    except OSError as exc:
        log_msg(f"[ERROR] Failed to launch AI triage for {clone_lv}: {exc}")
        return "FAILED"

    if overlapping:
        return "LOCK_BUSY"
    if rc == 0:
        log_msg(f"[WATCH] AI triage for {cfg.vg}/{clone_lv} completed.")
        return "OK"
    log_msg(f"[WARN] AI triage for {cfg.vg}/{clone_lv} exited {rc}:\n{tail or '(no output)'}")
    return "FAILED"


class CloneDisconnectWatcher:
    """
    Stateful disconnect watcher for LVM/iSCSI thin clones.
    Designed with injectable clock/query/refresh callbacks for deterministic testing.
    """

    def __init__(
        self,
        cfg: WatcherConfig,
        query_fn: Callable[..., dict[str, list[str]]] = query_all_clone_sessions,
        refresh_fn: Callable[[WatcherConfig, str], str] = trigger_clone_refresh,
        auto_merge_fn: Callable[[WatcherConfig, str], str] = trigger_clone_auto_merge,
        clock_fn: Callable[[], float] = time.monotonic,
        logger_fn: Callable[[str], None] = log_msg,
        wall_clock_fn: Callable[[], float] | None = None,
        ai_triage_fn: Callable[[WatcherConfig, str], str] | None = None,
    ) -> None:
        self.cfg = cfg
        self.query_fn = query_fn
        self.refresh_fn = refresh_fn
        self.auto_merge_fn = auto_merge_fn
        self.ai_triage_fn = ai_triage_fn
        self.clock_fn = clock_fn
        self.wall_clock_fn = wall_clock_fn
        self.log = logger_fn
        self.states: dict[str, CloneWatchState] = {c: CloneWatchState() for c in cfg.clones}
        self._initialized = False
        self._last_zfs_gc_at: float | None = None
        self._query_accepts_backend = self.query_fn is query_all_clone_sessions
        if not self._query_accepts_backend:
            try:
                self._query_accepts_backend = (
                    "backend" in inspect.signature(self.query_fn).parameters
                )
            except (TypeError, ValueError):
                self._query_accepts_backend = False

    def _hold_now(self, monotonic_now: float) -> float:
        """
        Return the current timestamp in the same epoch domain as persisted holds.

        Persisted holds in `merge_clone_changes` use Unix wall-clock epoch
        (`mcc._now()` / `time.time()`), while `self.clock_fn` defaults to
        `time.monotonic` for NTP-immune debounce and retry intervals. When a
        custom test `clock_fn` is injected without `wall_clock_fn`, reuse that
        injected clock so deterministic unit tests share one timeline.
        """
        if self.wall_clock_fn is not None:
            return self.wall_clock_fn()
        if self.clock_fn is time.monotonic:
            return mcc._now()
        return monotonic_now

    def _maintenance_target(self, clone_lv: str) -> str | None:
        master_managed = _is_maintenance_managed(
            _MAINTENANCE_MASTER_TARGET,
            self.cfg.vg,
            self.cfg.maintenance_state_dir,
            master_lv=self.cfg.master_lv,
        )
        clone_managed = _is_maintenance_managed(
            clone_lv,
            self.cfg.vg,
            self.cfg.maintenance_state_dir,
            master_lv=self.cfg.master_lv,
        )
        if master_managed:
            return "master"
        if clone_managed:
            return clone_lv
        return None

    def _defer_for_maintenance(
        self,
        clone_lv: str,
        st: CloneWatchState,
        now: float,
        action: str,
    ) -> bool:
        target = self._maintenance_target(clone_lv)
        if target is None:
            return False
        st.state = "RETRY_WAIT"
        if action == "auto-merge":
            st.pending_action = "auto_merge"
        elif action == "ai-triage":
            st.pending_action = "ai_triage"
        else:
            st.pending_action = "refresh"
        st.next_retry_at = now + max(self.cfg.lock_retry_sec, 30.0)
        self.log(
            f"[WATCH] {target} is maintenance-mounted on the host; "
            f"deferring {action} for {clone_lv} until it is unmounted."
        )
        return True

    def _enter_protection_hold_or_refresh(
        self,
        clone_lv: str,
        st: CloneWatchState,
        now: float,
        outcomes: list[tuple[str, str]],
        *,
        reason: str = "AI triage completed; review remaining changes",
    ) -> None:
        if mcc.protection_enabled(clone_lv, self.cfg.clone_state_dir):
            hold = mcc.ensure_hold(
                clone_lv,
                self.cfg.hold_seconds,
                base=self.cfg.clone_state_dir,
                reason=reason,
            )
            st.state = "HOLD_WAIT"
            st.hold_until = hold.get("hold_until")
            st.next_retry_at = None
            st.pending_action = "refresh"
            until = hold.get("hold_until_iso") or "unknown"
            self.log(
                f"[WATCH] {clone_lv} holding until {until} for review before refresh."
            )
            return
        self._attempt_refresh(clone_lv, st, now, outcomes)

    def _attempt_ai_triage_then_refresh(
        self,
        clone_lv: str,
        st: CloneWatchState,
        now: float,
        outcomes: list[tuple[str, str]],
    ) -> None:
        """Run disconnect AI triage (respecting maintenance mounts/locks/VM schedule), then hold or refresh."""
        if self._defer_for_maintenance(clone_lv, st, now, "ai-triage"):
            return
        vm_sched_block = _check_vm_schedule_blocks_ai_fast(base=self.cfg.clone_state_dir)
        if vm_sched_block:
            self.log(f"[WATCH] {clone_lv}: {vm_sched_block}")
            self._enter_protection_hold_or_refresh(
                clone_lv,
                st,
                now,
                outcomes,
                reason="client disconnected; AI triage skipped near VM update window",
            )
            return
        triage_runner = self.ai_triage_fn or trigger_clone_ai_triage
        ai_outcome = triage_runner(self.cfg, clone_lv)
        if ai_outcome == "LOCK_BUSY":
            st.state = "RETRY_WAIT"
            st.pending_action = "ai_triage"
            st.next_retry_at = now + self.cfg.lock_retry_sec
            return
        if ai_outcome == "FAILED":
            # Never discard client data after a failed AI triage. With review
            # protection ON, expose a normal review countdown; otherwise keep
            # retrying while the clone stays disconnected.
            if mcc.protection_enabled(clone_lv, self.cfg.clone_state_dir):
                hold = mcc.ensure_hold(
                    clone_lv,
                    self.cfg.hold_seconds,
                    base=self.cfg.clone_state_dir,
                    reason="AI triage failed; review remaining changes",
                )
                st.state = "HOLD_WAIT"
                st.hold_until = hold.get("hold_until")
                st.next_retry_at = None
                st.pending_action = "refresh"
                until = hold.get("hold_until_iso") or "unknown"
                self.log(
                    f"[WATCH] {clone_lv} AI triage failed; holding until {until} "
                    "for review instead of refreshing."
                )
                return
            st.state = "RETRY_WAIT"
            st.pending_action = "ai_triage"
            st.next_retry_at = now + max(self.cfg.lock_retry_sec, 30.0)
            self.log(
                f"[WATCH] {clone_lv} AI triage failed; retrying before any refresh "
                "so client changes are not discarded."
            )
            return
        self._enter_protection_hold_or_refresh(clone_lv, st, now, outcomes)

    def _attempt_refresh(
        self,
        clone_lv: str,
        st: CloneWatchState,
        now: float,
        outcomes: list[tuple[str, str]],
    ) -> None:
        """Clear any hold and invoke the refresher once, updating state/retry metadata."""
        if self._defer_for_maintenance(clone_lv, st, now, "refresh"):
            return
        mcc.clear_hold(clone_lv, self.cfg.clone_state_dir)
        st.hold_until = None
        outcome = self.refresh_fn(self.cfg, clone_lv)
        outcomes.append((clone_lv, outcome))
        if outcome == "LOCK_BUSY":
            st.state = "RETRY_WAIT"
            st.pending_action = "refresh"
            st.next_retry_at = now + self.cfg.lock_retry_sec
            return
        if outcome == "FAILED":
            retry_delay = max(self.cfg.lock_retry_sec, 30.0)
            st.state = "RETRY_WAIT"
            st.pending_action = "refresh"
            st.next_retry_at = now + retry_delay
            self.log(
                f"[WATCH] {clone_lv} refresh failed; scheduling retry in {retry_delay:.0f}s."
            )
            return
        st.state = cs.CLONE_STATE_IDLE
        st.disconnected_at = None
        st.next_retry_at = None
        st.pending_action = "refresh"
        st.last_sessions = ()

    def _refresh_clean_idle_siblings(
        self,
        source_clone: str,
        new_master_gen: int,
        now: float,
        outcomes: list[tuple[str, str]],
    ) -> None:
        """
        After `source_clone` merges updates into master, refresh any sibling clone
        that is currently IDLE, unheld, not maintenance-mounted, and provably has
        no local changes so it inherits the latest master before its next boot.
        """
        hold_now = self._hold_now(now)
        for other_lv in self.cfg.clones:
            if other_lv == source_clone:
                continue
            other_st = self.states.get(other_lv)
            if other_st is None or other_st.state != cs.CLONE_STATE_IDLE:
                continue
            if self._maintenance_target(other_lv) is not None:
                continue
            hold = mcc.get_hold(other_lv, self.cfg.clone_state_dir, now=hold_now)
            if hold.get("active"):
                continue
            lineage = mcc.get_clone_lineage(other_lv, self.cfg.clone_state_dir)
            if lineage is not None and int(lineage.get("base_gen", 0)) >= new_master_gen:
                continue
            if not mcc.is_clone_clean_since_refresh(
                other_lv,
                vg=self.cfg.vg,
                master_lv=self.cfg.master_lv,
                thinpool_lv=self.cfg.thinpool_lv,
                base=self.cfg.clone_state_dir,
                storage_backend=getattr(self.cfg, "storage_backend", None),
            ):
                self.log(
                    f"[WATCH] Keeping idle clone {other_lv} untouched after {source_clone} merge "
                    "(clone is not verified clean since last refresh)."
                )
                continue
            self.log(
                f"[WATCH] Master updated to gen {new_master_gen} by {source_clone}; "
                f"refreshing clean idle clone {other_lv}."
            )
            self._attempt_refresh(other_lv, other_st, now, outcomes)

    def _attempt_auto_merge(
        self,
        clone_lv: str,
        st: CloneWatchState,
        now: float,
        outcomes: list[tuple[str, str]],
    ) -> None:
        """Merge whitelisted clone changes, then hold or refresh per the switch."""
        if self._defer_for_maintenance(clone_lv, st, now, "auto-merge"):
            return
        prev_master_gen = int(mcc.get_master_state(self.cfg.clone_state_dir)["master_gen"])
        prev_last = mcc.get_last_auto_merge(clone_lv, self.cfg.clone_state_dir)
        prev_last_time = prev_last.get("time") if prev_last else None

        outcome = self.auto_merge_fn(self.cfg, clone_lv)
        outcomes.append((clone_lv, f"AUTO_MERGE_{outcome}"))
        if outcome == "LOCK_BUSY":
            st.state = "RETRY_WAIT"
            st.pending_action = "auto_merge"
            st.next_retry_at = now + self.cfg.lock_retry_sec
            return
        if outcome == "FAILED":
            # Never discard client data after a failed merge. With review
            # protection ON, expose a normal review countdown; otherwise keep
            # retrying while the clone stays disconnected.
            if mcc.protection_enabled(clone_lv, self.cfg.clone_state_dir):
                hold = mcc.ensure_hold(
                    clone_lv,
                    self.cfg.hold_seconds,
                    base=self.cfg.clone_state_dir,
                    reason="auto-merge failed; review remaining changes",
                )
                st.state = "HOLD_WAIT"
                st.hold_until = hold.get("hold_until")
                st.next_retry_at = None
                until = hold.get("hold_until_iso") or "unknown"
                self.log(
                    f"[WATCH] {clone_lv} auto-merge failed; holding until {until} "
                    "for review instead of refreshing."
                )
                return
            st.state = "RETRY_WAIT"
            st.pending_action = "auto_merge"
            st.next_retry_at = now + max(self.cfg.lock_retry_sec, 30.0)
            self.log(
                f"[WATCH] {clone_lv} auto-merge failed; retrying before any refresh "
                "so client changes are not discarded."
            )
            return

        new_master_gen = int(mcc.get_master_state(self.cfg.clone_state_dir)["master_gen"])
        new_last = mcc.get_last_auto_merge(clone_lv, self.cfg.clone_state_dir)
        master_updated = new_master_gen > prev_master_gen or (
            new_last is not None
            and new_last.get("time") != prev_last_time
            and int(new_last.get("merged_count") or 0) > 0
        )

        if mcc.protection_enabled(clone_lv, self.cfg.clone_state_dir):
            hold = mcc.ensure_hold(
                clone_lv,
                self.cfg.hold_seconds,
                base=self.cfg.clone_state_dir,
                reason="auto-merge completed; review remaining changes",
            )
            st.state = "HOLD_WAIT"
            st.hold_until = hold.get("hold_until")
            st.next_retry_at = None
            until = hold.get("hold_until_iso") or "unknown"
            self.log(
                f"[WATCH] {clone_lv} auto-merge complete; holding until {until} "
                "for review before refresh."
            )
            if master_updated:
                self._refresh_clean_idle_siblings(clone_lv, new_master_gen, now, outcomes)
            return

        self._attempt_refresh(clone_lv, st, now, outcomes)
        if master_updated:
            self._refresh_clean_idle_siblings(clone_lv, new_master_gen, now, outcomes)

    def step(self) -> list[tuple[str, str]]:
        """
        Execute one poll & transition cycle.
        Returns a list of `(clone_lv, outcome)` for any refreshes attempted in this step.
        """
        now = self.clock_fn()
        hold_now = self._hold_now(now)
        sessions_by_clone = (
            self.query_fn(self.cfg, backend=getattr(self.cfg, "storage_backend", None))
            if self._query_accepts_backend
            else self.query_fn(self.cfg)
        )
        outcomes: list[tuple[str, str]] = []

        for clone_lv in self.cfg.clones:
            st = self.states[clone_lv]
            active = tuple(sessions_by_clone.get(clone_lv, ()))
            is_connected = bool(active)

            if not self._initialized:
                if is_connected:
                    st.state = cs.CLONE_STATE_ACTIVE
                    st.last_sessions = active
                    mcc.clear_hold(clone_lv, self.cfg.clone_state_dir)
                    mcc.mark_clone_dirty(clone_lv, self.cfg.clone_state_dir)
                    self.log(f"[WATCH] Initial state: {clone_lv} is ACTIVE ({'; '.join(active)})")
                else:
                    hold = mcc.get_hold(clone_lv, self.cfg.clone_state_dir, now=hold_now)
                    if hold.get("exists") and (hold.get("active") or hold.get("expired")):
                        st.state = "HOLD_WAIT"
                        st.disconnected_at = now
                        st.hold_until = hold.get("hold_until")
                        until = hold.get("hold_until_iso") or "unknown"
                        self.log(
                            f"[WATCH] Initial state: {clone_lv} is IDLE with a change-review "
                            f"hold until {until}; preserving client changes."
                        )
                    else:
                        st.state = cs.CLONE_STATE_IDLE
                        self.log(f"[WATCH] Initial state: {clone_lv} is IDLE")
                continue

            if is_connected:
                if st.state == "DISCONNECTING":
                    self.log(
                        f"[WATCH] {clone_lv} reconnected within disconnect delay "
                        f"({'; '.join(active)}); cancelling pending refresh."
                    )
                elif st.state == "RETRY_WAIT":
                    self.log(
                        f"[WATCH] {clone_lv} reconnected before deferred refresh ran "
                        f"({'; '.join(active)}); cancelling retry."
                    )
                elif st.state == "HOLD_WAIT":
                    self.log(
                        f"[WATCH] {clone_lv} reconnected while a change-review hold was active "
                        f"({'; '.join(active)}); cancelling hold."
                    )
                    mcc.clear_hold(clone_lv, self.cfg.clone_state_dir)
                elif st.state == cs.CLONE_STATE_IDLE:
                    self.log(f"[WATCH] {clone_lv} connected ({'; '.join(active)}).")

                if st.state != cs.CLONE_STATE_ACTIVE:
                    mcc.mark_clone_dirty(clone_lv, self.cfg.clone_state_dir)
                st.state = cs.CLONE_STATE_ACTIVE
                st.disconnected_at = None
                st.next_retry_at = None
                st.hold_until = None
                st.pending_action = "refresh"
                st.last_sessions = active
                continue

            # Not connected:
            if st.state == cs.CLONE_STATE_ACTIVE:
                if mcc.auto_merge_enabled(clone_lv, self.cfg.clone_state_dir):
                    st.state = "DISCONNECTING"
                    st.disconnected_at = now
                    st.next_retry_at = None
                    st.hold_until = None
                    self.log(
                        f"[WATCH] {clone_lv} disconnected; auto-merge is ON. Waiting "
                        f"{format_duration_sec(self.cfg.debounce_sec)} to confirm the "
                        "client is gone before scanning the whitelist."
                    )
                elif _should_run_disconnect_triage_fast(self.cfg.clone_state_dir):
                    st.state = "DISCONNECTING"
                    st.disconnected_at = now
                    st.next_retry_at = None
                    st.hold_until = None
                    self.log(
                        f"[WATCH] {clone_lv} disconnected; AI triage is active. Waiting "
                        f"{format_duration_sec(self.cfg.debounce_sec)} to confirm the "
                        "client is gone before running AI triage."
                    )
                elif mcc.protection_enabled(clone_lv, self.cfg.clone_state_dir):
                    if _is_ai_active_fast(self.cfg.clone_state_dir):
                        vm_sched_block = _check_vm_schedule_blocks_ai_fast(
                            base=self.cfg.clone_state_dir
                        )
                        if vm_sched_block:
                            self.log(f"[WATCH] {clone_lv}: {vm_sched_block}")
                    hold = mcc.ensure_hold(
                        clone_lv,
                        self.cfg.hold_seconds,
                        base=self.cfg.clone_state_dir,
                    )
                    st.state = "HOLD_WAIT"
                    st.disconnected_at = now
                    st.hold_until = hold.get("hold_until")
                    until = hold.get("hold_until_iso") or "unknown"
                    self.log(
                        f"[WATCH] {clone_lv} disconnected; change-review protection is ON. "
                        f"Deferring refresh until {until} "
                        f"({format_duration_sec(self.cfg.hold_seconds)}), a scan, or Discard."
                    )
                else:
                    if _is_ai_active_fast(self.cfg.clone_state_dir):
                        vm_sched_block = _check_vm_schedule_blocks_ai_fast(
                            base=self.cfg.clone_state_dir
                        )
                        if vm_sched_block:
                            self.log(f"[WATCH] {clone_lv}: {vm_sched_block}")
                    st.state = "DISCONNECTING"
                    st.disconnected_at = now
                    st.next_retry_at = None
                    st.hold_until = None
                    self.log(
                        f"[WATCH] {clone_lv} disconnected; waiting "
                        f"{format_duration_sec(self.cfg.debounce_sec)} before refreshing."
                    )
            elif st.state == "DISCONNECTING":
                assert st.disconnected_at is not None
                if (now - st.disconnected_at) >= self.cfg.debounce_sec:
                    if mcc.auto_merge_enabled(clone_lv, self.cfg.clone_state_dir):
                        self._attempt_auto_merge(clone_lv, st, now, outcomes)
                    elif _should_run_disconnect_triage_fast(self.cfg.clone_state_dir):
                        self._attempt_ai_triage_then_refresh(clone_lv, st, now, outcomes)
                    else:
                        if _is_ai_active_fast(self.cfg.clone_state_dir):
                            vm_sched_block = _check_vm_schedule_blocks_ai_fast(
                                base=self.cfg.clone_state_dir
                            )
                            if vm_sched_block:
                                self.log(f"[WATCH] {clone_lv}: {vm_sched_block}")
                        self._enter_protection_hold_or_refresh(
                            clone_lv,
                            st,
                            now,
                            outcomes,
                            reason="client disconnected; review changes before refresh",
                        )
            elif st.state == "HOLD_WAIT":
                hold = mcc.get_hold(clone_lv, self.cfg.clone_state_dir, now=hold_now)
                if not mcc.protection_enabled(clone_lv, self.cfg.clone_state_dir):
                    self.log(
                        f"[WATCH] {clone_lv} change-review protection was turned OFF; "
                        "refreshing now."
                    )
                    self._attempt_refresh(clone_lv, st, now, outcomes)
                elif hold.get("active"):
                    st.hold_until = hold.get("hold_until")
                else:
                    if hold.get("exists"):
                        self.log(
                            f"[WATCH] {clone_lv} review hold ended; refreshing clone from master."
                        )
                    else:
                        self.log(
                            f"[WATCH] {clone_lv} review hold was cleared (Discard); "
                            "refreshing clone from master."
                        )
                    self._attempt_refresh(clone_lv, st, now, outcomes)
            elif st.state == "RETRY_WAIT":
                assert st.next_retry_at is not None
                if now >= st.next_retry_at:
                    # A scan may have completed while the retry was waiting (for
                    # example, because the first refresh attempt hit the shared
                    # lock). Respect the fresh hold instead of discarding it.
                    hold = mcc.get_hold(clone_lv, self.cfg.clone_state_dir, now=hold_now)
                    if (
                        mcc.protection_enabled(clone_lv, self.cfg.clone_state_dir)
                        and hold.get("active")
                    ):
                        st.state = "HOLD_WAIT"
                        st.hold_until = hold.get("hold_until")
                        st.next_retry_at = None
                        until = hold.get("hold_until_iso") or "unknown"
                        self.log(
                            f"[WATCH] {clone_lv} has a renewed change-review hold until "
                            f"{until}; deferring the pending refresh."
                        )
                    elif st.pending_action == "auto_merge" and mcc.auto_merge_enabled(clone_lv, self.cfg.clone_state_dir):
                        self._attempt_auto_merge(clone_lv, st, now, outcomes)
                    elif st.pending_action == "ai_triage" and _should_run_disconnect_triage_fast(self.cfg.clone_state_dir):
                        self._attempt_ai_triage_then_refresh(clone_lv, st, now, outcomes)
                    elif st.pending_action == "ai_triage":
                        if _is_ai_active_fast(self.cfg.clone_state_dir):
                            vm_sched_block = _check_vm_schedule_blocks_ai_fast(
                                base=self.cfg.clone_state_dir
                            )
                            if vm_sched_block:
                                self.log(f"[WATCH] {clone_lv}: {vm_sched_block}")
                        self._enter_protection_hold_or_refresh(
                            clone_lv,
                            st,
                            now,
                            outcomes,
                            reason="client disconnected; review changes before refresh",
                        )
                    else:
                        self._attempt_refresh(clone_lv, st, now, outcomes)

        if not self._initialized:
            self._initialized = True
            self._last_zfs_gc_at = now
        elif (
            nc.is_zfs_backend(getattr(self.cfg, "storage_backend", None))
            and not self.cfg.dry_run
            and self._last_zfs_gc_at is not None
            and (now - self._last_zfs_gc_at) >= float(getattr(self.cfg, "zfs_gc_interval_sec", 900.0))
        ):
            self._last_zfs_gc_at = now
            if not is_updater_lock_busy(self.cfg.lock_file) and not _is_maintenance_managed(
                _MAINTENANCE_MASTER_TARGET,
                self.cfg.vg,
                self.cfg.maintenance_state_dir,
                master_lv=self.cfg.master_lv,
            ):
                try:
                    import zfs_backend as zb

                    res = zb.gc_master_snapshots(
                        zb.zvol_dataset_name(self.cfg.vg, self.cfg.master_lv),
                        keep_recent=int(getattr(self.cfg, "zfs_snap_keep", nc.resolve_default_zfs_snap_keep())),
                        dry_run=False,
                    )
                    if res.get("destroyed"):
                        self.log(
                            f"[WATCH][ZFS-GC] Destroyed {len(res['destroyed'])} unreferenced snapshot(s): "
                            f"{', '.join(res['destroyed'])}"
                        )
                except Exception as exc:
                    self.log(f"[WATCH][ZFS-GC] Snapshot GC failed: {exc}")

        return outcomes


def build_arg_parser():
    import argparse

    parser = argparse.ArgumentParser(
        description=(
            "Watch LIO/tgt iSCSI sessions for LVM game clones (default IDLE) and "
            "automatically trigger refresh_clones.py after a client disconnects."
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
    parser.add_argument(
        "--vg",
        default=nc.resolve_default_vg(),
        help=f"LVM VG (default: NAS_VG or {nc.DEFAULT_VG})",
    )
    parser.add_argument(
        "--master-lv",
        default=nc.resolve_default_master_lv(),
        help=f"Master thin LV name (default: NAS_MASTER_LV or {nc.DEFAULT_MASTER_LV})",
    )
    parser.add_argument(
        "--thinpool",
        default=nc.resolve_default_thinpool_lv(),
        help=f"Thin pool LV name (default: NAS_THINPOOL_LV or {nc.DEFAULT_THINPOOL_LV})",
    )
    parser.add_argument(
        "--clones",
        default=None,
        help=(
            "Comma-separated thin clone LV names to watch "
            f"(default: WATCH_CLONES / NAS_CLONES env or {','.join(nc.DEFAULT_CLONES)})"
        ),
    )
    parser.add_argument(
        "--vm-name",
        default=nc.resolve_default_vm_name(),
        help=f"Incus Windows updater VM name (default: NAS_VM_NAME or {nc.DEFAULT_VM_NAME})",
    )
    parser.add_argument(
        "--run-as",
        default=nc.resolve_default_run_as(),
        help="Non-root Linux user passed to refresh_clones.py (default: from .env NAS_RUN_AS_USER / auto-detected)",
    )
    parser.add_argument(
        "--lock-file",
        default=nc.DEFAULT_LOCK_FILE,
        help=f"Shared lock file path (default: {nc.DEFAULT_LOCK_FILE})",
    )
    parser.add_argument(
        "--log-dir",
        default=str(SCRIPT_DIR / "logs"),
        help=f"Log directory passed to refresh_clones.py (default: {SCRIPT_DIR / 'logs'})",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=None,
        help=f"Seconds between iSCSI session polls (default: POLL_INTERVAL_SEC env or {DEFAULT_POLL_INTERVAL})",
    )
    parser.add_argument(
        "--disconnect-delay",
        "--debounce",
        dest="debounce",
        type=float,
        default=None,
        help=(
            "Seconds a clone must stay disconnected before refreshing "
            f"(default: DISCONNECT_DELAY_SEC env or {DEFAULT_DEBOUNCE_SEC})"
        ),
    )
    parser.add_argument(
        "--lock-retry-interval",
        type=float,
        default=None,
        help=(
            "Seconds between retries if shared lock is busy "
            f"(default: LOCK_RETRY_SEC env or {DEFAULT_LOCK_RETRY_SEC})"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Pass --dry-run to refresh_clones.py when a disconnect triggers a refresh",
    )
    parser.add_argument(
        "--state-dir",
        default=str(mcc.state_dir()),
        help=f"Clone change/hold state directory (default: {mcc.state_dir()})",
    )
    parser.add_argument(
        "--maintenance-state-dir",
        default=str(_default_maintenance_state_dir()),
        help=(
            "Maintenance mount state directory; mounted clones are deferred "
            f"(default: {_default_maintenance_state_dir()})"
        ),
    )
    parser.add_argument(
        "--hold-minutes",
        type=float,
        default=float(nc.parse_env_float(("CLONE_CHANGE_HOLD_MIN",), mcc.DEFAULT_HOLD_MINUTES)),
        help="Review hold duration in minutes (default: CLONE_CHANGE_HOLD_MIN or 30)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single status poll and exit (useful for diagnostics)",
    )
    return parser


def resolve_watcher_config(
    args: argparse.Namespace,
    env: Mapping[str, str] | None = None,
) -> WatcherConfig:
    """Resolve `WatcherConfig` with precedence: CLI flags > environment variables > defaults."""
    source_env = os.environ if env is None else env

    if args.clones is not None:
        raw_clones = args.clones
    elif env is not None:
        raw_clones = (
            source_env.get("WATCH_CLONES", "").strip()
            or source_env.get("NAS_CLONES", "").strip()
            or source_env.get("CLONES", "").strip()
            or ",".join(nc.DEFAULT_CLONES)
        )
    else:
        raw_clones = (
            nc.resolve_env_value("WATCH_CLONES", "", aliases=("NAS_CLONES", "CLONES"))
            or ",".join(nc.DEFAULT_CLONES)
        )
    if raw_clones.strip().lower() == nc.EMPTY_CLONES_SENTINEL:
        clones: tuple[str, ...] = ()
    else:
        clones = tuple(c.strip() for c in raw_clones.split(",") if c.strip())
        if not clones:
            raise ValueError("--clones must specify at least one LV name.")
        invalid = [c for c in clones if not mcc.valid_clone_name(c)]
        if invalid:
            raise ValueError(f"Invalid clone LV name(s): {', '.join(invalid)}")

    raw_backend = getattr(args, "storage_backend", None)
    if raw_backend:
        storage_backend = nc.normalize_storage_backend(raw_backend)
    elif env is not None:
        env_backend = source_env.get("NAS_STORAGE_BACKEND", "").strip()
        storage_backend = (
            nc.normalize_storage_backend(env_backend)
            if env_backend
            else nc.DEFAULT_STORAGE_BACKEND
        )
    else:
        storage_backend = nc.resolve_default_storage_backend()

    poll_interval = (
        args.poll_interval
        if args.poll_interval is not None
        else nc.parse_env_float(("POLL_INTERVAL_SEC", "POLL_INTERVAL"), DEFAULT_POLL_INTERVAL, env=source_env)
    )
    if poll_interval <= 0:
        raise ValueError("--poll-interval must be > 0.")

    debounce_sec = (
        args.debounce
        if args.debounce is not None
        else nc.parse_env_float(
            ("DISCONNECT_DELAY_SEC", "DEBOUNCE_SEC"), DEFAULT_DEBOUNCE_SEC, env=source_env
        )
    )
    if debounce_sec < 0:
        raise ValueError("--disconnect-delay / --debounce must be >= 0.")

    lock_retry_sec = (
        args.lock_retry_interval
        if args.lock_retry_interval is not None
        else nc.parse_env_float(("LOCK_RETRY_SEC",), DEFAULT_LOCK_RETRY_SEC, env=source_env)
    )
    if lock_retry_sec <= 0:
        raise ValueError("--lock-retry-interval must be > 0.")

    return WatcherConfig(
        vg=args.vg,
        master_lv=args.master_lv,
        thinpool_lv=args.thinpool,
        clones=clones,
        vm_name=args.vm_name,
        run_as_user=args.run_as,
        lock_file=Path(args.lock_file),
        log_dir=Path(args.log_dir),
        poll_interval=poll_interval,
        debounce_sec=debounce_sec,
        lock_retry_sec=lock_retry_sec,
        dry_run=args.dry_run,
        clone_state_dir=Path(args.state_dir),
        maintenance_state_dir=Path(args.maintenance_state_dir),
        hold_seconds=max(0.0, float(args.hold_minutes) * 60.0),
        storage_backend=storage_backend,
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        cfg = resolve_watcher_config(args)
    except ValueError as exc:
        log_msg(f"[ERROR] {exc}")
        return 2

    if not cfg.dry_run and not args.once and os.geteuid() != 0:
        log_msg("[ERROR] watch_clones.py must run as root (via sudo or systemd service).")
        return 1

    log_msg(
        f"[WATCH] Starting NAS clone disconnect watcher "
        f"(vg={cfg.vg}, backend={cfg.storage_backend}, clones={','.join(cfg.clones) or 'none'}, "
        f"poll={cfg.poll_interval}s, disconnect_delay={format_duration_sec(cfg.debounce_sec)}, "
        f"dry_run={cfg.dry_run})"
    )

    watcher = CloneDisconnectWatcher(cfg)

    if args.once:
        watcher.step()
        return 0

    stop_event = threading.Event()

    def _handle_stop(signum: int, _frame: Any) -> None:
        stop_event.set()
        log_msg(f"[WATCH] Received signal {signum}; shutting down cleanly...")

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    while not stop_event.is_set():
        try:
            watcher.step()
        except Exception as exc:
            log_msg(f"[ERROR] Unexpected watcher poll error: {exc}")

        stop_event.wait(cfg.poll_interval)

    log_msg("[WATCH] Stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
