#!/usr/bin/env python3
"""
Shared NAS Infrastructure Primitives (`nas_common.py`)
=====================================================
Low-level helpers shared across the separated NAS game automation modules:
  - `clone_serving.py`: LIO / tgt / standalone serving state and quiescence
  - `refresh_clones.py` & `watch_clones.py`: LVM thin-clone snapshot refreshing
  - `update_all_games.py` & `manage_games.py`: Game library updating & management

Also exposes a small CLI used by `install_schedule.sh` to validate and render
update schedules (systemd `OnCalendar=` and cron lines) consistently.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import fcntl
import io
import json
import math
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
import threading
import time
from typing import Any

# Avoid writing root-owned __pycache__/*.pyc inside the user's repo when invoked via sudo/systemd
if os.geteuid() == 0:
    sys.dont_write_bytecode = True

# Default PATH including /usr/games (Ubuntu apt steamcmd) and /snap/bin (snap incus)
ENRICHED_PATH = (
    "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/games:/snap/bin"
)


class LazyModuleProxy:
    """
    Lightweight lazy module proxy that defers `importlib.import_module()` until
    first attribute access while transparently forwarding `setattr`/`delattr`
    (so `unittest.mock.patch.object(mod_proxy, ...)` works identically to a real module).
    """

    __slots__ = ("_name",)

    def __init__(self, name: str) -> None:
        object.__setattr__(self, "_name", name)

    def _load(self) -> Any:
        name = object.__getattribute__(self, "_name")
        mod = sys.modules.get(name)
        if mod is None:
            import importlib

            mod = importlib.import_module(name)
        return mod

    def __getattr__(self, attr: str) -> Any:
        return getattr(self._load(), attr)

    def __setattr__(self, attr: str, value: Any) -> None:
        setattr(self._load(), attr, value)

    def __delattr__(self, attr: str) -> None:
        delattr(self._load(), attr)

    def __dir__(self) -> list[str]:
        return dir(self._load())

DEFAULT_STORAGE_BACKEND = "lvm"
SUPPORTED_STORAGE_BACKENDS = ("lvm", "zfs")
DEFAULT_VG = "vg_raid0"
DEFAULT_ZFS_POOL = ""
DEFAULT_ZFS_PARENT_DATASET = ""
DEFAULT_MASTER_LV = "lv_game_master"
DEFAULT_THINPOOL_LV = "thinpool_game"
DEFAULT_CLONES = ("lv_game_pc1", "lv_game_pc2", "lv_game_pc3")
EMPTY_CLONES_SENTINEL = "none"
DEFAULT_MOUNT_DIR = "/mnt/game_master"
DEFAULT_HOYO_SUBDIR = "hoyo"
DEFAULT_AGL_SUBDIR = "AnimeGames"
DEFAULT_STEAM_SUBDIR = "SteamLibrary"
DEFAULT_GARENA_SUBDIR = "32837"
DEFAULT_VM_NAME = "tiny10"
DEFAULT_FCO_BACKEND = "vm"
SUPPORTED_FCO_BACKENDS = ("vm", "wine")
DEFAULT_RUN_AS = ""
DEFAULT_LOCK_FILE = "/run/lock/nas-game-updater.lock"
DEFAULT_STORAGE_LOCK_FILE = "/run/lock/nas-game-updater.storage.lock"
DEFAULT_PROGRESS_FILE = "/run/lock/nas-game-updater.progress.json"
DEFAULT_INSTALL_QUEUE_FILE = "/run/lock/nas-game-updater.queue.json"
MAX_QUEUE_HISTORY_ITEMS = 20
_QUEUE_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
DEFAULT_MAX_POOL_DATA_PCT = 95.0
DEFAULT_MAX_POOL_META_PCT = 95.0
DEFAULT_MAX_ZFS_POOL_PCT = 85.0
DEFAULT_ZFS_SNAP_KEEP = 3
DEFAULT_ZFS_ARC_DAYTIME_MB = 0
DEFAULT_ZFS_ARC_VM_MB = 0
DEFAULT_LOG_RETENTION = 30
DEFAULT_UPDATE_TIMES = ("04:00", "06:00", "08:00")
ALLOWED_UPDATE_INTERVALS_MIN = (5, 10, 15, 20, 30, 60, 120, 180, 240, 360, 480, 720, 1440)
DEFAULT_UPDATE_INTERVAL_MIN = 10
DEFAULT_GARENA_SCHEDULE_MODE = "interval"
DEFAULT_GARENA_UPDATE_TIMES = ("04:00",)
DEFAULT_GARENA_INTERVAL_MIN = 30
MIN_CUSTOM_INTERVAL_MIN = 1
MAX_CUSTOM_INTERVAL_MIN = 10080
SUPPORTED_GARENA_SCHEDULE_MODES = ("interval", "daily")
DEFAULT_DISCONNECT_DEBOUNCE_SEC = 5.0
DEFAULT_PROGRESS_MONITOR_INTERVAL_SEC = 1.0
PROGRESS_MONITOR_ENV = "NAS_PROGRESS_MONITOR"
PROGRESS_MONITOR_INTERVAL_ENV = "NAS_PROGRESS_MONITOR_INTERVAL_SEC"
ENV_FILE_VAR = "NAS_ENV_FILE"

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_FILE = SCRIPT_DIR / ".env"
_ENV_LINE_RE = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


class SafetyAbortError(RuntimeError):
    """Raised when a safety precondition fails (e.g. VM running, volume already open)."""


@dataclass
class LvInfo:
    vg: str
    lv: str
    attr: str
    origin: str = ""
    pool_lv: str = ""
    data_percent: float | None = None
    metadata_percent: float | None = None
    lv_uuid: str = ""
    thin_id: int | None = None
    backend: str = "lvm"
    written_bytes: int | None = None
    volsize_bytes: int | None = None
    used_bytes: int | None = None
    compression: str = ""
    compressratio: str = ""
    volblocksize: int | None = None
    volmode: str = ""
    sync: str = ""
    createtxg: int | None = None
    primarycache: str = ""
    secondarycache: str = ""

    @property
    def is_active(self) -> bool:
        return len(self.attr) >= 5 and self.attr[4] == "a"

    @property
    def is_open(self) -> bool:
        return len(self.attr) >= 6 and self.attr[5] == "o"

    @property
    def dev_path(self) -> str:
        if self.backend == "zfs":
            return f"/dev/zvol/{self.vg}/{self.lv}"
        return f"/dev/{self.vg}/{self.lv}"


@dataclass
class OpenLvHolders:
    mounts: list[tuple[str, str]] = field(default_factory=list)
    dm_holders: list[tuple[str, str]] = field(default_factory=list)
    loop_devs: list[tuple[str, str]] = field(default_factory=list)
    lio_backstores: list[tuple[str, str]] = field(default_factory=list)
    tgt_luns: list[str] = field(default_factory=list)
    processes: list[tuple[int, str, str]] = field(default_factory=list)

    @property
    def any_found(self) -> bool:
        return bool(
            self.mounts
            or self.dm_holders
            or self.loop_devs
            or self.lio_backstores
            or self.tgt_luns
            or self.processes
        )


@dataclass
class StepResult:
    name: str
    status: str  # OK | FAILED | SKIPPED | DRY_RUN
    detail: str = ""


# ---------------------------------------------------------------------------
# Logging & Locking
# ---------------------------------------------------------------------------


class RunLogger:
    """Streams timestamped log lines to stdout and a rotated per-run log file."""

    def __init__(
        self,
        log_dir: Path,
        retention: int = DEFAULT_LOG_RETENTION,
        owner_user: str | None = None,
        file_prefix: str = "update",
    ) -> None:
        self.log_dir = log_dir
        self.retention = retention
        self.owner_user = owner_user
        self.file_prefix = file_prefix or "update"
        self.log_file: Path | None = None
        self._fp = None
        self._progress_tracker: Any = None

    def set_progress_tracker(self, tracker: Any) -> None:
        """Attach (or clear) a live ProgressTracker that receives every logged line."""
        self._progress_tracker = tracker

    def open(self) -> Path | None:
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            if self.log_dir.is_symlink():
                raise OSError(f"Refusing symlinked log directory: {self.log_dir}")
            stamp = time.strftime("%Y-%m-%d-%H%M%S")
            self.log_file = self.log_dir / f"{self.file_prefix}-{stamp}.log"
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.log_file, flags, 0o644)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise OSError(f"Log path is not a regular file: {self.log_file}")
                self._fchown_best_effort(fd)
                self._fp = os.fdopen(fd, "a", encoding="utf-8", buffering=1)
            except BaseException:
                if self._fp is None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                raise
            self._chown_dir_best_effort(self.log_dir)
            self._prune_old_logs()
        except OSError as exc:
            self.log_file = None
            self._fp = None
            self.log(f"[WARN] Could not open log file in {self.log_dir}: {exc}")
        return self.log_file

    def _fchown_best_effort(self, fd: int) -> None:
        if os.geteuid() != 0 or not self.owner_user:
            return
        try:
            pw = pwd.getpwnam(self.owner_user)
            os.fchown(fd, pw.pw_uid, pw.pw_gid)
        except (KeyError, OSError):
            pass

    def _chown_dir_best_effort(self, path: Path) -> None:
        if os.geteuid() != 0 or not self.owner_user:
            return
        try:
            pw = pwd.getpwnam(self.owner_user)
            dir_flags = (
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            dir_fd = os.open(path, dir_flags)
            try:
                os.fchown(dir_fd, pw.pw_uid, pw.pw_gid)
            finally:
                os.close(dir_fd)
        except (KeyError, OSError):
            pass

    def _chown_best_effort(self, path: Path) -> None:
        if os.geteuid() != 0 or not self.owner_user:
            return
        try:
            if path.is_symlink():
                return
            pw = pwd.getpwnam(self.owner_user)
            os.lchown(path, pw.pw_uid, pw.pw_gid)
        except (KeyError, OSError):
            pass

    def _prune_old_logs(self) -> None:
        if self.retention <= 0:
            return
        try:
            logs = sorted(self.log_dir.glob(f"{self.file_prefix}-*.log"))
            excess = len(logs) - self.retention
            for old in logs[: max(0, excess)]:
                old.unlink(missing_ok=True)
        except OSError:
            pass

    def log(self, message: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        tracker = self._progress_tracker
        for line in str(message).splitlines() or [""]:
            formatted = f"[{stamp}] {line}"
            print(formatted, flush=True)
            if self._fp is not None:
                try:
                    self._fp.write(formatted + "\n")
                except OSError:
                    pass
            if tracker is not None:
                try:
                    tracker.feed_line(line)
                except Exception:
                    pass

    def close(self) -> None:
        if self._fp is not None:
            try:
                self._fp.close()
            except OSError:
                pass
            self._fp = None


class ExclusiveLock:
    """Non-blocking flock context manager preventing overlapping scheduled runs."""

    def __init__(self, lock_path: Path) -> None:
        self.requested_path = lock_path
        self.active_path: Path | None = None
        self._fp = None

    def acquire(self, timeout: float = 0.0, poll_interval: float = 5.0) -> bool:
        candidates = [self.requested_path]
        # Only fall back to /tmp for unprivileged invocations (e.g. non-root --dry-run).
        # Root must never fall back to world-writable /tmp where local users could DoS or spoof locks.
        if os.geteuid() != 0:
            fallback = Path("/tmp") / self.requested_path.name
            if fallback != self.requested_path:
                candidates.append(fallback)

        deadline: float | None = None
        if timeout > 0:
            deadline = time.monotonic() + timeout
        wait_forever = timeout < 0
        step = max(0.01, float(poll_interval))

        nofollow = getattr(os, "O_NOFOLLOW", 0)
        last_err: OSError | None = None
        for path in candidates:
            writable = True
            fp = None
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(path, os.O_RDWR | os.O_CREAT | nofollow, 0o644)
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise OSError(f"Lock path is not a regular file: {path}")
                    fp = os.fdopen(fd, "a+")
                except BaseException:
                    if fp is None:
                        os.close(fd)
                    raise
            except OSError as exc:
                # If the lock file already exists (e.g. root-owned 0644 in /run/lock when
                # running --dry-run as non-root, or user-owned in sticky /tmp under
                # fs.protected_regular=2), open read-only without following symlinks so flock
                # locks the SAME inode instead of silently splitting across a second fallback lock file.
                try:
                    fd = os.open(path, os.O_RDONLY | nofollow)
                    try:
                        if not stat.S_ISREG(os.fstat(fd).st_mode):
                            raise OSError(f"Lock path is not a regular file: {path}")
                        fp = os.fdopen(fd, "r")
                        writable = False
                    except BaseException:
                        if fp is None:
                            os.close(fd)
                        raise
                except OSError as ro_exc:
                    last_err = ro_exc if path.exists() else exc
                    continue

            while True:
                try:
                    fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if not wait_forever:
                        if deadline is None:
                            fp.close()
                            self.active_path = path
                            return False
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            fp.close()
                            self.active_path = path
                            return False
                        time.sleep(min(step, remaining))
                    else:
                        time.sleep(step)

            self._fp = fp
            self.active_path = path
            if writable:
                try:
                    fp.seek(0)
                    fp.truncate()
                    fp.write(f"{os.getpid()}\n")
                    fp.flush()
                except OSError:
                    pass
            return True

        raise RuntimeError(f"Could not create lock file {self.requested_path}: {last_err}")

    def release(self) -> None:
        if self._fp is not None:
            try:
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self._fp.close()
            except OSError:
                pass
            self._fp = None


def is_lock_busy(lock_file: Path) -> bool:
    """Non-blocking probe to see if another process holds the exclusive lock."""
    lock = ExclusiveLock(lock_file)
    try:
        acquired = lock.acquire()
    except RuntimeError:
        return False
    if acquired:
        lock.release()
        return False
    return True


def progress_file_for_lock(lock_file: Path | str | None = None) -> Path:
    """Return the atomic job-progress JSON path paired with `lock_file`."""
    if lock_file is not None:
        lock_path = Path(lock_file).expanduser()
        if str(lock_path) != DEFAULT_LOCK_FILE:
            return lock_path.parent / f"{lock_path.name}.progress.json"
    env_override = os.environ.get("NAS_PROGRESS_FILE", "").strip()
    if env_override:
        return Path(env_override).expanduser()
    return Path(DEFAULT_PROGRESS_FILE)


def write_progress_file(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write job progress JSON with world-readable (0644) permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fp:
            tmp_path = Path(fp.name)
            fp.write(json.dumps(dict(payload), indent=2) + "\n")
            fp.flush()
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def read_progress_file(path: Path) -> dict[str, Any] | None:
    """Safely read and parse job progress JSON, returning None when missing/unreadable."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return dict(data) if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None


def install_queue_file_for_lock(lock_file: Path | str | None = None) -> Path:
    """Return the persistent install queue JSON path paired with `lock_file`."""
    if lock_file is not None:
        lock_path = Path(lock_file).expanduser()
        if str(lock_path) != DEFAULT_LOCK_FILE:
            return lock_path.parent / f"{lock_path.name}.queue.json"
    env_override = os.environ.get("NAS_INSTALL_QUEUE_FILE", "").strip()
    if env_override:
        return Path(env_override).expanduser()
    return Path(DEFAULT_INSTALL_QUEUE_FILE)


def storage_lock_file_for_lock(lock_file: Path | str | None = None) -> Path:
    """Return the storage-mutation lock path paired with `lock_file`."""
    if lock_file is not None:
        lock_path = Path(lock_file).expanduser()
        if str(lock_path) != DEFAULT_LOCK_FILE:
            return lock_path.parent / f"{lock_path.name}.storage.lock"
    env_override = os.environ.get("NAS_STORAGE_LOCK_FILE", "").strip()
    if env_override:
        return Path(env_override).expanduser()
    return Path(DEFAULT_STORAGE_LOCK_FILE)


def install_queue_lock_for_path(queue_path: Path) -> Path:
    """Return the short-lived sidecar lock path guarding mutations to `queue_path`."""
    return queue_path.parent / f"{queue_path.name}.lock"


def install_queue_secrets_dir_for_path(queue_path: Path) -> Path:
    """Return the 0700 directory holding per-item secret files for `queue_path`."""
    return queue_path.parent / f"{queue_path.name}.secrets"


def new_queue_item_id(prefix: str = "q") -> str:
    """Generate a safe unique identifier for a queued game operation."""
    safe_prefix = re.sub(r"[^A-Za-z0-9_-]", "", prefix or "q")[:8] or "q"
    return f"{safe_prefix}-{int(time.time() * 1000)}-{os.urandom(4).hex()}"


def _validate_queue_item_id(item_id: str) -> str:
    cleaned = str(item_id or "").strip()
    if not _QUEUE_ITEM_ID_RE.match(cleaned) or cleaned in (".", ".."):
        raise ValueError(f"Invalid queue item id: {item_id!r}")
    return cleaned


def empty_install_queue() -> dict[str, Any]:
    """Return a fresh normalized empty install queue payload."""
    return {
        "version": 1,
        "worker_state": "idle",
        "worker_active": False,
        "worker_unit": "",
        "worker_pid": None,
        "worker_starting_at": None,
        "worker_exiting_at": None,
        "worker_launch_token": "",
        "updated_at": time.time(),
        "items": [],
    }


def normalize_install_queue(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Normalize a decoded install queue JSON dict."""
    base = empty_install_queue()
    if not isinstance(raw, Mapping):
        return base
    state = str(raw.get("worker_state") or "idle").strip().lower()
    if state not in ("idle", "starting", "running"):
        state = "idle"
    raw_items = raw.get("items")
    items: list[dict[str, Any]] = []
    if isinstance(raw_items, list):
        for entry in raw_items:
            if isinstance(entry, Mapping) and str(entry.get("id") or "").strip():
                items.append(dict(entry))
    pid = raw.get("worker_pid")
    base.update(
        {
            "version": 1,
            "worker_state": state,
            "worker_active": bool(raw.get("worker_active")) and state == "running",
            "worker_unit": str(raw.get("worker_unit") or ""),
            "worker_pid": int(pid) if isinstance(pid, int) and pid > 0 else None,
            "worker_starting_at": (
                float(raw["worker_starting_at"])
                if isinstance(raw.get("worker_starting_at"), (int, float))
                else None
            ),
            "worker_exiting_at": (
                float(raw["worker_exiting_at"])
                if isinstance(raw.get("worker_exiting_at"), (int, float))
                else None
            ),
            "worker_launch_token": str(raw.get("worker_launch_token") or ""),
            "updated_at": (
                float(raw["updated_at"])
                if isinstance(raw.get("updated_at"), (int, float))
                else time.time()
            ),
            "items": items,
        }
    )
    return base


def _prune_install_queue_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep all pending/running items and the newest terminal items."""
    terminal_statuses = {"completed", "failed", "cancelled"}
    terminal_indices = [
        idx for idx, item in enumerate(items) if str(item.get("status") or "") in terminal_statuses
    ]
    excess = len(terminal_indices) - MAX_QUEUE_HISTORY_ITEMS
    if excess <= 0:
        return items
    drop_set = set(terminal_indices[:excess])
    return [item for idx, item in enumerate(items) if idx not in drop_set]


def read_install_queue(path: Path) -> dict[str, Any]:
    """Safely read and normalize the install queue JSON file."""
    try:
        if path.is_symlink() or not path.is_file():
            return empty_install_queue()
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return normalize_install_queue(data if isinstance(data, Mapping) else None)
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return empty_install_queue()


def write_install_queue(path: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Atomically write install queue JSON with world-readable (0644) permissions."""
    normalized = normalize_install_queue(payload)
    normalized["items"] = _prune_install_queue_items(normalized["items"])
    normalized["updated_at"] = time.time()
    write_progress_file(path, normalized)
    return normalized


def update_install_queue(
    path: Path,
    mutator: Callable[[dict[str, Any]], Any],
    *,
    timeout: float = 5.0,
) -> tuple[dict[str, Any], Any]:
    """Atomically read-modify-write the install queue under its sidecar flock."""
    lock = ExclusiveLock(install_queue_lock_for_path(path))
    if not lock.acquire(timeout=timeout, poll_interval=0.05):
        raise RuntimeError(f"Could not acquire install queue lock for {path} within {timeout:.1f}s.")
    try:
        data = read_install_queue(path)
        result = mutator(data)
        saved = write_install_queue(path, data)
        return saved, result
    finally:
        lock.release()


def write_queue_item_secret(queue_path: Path, item_id: str, secret_value: str) -> Path:
    """Store a queued item's secret (e.g. Steam beta password) in a 0700 dir as a 0600 file."""
    safe_id = _validate_queue_item_id(item_id)
    secrets_dir = install_queue_secrets_dir_for_path(queue_path)
    secrets_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(secrets_dir, 0o700)
    except OSError:
        pass
    target_path = secrets_dir / safe_id
    fd, tmp_name = tempfile.mkstemp(prefix=f".{safe_id}.", dir=str(secrets_dir))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        payload = secret_value.encode("utf-8")
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write creating queue secret file")
            view = view[written:]
        os.close(fd)
        fd = -1
        os.replace(tmp_path, target_path)
        return target_path
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        tmp_path.unlink(missing_ok=True)
        raise


def consume_queue_item_secret(queue_path: Path, item_id: str) -> str | None:
    """Read a queued item's secret file without following symlinks and unlink it immediately."""
    try:
        safe_id = _validate_queue_item_id(item_id)
    except ValueError:
        return None
    target_path = install_queue_secrets_dir_for_path(queue_path) / safe_id
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(target_path, flags)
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
            target_path.unlink(missing_ok=True)
        except OSError:
            pass


def delete_queue_item_secret(queue_path: Path, item_id: str) -> None:
    """Delete a queued item's secret file if present."""
    try:
        safe_id = _validate_queue_item_id(item_id)
    except ValueError:
        return
    target_path = install_queue_secrets_dir_for_path(queue_path) / safe_id
    try:
        target_path.unlink(missing_ok=True)
    except OSError:
        pass


# Network interfaces that mirror another interface (bridges, bonds, VLANs,
# containers, VPNs) are skipped so host-wide throughput is not double-counted.
_VIRTUAL_NET_IFACE_PREFIXES = (
    "veth",
    "docker",
    "br",
    "virbr",
    "vmnet",
    "tap",
    "tun",
    "wg",
    "zt",
    "lxc",
    "incus",
    "cni",
    "flannel",
    "cilium",
    "kube",
    "macvlan",
    "macvtap",
    "bond",
    "team",
    "dummy",
    "ifb",
    "sit",
    "gre",
    "gretap",
    "ip6tnl",
    "ipip",
    "fou",
    "vxlan",
    "geneve",
    "erspan",
    "nlmon",
)
# Whole-disk block devices only (partitions, dm, loop, md, and ram devices are
# skipped to avoid double-counting I/O that is already visible on the disk).
_WHOLE_DISK_RE = re.compile(
    r"^(?:sd[a-z]+|vd[a-z]+|xvd[a-z]+|hd[a-z]+|nvme\d+c\d+n\d+|nvme\d+n\d+"
    r"|mmcblk\d+|pmem\d+|dasd[a-z]+)$"
)
_DISKSTAT_SECTOR_BYTES = 512


def _is_counted_net_interface(name: str) -> bool:
    if not name or name == "lo" or "." in name:
        return False
    return not name.startswith(_VIRTUAL_NET_IFACE_PREFIXES)


def parse_proc_net_dev(text: str) -> tuple[int, int]:
    """Sum (rx_bytes, tx_bytes) from `/proc/net/dev` for physical-ish interfaces."""
    rx_total = 0
    tx_total = 0
    for line in text.splitlines():
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        if not _is_counted_net_interface(name.strip()):
            continue
        fields = rest.split()
        if len(fields) < 9:
            continue
        try:
            rx_total += int(fields[0])
            tx_total += int(fields[8])
        except ValueError:
            continue
    return rx_total, tx_total


def read_network_counters(path: Path = Path("/proc/net/dev")) -> tuple[int, int] | None:
    """Return cumulative host network `(rx_bytes, tx_bytes)` or None if unavailable."""
    try:
        return parse_proc_net_dev(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None


def parse_proc_diskstats(text: str) -> tuple[int, int]:
    """Sum (read_bytes, write_bytes) for whole disks from `/proc/diskstats`."""
    read_total = 0
    write_total = 0
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 14:
            continue
        name = fields[2]
        if not _WHOLE_DISK_RE.match(name):
            continue
        try:
            sectors_read = int(fields[5])
            sectors_written = int(fields[9])
        except ValueError:
            continue
        read_total += sectors_read * _DISKSTAT_SECTOR_BYTES
        write_total += sectors_written * _DISKSTAT_SECTOR_BYTES
    return read_total, write_total


def read_disk_counters(path: Path = Path("/proc/diskstats")) -> tuple[int, int] | None:
    """Return cumulative host disk `(read_bytes, write_bytes)` or None if unavailable."""
    try:
        return parse_proc_diskstats(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None


def _progress_monitor_settings() -> tuple[bool, float]:
    """Read progress-monitor enable/interval settings, falling back to safe defaults."""
    enabled = True
    raw_enabled = os.environ.get(PROGRESS_MONITOR_ENV, "").strip()
    if raw_enabled:
        try:
            enabled = parse_bool_flag(raw_enabled, default=True, name=PROGRESS_MONITOR_ENV)
        except ValueError:
            enabled = True
    try:
        interval = float(
            os.environ.get(PROGRESS_MONITOR_INTERVAL_ENV, DEFAULT_PROGRESS_MONITOR_INTERVAL_SEC)
        )
    except ValueError:
        interval = DEFAULT_PROGRESS_MONITOR_INTERVAL_SEC
    if not math.isfinite(interval) or interval <= 0:
        interval = DEFAULT_PROGRESS_MONITOR_INTERVAL_SEC
    return enabled, max(0.25, min(60.0, interval))


_STEAM_UPDATE_STATE_RE = re.compile(
    r"Update\s+state\s+\(0x[0-9a-fA-F]+\)\s+([A-Za-z][A-Za-z ]*?),\s*"
    r"progress:\s*(\d+(?:\.\d+)?)\s*\((\d+)\s*/\s*(\d+)\)",
    re.IGNORECASE,
)
_STEAM_SELF_UPDATE_RE = re.compile(
    r"Downloading\s+update\s+\(\s*(\d+)\s*/\s*(\d+)\s*KB\s*\)",
    re.IGNORECASE,
)
_STEAM_SUCCESS_APP_RE = re.compile(
    r"Success!\s+App\s+'(\d+)'\s+(fully installed|already up to date)",
    re.IGNORECASE,
)
_HOYO_PROGRESS_RE = re.compile(
    r"^\[PROGRESS\]\s+hoyo\s+(\d+)/(\d+)\s+(?:pkg=(\S+)\s+)?biz=(\S+)\s+name=(.+)$"
)
_AGL_PROGRESS_RE = re.compile(
    r"^\[PROGRESS\]\s+agl\s+(\d+)/(\d+)\s+game=(\S+)\s+name=(.+)$"
)
_STEAM_PROGRESS_RE = re.compile(
    r"^\[PROGRESS\]\s+steam\s+(\d+)/(\d+)\s+appid=(\S+)(?:\s+expected_bytes=(\d+))?\s+name=(.+)$"
)
_CLONE_PROGRESS_RE = re.compile(
    r"^\[PROGRESS\]\s+clones\s+(\d+)/(\d+)\s+lv=(\S+)$"
)
_GARENA_PROGRESS_PREFIX = "[GARENA_PROGRESS]"
_PCT_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_BYTE_PAIR_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(B|KB|KiB|MB|MiB|GB|GiB|TB|TiB)\s*/\s*"
    r"(\d+(?:\.\d+)?)\s*(B|KB|KiB|MB|MiB|GB|GiB|TB|TiB)",
    re.IGNORECASE,
)
_UNIT_MULT = {
    "b": 1,
    "kb": 1000,
    "kib": 1024,
    "mb": 1000**2,
    "mib": 1024**2,
    "gb": 1000**3,
    "gib": 1024**3,
    "tb": 1000**4,
    "tib": 1024**4,
}


_TIMESTAMP_PREFIX_RE = re.compile(
    r"^\[\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\]\s*"
)
_TEXT_STAGE_PREFIXES = (
    ("downloading ", "downloading"),
    ("verifying ", "verifying"),
    ("patching ", "patching"),
    ("extracting ", "extracting"),
    ("cleaning ", "cleaning"),
)


def _strip_log_prefix(line: str) -> tuple[str, str]:
    """Strip known tool prefixes (`[Steam]`, `[HoYo]`, `[FCO]`, `[CLONE]`) and timestamps."""
    stripped = line.strip()
    hint_phase = ""
    while stripped:
        m_ts = _TIMESTAMP_PREFIX_RE.match(stripped)
        if m_ts:
            stripped = stripped[m_ts.end() :].strip()
            continue
        matched_tool = False
        for prefix, phase in (
            ("[HoYo]", "hoyo"),
            ("[Steam]", "steam"),
            ("[AGL]", "agl"),
            ("[Garena]", "garena"),
            ("[FCO]", "fco"),
            ("[CLONE]", "clones"),
        ):
            if stripped.startswith(prefix):
                if not hint_phase:
                    hint_phase = phase
                stripped = stripped[len(prefix) :].strip()
                matched_tool = True
                break
        if not matched_tool:
            break
    return hint_phase, stripped


class ProgressTracker:
    """Parses live updater output lines and writes throttled atomic progress JSON."""

    def __init__(
        self,
        progress_path: Path | None,
        *,
        action: str = "",
        target_type: str = "",
        target_id: str = "",
        target_name: str = "",
        unit: str = "",
        job_id: str = "",
        cancellable: bool = True,
        min_write_interval_sec: float = 0.5,
    ) -> None:
        self.progress_path = progress_path
        self.min_write_interval_sec = max(0.05, float(min_write_interval_sec))
        now = time.time()

        # Inherit friendly display metadata if a UI launcher just pre-seeded this job.
        if progress_path is not None and not target_name:
            prev = read_progress_file(progress_path)
            if (
                prev is not None
                and prev.get("state") in ("running", "starting")
                and (not action or prev.get("action") == action)
                and (not target_id or str(prev.get("target_id") or "") == str(target_id))
                and abs(now - float(prev.get("started_at") or now)) < 60.0
            ):
                target_name = str(prev.get("target_name") or "")
                job_id = job_id or str(prev.get("job_id") or "")
                unit = unit or str(prev.get("unit") or "")

        self._last_write_mono = 0.0
        self._pkg_pct: float | None = None
        self._lock = threading.RLock()
        self._monitor_enabled, self._monitor_interval_sec = _progress_monitor_settings()
        self._monitor_stop = threading.Event()
        self._monitor_thread: threading.Thread | None = None
        self._prev_net: tuple[float, int, int] | None = None
        self._prev_disk: tuple[float, int, int] | None = None
        self._net_base: tuple[int, int] | None = None
        self._disk_base: tuple[int, int] | None = None
        self.data: dict[str, Any] = {
            "job_id": job_id or f"job-{int(now)}-{os.getpid()}",
            "pid": os.getpid(),
            "unit": unit,
            "action": action,
            "target_type": target_type,
            "target_id": target_id,
            "target_name": target_name,
            "state": "running",
            "phase": target_type or "preparing",
            "stage": "starting",
            "message": "Starting job...",
            "percent": None,
            "bytes_done": None,
            "bytes_total": None,
            "items_done": None,
            "items_total": None,
            "net_rx_bps": None,
            "net_tx_bps": None,
            "disk_read_bps": None,
            "disk_write_bps": None,
            "net_rx_bytes": 0,
            "net_tx_bytes": 0,
            "disk_read_bytes": 0,
            "disk_write_bytes": 0,
            "started_at": now,
            "updated_at": now,
            "finished_at": None,
            "cancellable": bool(cancellable),
            "error": None,
        }

    def start(self, message: str | None = None) -> None:
        with self._lock:
            if message:
                self.data["message"] = message
            self.flush(force=True)
            self._ensure_monitor_locked()

    def reset_target(
        self,
        *,
        action: str,
        target_type: str,
        target_id: str,
        target_name: str = "",
        stage: str = "starting",
        message: str = "Starting...",
        queue_item_id: str = "",
    ) -> None:
        """Switch the active progress target cleanly (e.g. between queued games)."""
        with self._lock:
            self._pkg_pct = None
            self.data["action"] = action
            self.data["target_type"] = target_type
            self.data["target_id"] = target_id
            self.data["target_name"] = target_name
            self.data["state"] = "running"
            self.data["phase"] = target_type or "preparing"
            self.data["stage"] = stage
            self.data["message"] = message
            self.data["percent"] = None
            self.data["bytes_done"] = None
            self.data["bytes_total"] = None
            self.data["items_done"] = None
            self.data["items_total"] = None
            self.data["queue_item_id"] = queue_item_id
            self.data["cancellable"] = True
            self.data["error"] = None
            self.flush(force=True)
            self._ensure_monitor_locked()

    def _ensure_monitor_locked(self) -> None:
        """Start the background throughput sampler once (caller holds the lock)."""
        if self.progress_path is None or not self._monitor_enabled:
            return
        thread = self._monitor_thread
        if thread is not None and thread.is_alive():
            return
        self._monitor_stop.clear()
        self._sample_io_locked()
        thread = threading.Thread(
            target=self._monitor_loop,
            name="nas-progress-monitor",
            daemon=True,
        )
        self._monitor_thread = thread
        thread.start()

    def _stop_monitor(self) -> None:
        self._monitor_stop.set()
        thread = self._monitor_thread
        self._monitor_thread = None
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=max(0.5, min(2.0, self._monitor_interval_sec * 2.0)))

    def _monitor_loop(self) -> None:
        while not self._monitor_stop.wait(self._monitor_interval_sec):
            try:
                with self._lock:
                    self._sample_io_locked()
            except Exception:
                # Sampling must never break an in-flight update.
                pass

    def _sample_io_locked(self) -> None:
        """Sample host network/disk counters and write smoothed rates."""
        now = time.monotonic()
        net = read_network_counters()
        if net is None:
            self.data["net_rx_bps"] = None
            self.data["net_tx_bps"] = None
        else:
            rx_bytes, tx_bytes = net
            if (
                self._net_base is None
                or rx_bytes < self._net_base[0]
                or tx_bytes < self._net_base[1]
            ):
                self._net_base = (rx_bytes, tx_bytes)
            self.data["net_rx_bytes"] = max(0, rx_bytes - self._net_base[0])
            self.data["net_tx_bytes"] = max(0, tx_bytes - self._net_base[1])
            prev = self._prev_net
            if prev is None:
                self.data["net_rx_bps"] = 0
                self.data["net_tx_bps"] = 0
            else:
                elapsed = now - prev[0]
                if elapsed > 0:
                    self.data["net_rx_bps"] = max(0, int((rx_bytes - prev[1]) / elapsed))
                    self.data["net_tx_bps"] = max(0, int((tx_bytes - prev[2]) / elapsed))
            self._prev_net = (now, rx_bytes, tx_bytes)

        disk = read_disk_counters()
        if disk is None:
            self.data["disk_read_bps"] = None
            self.data["disk_write_bps"] = None
        else:
            read_bytes, write_bytes = disk
            if (
                self._disk_base is None
                or read_bytes < self._disk_base[0]
                or write_bytes < self._disk_base[1]
            ):
                self._disk_base = (read_bytes, write_bytes)
            self.data["disk_read_bytes"] = max(0, read_bytes - self._disk_base[0])
            self.data["disk_write_bytes"] = max(0, write_bytes - self._disk_base[1])
            prev = self._prev_disk
            if prev is None:
                self.data["disk_read_bps"] = 0
                self.data["disk_write_bps"] = 0
            else:
                elapsed = now - prev[0]
                if elapsed > 0:
                    self.data["disk_read_bps"] = max(0, int((read_bytes - prev[1]) / elapsed))
                    self.data["disk_write_bps"] = max(0, int((write_bytes - prev[2]) / elapsed))
            self._prev_disk = (now, read_bytes, write_bytes)

        self.flush(force=True)

    def _maybe_write(self, *, significant: bool) -> None:
        now_mono = time.monotonic()
        if not significant and (now_mono - self._last_write_mono) < self.min_write_interval_sec:
            return
        self.flush(force=True)

    def flush(self, *, force: bool = False) -> None:
        if self.progress_path is None:
            return
        with self._lock:
            now_mono = time.monotonic()
            if not force and (now_mono - self._last_write_mono) < self.min_write_interval_sec:
                return
            self.data["updated_at"] = time.time()
            try:
                write_progress_file(self.progress_path, self.data)
                self._last_write_mono = now_mono
            except OSError:
                pass

    def finish(
        self,
        status: str,
        *,
        message: str | None = None,
        error: str | None = None,
    ) -> None:
        self._stop_monitor()
        with self._lock:
            now = time.time()
            self.data["state"] = status
            if status == "completed":
                self.data["stage"] = "done"
                self.data["percent"] = 100.0
                self.data["error"] = None
                if message:
                    self.data["message"] = message
                elif not self.data.get("message"):
                    self.data["message"] = "Completed"
            elif status == "cancelled":
                self.data["stage"] = "cancelled"
                self.data["error"] = error or "Cancelled by user"
                self.data["message"] = message or "Cancelled by user"
            else:
                self.data["stage"] = "failed"
                self.data["error"] = error or message or "Job failed"
                if message:
                    self.data["message"] = message
            self.data["cancellable"] = False
            self.data["finished_at"] = now
            self.flush(force=True)

    def _compute_weighted_pct(self, item_pct: float) -> float:
        items_total = self.data.get("items_total")
        items_done = self.data.get("items_done")
        if isinstance(items_total, int) and items_total > 1 and isinstance(items_done, int):
            done = max(0, min(items_total - 1, items_done))
            pct = ((done + max(0.0, min(100.0, item_pct)) / 100.0) / items_total) * 100.0
            return round(max(0.0, min(100.0, pct)), 1)
        return round(max(0.0, min(100.0, item_pct)), 1)

    def feed_line(self, raw_line: str) -> None:
        """Update progress state from a raw stdout/log line."""
        with self._lock:
            self._feed_line_locked(raw_line)

    def _feed_line_locked(self, raw_line: str) -> None:
        hint_phase, text = _strip_log_prefix(str(raw_line or ""))
        if not text:
            return

        if hint_phase and self.data.get("phase") in ("preparing", "", "mounting", "quiescing"):
            self.data["phase"] = hint_phase

        # 1) Explicit structured progress markers
        if text.startswith(_GARENA_PROGRESS_PREFIX):
            raw_json = text[len(_GARENA_PROGRESS_PREFIX) :].strip()
            try:
                gp_data = json.loads(raw_json)
            except json.JSONDecodeError:
                gp_data = None
            if isinstance(gp_data, dict):
                prev_stage = self.data.get("stage")
                new_stage = str(gp_data.get("stage") or "downloading").strip().lower()
                self.data["phase"] = "garena"
                self.data["target_type"] = self.data.get("target_type") or "garena"
                self.data["target_id"] = self.data.get("target_id") or "32837"
                if not self.data.get("target_name"):
                    self.data["target_name"] = "FC Online (Garena)"
                self.data["stage"] = new_stage
                pct = gp_data.get("percent")
                if isinstance(pct, (int, float)) and math.isfinite(float(pct)):
                    self.data["percent"] = round(max(0.0, min(100.0, float(pct))), 1)
                elif new_stage in ("checking", "preparing", "cleaning", "finalizing"):
                    self.data["percent"] = None
                b_done = gp_data.get("bytes_done")
                b_total = gp_data.get("bytes_total")
                if isinstance(b_total, int) and b_total > 0:
                    self.data["bytes_total"] = b_total
                    self.data["bytes_done"] = max(0, int(b_done or 0))
                elif new_stage in ("checking", "preparing"):
                    self.data["bytes_done"] = None
                    self.data["bytes_total"] = None
                i_done = gp_data.get("items_done")
                i_total = gp_data.get("items_total")
                if isinstance(i_total, int) and i_total > 0:
                    self.data["items_total"] = i_total
                    self.data["items_done"] = max(0, int(i_done or 0))
                spd = gp_data.get("speed_bps")
                self.data["speed_bps"] = int(spd) if isinstance(spd, (int, float)) and spd > 0 else None
                eta = gp_data.get("eta_sec")
                self.data["eta_sec"] = int(eta) if isinstance(eta, (int, float)) and eta >= 0 else None
                cur_file = str(gp_data.get("current_file") or "")
                self.data["current_file"] = cur_file
                msg = str(gp_data.get("message") or "").strip()
                if msg:
                    self.data["message"] = msg[:180]
                significant = (
                    new_stage != prev_stage
                    or new_stage in ("done", "failed", "cancelled")
                    or (isinstance(self.data.get("percent"), (int, float)) and self.data["percent"] >= 100.0)
                )
                self._maybe_write(significant=significant)
                return

        m_hoyo = _HOYO_PROGRESS_RE.match(text)
        if m_hoyo:
            idx, total, pkg, biz, name = (
                int(m_hoyo.group(1)),
                max(1, int(m_hoyo.group(2))),
                m_hoyo.group(3) or "",
                m_hoyo.group(4),
                m_hoyo.group(5).strip(),
            )
            self.data["phase"] = "hoyo"
            self.data["target_type"] = self.data.get("target_type") or "hoyo"
            self.data["target_id"] = biz
            if name:
                self.data["target_name"] = name
            if pkg:
                self.data["stage"] = "downloading"
            elif self.data.get("action") == "uninstall-hoyo":
                self.data["stage"] = "uninstalling"
            elif self.data.get("stage") in ("starting", "checking", "mounting", "preparing", "preflight"):
                self.data["stage"] = "downloading"
            self.data["items_done"] = max(0, idx - 1)
            self.data["items_total"] = total
            self.data["bytes_done"] = None
            self.data["bytes_total"] = None
            self._pkg_pct = 0.0
            self.data["percent"] = self._compute_weighted_pct(0.0)
            if pkg:
                self.data["message"] = f"{name} — Downloading package {pkg} ({idx}/{total})"
            elif self.data["stage"] == "uninstalling":
                self.data["message"] = f"Removing {name} ({idx}/{total})"
            else:
                self.data["message"] = f"{name} ({idx}/{total})"
            self._maybe_write(significant=True)
            return

        m_agl = _AGL_PROGRESS_RE.match(text)
        if m_agl:
            cur, tot, game_id, name = (
                int(m_agl.group(1)),
                max(1, int(m_agl.group(2))),
                m_agl.group(3),
                m_agl.group(4).strip(),
            )
            self.data["phase"] = "agl"
            self.data["target_type"] = self.data.get("target_type") or "agl"
            self.data["target_id"] = game_id
            if name:
                self.data["target_name"] = name
            self.data["items_done"] = max(0, cur)
            self.data["items_total"] = tot
            self.data["bytes_done"] = None
            self.data["bytes_total"] = None
            self.data["stage"] = "downloading"
            self.data["percent"] = round(min(100.0, max(0.0, (cur / tot) * 100.0)), 1)
            self.data["message"] = f"{name} ({cur}/{tot})"
            self._maybe_write(significant=True)
            return

        m_steam = _STEAM_PROGRESS_RE.match(text)
        if m_steam:
            idx, total, appid, exp_bytes_raw, name = (
                int(m_steam.group(1)),
                max(1, int(m_steam.group(2))),
                m_steam.group(3),
                m_steam.group(4),
                m_steam.group(5).strip(),
            )
            self.data["phase"] = "steam"
            self.data["target_type"] = self.data.get("target_type") or "steam"
            if (
                total > 1
                or not self.data.get("target_id")
                or "," in str(self.data.get("target_id"))
            ):
                self.data["target_id"] = appid
            if name:
                self.data["target_name"] = name
            self.data["stage"] = "preparing"
            self.data["items_done"] = max(0, idx - 1)
            self.data["items_total"] = total
            self.data["bytes_done"] = None
            self.data["bytes_total"] = int(exp_bytes_raw) if exp_bytes_raw else None
            self.data["message"] = f"Updating {name} ({idx}/{total})..." if total > 1 else f"Updating {name}..."
            self._maybe_write(significant=True)
            return

        m_clone = _CLONE_PROGRESS_RE.match(text)
        if m_clone:
            idx, total, lv = int(m_clone.group(1)), max(1, int(m_clone.group(2))), m_clone.group(3)
            self.data["phase"] = "clones"
            self.data["stage"] = "refreshing"
            self.data["items_done"] = max(0, idx - 1)
            self.data["items_total"] = total
            self.data["bytes_done"] = None
            self.data["bytes_total"] = None
            self.data["percent"] = round(((idx - 1) / total) * 100.0, 1)
            self.data["message"] = f"Refreshing thin clone {lv} ({idx}/{total})..."
            self._maybe_write(significant=True)
            return

        # 2) SteamCMD native progress lines
        m_st = _STEAM_UPDATE_STATE_RE.search(text)
        if m_st:
            state_word = m_st.group(1).strip().lower()
            raw_pct = float(m_st.group(2))
            b_done = int(m_st.group(3))
            b_total = int(m_st.group(4))
            self.data["phase"] = "steam"
            stage_map = {
                "reconfiguring": "reconfiguring",
                "preallocating": "preallocating",
                "downloading": "downloading",
                "verifying": "verifying",
                "verifying update": "verifying",
                "committing": "committing",
                "staging": "committing",
            }
            new_stage = stage_map.get(state_word, state_word.replace(" ", "_"))
            prev_stage = self.data.get("stage")
            self.data["stage"] = new_stage
            self.data["bytes_done"] = b_done if b_total > 0 else None
            self.data["bytes_total"] = b_total if b_total > 0 else None
            if new_stage == "reconfiguring" and b_total == 0 and raw_pct <= 0.0:
                self.data["percent"] = None
            else:
                self.data["percent"] = self._compute_weighted_pct(raw_pct)
            label = new_stage.replace("_", " ").capitalize()
            pct_str = f"{raw_pct:.1f}%" if self.data["percent"] is not None else "..."
            self.data["message"] = f"SteamCMD {label}: {pct_str}"
            significant = (new_stage != prev_stage) or raw_pct >= 100.0
            self._maybe_write(significant=significant)
            return

        m_self = _STEAM_SELF_UPDATE_RE.search(text)
        if m_self:
            done_kb, total_kb = int(m_self.group(1)), int(m_self.group(2))
            self.data["phase"] = "steam"
            self.data["stage"] = "bootstrapping"
            if total_kb > 0:
                self.data["bytes_done"] = done_kb * 1024
                self.data["bytes_total"] = total_kb * 1024
                pct = round((done_kb / total_kb) * 100.0, 1)
                self.data["percent"] = pct
                self.data["message"] = f"Updating SteamCMD runtime ({pct:.1f}%)"
            self._maybe_write(significant=(done_kb >= total_kb and total_kb > 0))
            return

        m_succ = _STEAM_SUCCESS_APP_RE.search(text)
        if m_succ:
            self.data["phase"] = "steam"
            self.data["stage"] = "finalizing"
            if not isinstance(self.data.get("items_total"), int) or self.data["items_total"] <= 1:
                self.data["percent"] = 100.0
            self.data["message"] = f"Verified App {m_succ.group(1)} ({m_succ.group(2)})"
            self._maybe_write(significant=True)
            return

        # 3) Byte/Percentage tokens in Sophon (HoYo) or VM/tool lines
        m_bytes = _BYTE_PAIR_RE.search(text)
        m_pct = _PCT_TOKEN_RE.search(text)
        if (m_pct or m_bytes) and hint_phase != "clones":
            if m_bytes:
                d_val, d_unit = float(m_bytes.group(1)), m_bytes.group(2).lower()
                t_val, t_unit = float(m_bytes.group(3)), m_bytes.group(4).lower()
                b_done = int(d_val * _UNIT_MULT.get(d_unit, 1))
                b_total = int(t_val * _UNIT_MULT.get(t_unit, 1))
                if b_total > 0:
                    self.data["bytes_done"] = b_done
                    self.data["bytes_total"] = b_total
            item_pct: float | None = float(m_pct.group(1)) if m_pct else None
            if item_pct is None and m_bytes and self.data.get("bytes_total"):
                item_pct = (self.data["bytes_done"] / self.data["bytes_total"]) * 100.0
            if item_pct is not None and 0.0 <= item_pct <= 100.0:
                prev_stage = self.data.get("stage")
                low_text = text.lower()
                inferred_stage: str | None = None
                for pfx, stg in _TEXT_STAGE_PREFIXES:
                    if low_text.startswith(pfx):
                        inferred_stage = stg
                        break
                if inferred_stage is not None:
                    self.data["stage"] = inferred_stage
                elif prev_stage in ("starting", "checking", "mounting", "preparing", "preflight"):
                    self.data["stage"] = "downloading"
                self.data["percent"] = self._compute_weighted_pct(item_pct)
                self.data["message"] = text[:160]
                self._maybe_write(
                    significant=(item_pct >= 100.0 or self.data.get("stage") != prev_stage)
                )
                return

        # 4) Lifecycle milestone detection
        low = text.lower()
        milestone: tuple[str | None, str, str, float | None] | None = None
        if "=== [phase 1a] updating hoyo" in low:
            milestone = ("hoyo", "checking", "Checking HoYoPlay updates...", None)
        elif "=== [phase 1b] updating steam" in low:
            milestone = ("steam", "checking", "Checking SteamLibrary updates...", None)
        elif "=== [phase 1e] updating agl" in low:
            milestone = ("agl", "checking", "Checking Anime Games Launcher updates...", None)
        elif "=== [phase 1d] updating garena" in low or "=== [garena]" in low:
            milestone = ("garena", "checking", "Checking Garena FC Online updates...", None)
        elif "=== [phase 2] updating fc online" in low:
            milestone = ("fco", "booting_vm", "Starting Windows VM for FC Online...", 5.0)
        elif "=== [phase 1c] updating fc online via wine" in low:
            milestone = ("fco", "starting", "Starting FC Online (Wine)...", 5.0)
        elif self.data.get("phase") == "fco" and "checking fc online update status" in low:
            milestone = ("fco", "checking", "Checking FC Online update status...", 15.0)
        elif self.data.get("phase") == "fco" and "clicked 'update app selected'" in low:
            milestone = ("fco", "downloading", "Downloading and applying FC Online patch...", 40.0)
        elif self.data.get("phase") == "fco" and "setup desktop closed" in low:
            milestone = ("fco", "finalizing", "Saving Garena metadata...", 90.0)
        elif "=== [phase 3]" in low or "=== [clone refresh]" in low:
            milestone = ("clones", "refreshing", "Refreshing idle PC thin clones...", None)
        elif "quiescing master" in low or "detaching lio" in low:
            milestone = (None, "quiescing", "Detaching iSCSI target cleanly...", None)
        elif text.startswith("Mounting /dev/"):
            milestone = (None, "mounting", "Mounting master game volume...", None)
        elif "scanning steamlibrary" in low or "querying valve servers" in low or "querying api.steamcmd.net" in low:
            milestone = ("steam", "checking", "Checking Steam build metadata...", None)
        elif "retrying with 'validate'" in low:
            self.data["bytes_done"] = None
            self.data["bytes_total"] = None
            milestone = ("steam", "verifying", "Verifying files with SteamCMD...", 0.0)
        elif "applying hdiff" in low or "hpatchz" in low:
            milestone = ("hoyo", "patching", "Applying delta patches...", None)
        elif "extracting predownload" in low or "overlaying staged" in low:
            milestone = ("hoyo", "extracting", "Extracting predownloaded update...", None)
        elif "uninstalling steam game" in low or text.startswith("==> Uninstalling "):
            milestone = (None, "uninstalling", text[:140], None)
        elif "running fstrim" in low or "unmounting /mnt/" in low:
            milestone = (None, "unmounting", "Flushing & unmounting master volume...", None)
        elif "waiting for qemu guest agent" in low:
            milestone = ("fco", "waiting_vm", "Waiting for Windows VM guest agent...", 15.0)
        elif self.data.get("phase") == "fco" and ("launching" in low or "updating" in low):
            milestone = ("fco", "updating", text[:140], 45.0)
        elif self.data.get("phase") == "fco" and ("shutting down" in low or "powering off" in low):
            milestone = ("fco", "stopping_vm", "Shutting down Windows VM...", 90.0)

        if milestone is not None:
            phase, stage, msg, pct = milestone
            if phase is not None:
                self.data["phase"] = phase
            self.data["stage"] = stage
            self.data["message"] = msg
            if pct is not None or stage in ("checking", "unmounting", "quiescing", "mounting"):
                self.data["percent"] = pct
            self._maybe_write(significant=True)


# ---------------------------------------------------------------------------
# Subprocess, File & User Privilege Helpers
# ---------------------------------------------------------------------------


def read_text_safe(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def build_base_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    existing_path = env.get("PATH", "")
    parts = [p for p in ENRICHED_PATH.split(":") if p]
    for p in existing_path.split(":"):
        if p and p not in parts:
            parts.append(p)
    env["PATH"] = ":".join(parts)
    env["LC_ALL"] = "C"
    if extra:
        env.update(extra)
    return env


def lookup_user_info(username: str) -> tuple[int, int, str]:
    """Return (uid, gid, home_dir) for username."""
    pw = pwd.getpwnam(username)
    return pw.pw_uid, pw.pw_gid, pw.pw_dir


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE pairs from a `.env` or EnvironmentFile without mutating os.environ."""
    if not path.is_file():
        return {}
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}

    values: dict[str, str] = {}
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENV_LINE_RE.match(line.rstrip("\r"))
        if not match:
            continue
        key, raw = match.group(1), match.group(2).strip()
        if len(raw) >= 2 and (
            (raw[0] == '"' and raw[-1] == '"') or (raw[0] == "'" and raw[-1] == "'")
        ):
            raw = raw[1:-1]
        values[key] = raw
    return values


def get_dotenv_path(env_file: Path | None = None) -> Path | None:
    """Resolve the active `.env` path (`NAS_ENV_FILE=''` disables `.env` lookup)."""
    if env_file is not None:
        return env_file
    if ENV_FILE_VAR in os.environ:
        raw = os.environ.get(ENV_FILE_VAR, "").strip()
        return Path(raw).expanduser() if raw else None
    return DEFAULT_ENV_FILE


def load_dotenv(path: Path | None = None, *, override: bool = False) -> dict[str, str]:
    """Load variables from `.env` into `os.environ` on explicit request."""
    target = get_dotenv_path(path)
    if target is None:
        return {}
    parsed = parse_env_file(target)
    for k, v in parsed.items():
        if override or k not in os.environ:
            os.environ[k] = v
    return parsed


def resolve_env_value(
    key: str,
    default: str = "",
    *,
    env_file: Path | None = None,
    aliases: Sequence[str] = (),
) -> str:
    """Resolve a configuration value from process env first, then `.env`, then `default`."""
    keys = (key, *aliases)
    for k in keys:
        val = os.environ.get(k, "").strip()
        if val:
            return val
    target = get_dotenv_path(env_file)
    if target is not None:
        parsed = parse_env_file(target)
        for k in keys:
            val = parsed.get(k, "").strip()
            if val:
                return val
    return default


def normalize_storage_backend(raw: str | None) -> str:
    val = (raw or "").strip().lower()
    if val in SUPPORTED_STORAGE_BACKENDS:
        return val
    return DEFAULT_STORAGE_BACKEND


def resolve_default_storage_backend(*, env_file: Path | None = None) -> str:
    raw = resolve_env_value("NAS_STORAGE_BACKEND", DEFAULT_STORAGE_BACKEND, env_file=env_file)
    return normalize_storage_backend(raw)


def is_zfs_backend(backend: str | None = None, *, env_file: Path | None = None) -> bool:
    if backend is not None:
        return normalize_storage_backend(backend) == "zfs"
    return resolve_default_storage_backend(env_file=env_file) == "zfs"


def resolve_default_zfs_pool(*, env_file: Path | None = None) -> str:
    return resolve_env_value("NAS_ZFS_POOL", DEFAULT_ZFS_POOL, env_file=env_file).strip().strip("/")


def resolve_default_zfs_parent_dataset(*, env_file: Path | None = None) -> str:
    return resolve_env_value(
        "NAS_ZFS_PARENT_DATASET", DEFAULT_ZFS_PARENT_DATASET, env_file=env_file
    ).strip().strip("/")


def resolve_zfs_dataset_prefix(
    *,
    pool: str | None = None,
    parent: str | None = None,
    env_file: Path | None = None,
) -> str:
    p = (pool if pool is not None else resolve_default_zfs_pool(env_file=env_file)).strip().strip("/")
    sub = (parent if parent is not None else resolve_default_zfs_parent_dataset(env_file=env_file)).strip().strip("/")
    if not p:
        return ""
    if sub:
        if sub == p or sub.startswith(f"{p}/"):
            return sub
        return f"{p}/{sub}"
    return p


def resolve_default_zfs_max_pool_pct(*, env_file: Path | None = None) -> float:
    raw = resolve_env_value("NAS_ZFS_MAX_POOL_PCT", str(DEFAULT_MAX_ZFS_POOL_PCT), env_file=env_file)
    try:
        val = float(raw)
        if 10.0 <= val <= 99.0:
            return val
    except ValueError:
        pass
    return DEFAULT_MAX_ZFS_POOL_PCT


def resolve_default_zfs_snap_keep(*, env_file: Path | None = None) -> int:
    raw = resolve_env_value("NAS_ZFS_SNAP_KEEP", str(DEFAULT_ZFS_SNAP_KEEP), env_file=env_file)
    try:
        val = int(raw)
        if val >= 1:
            return val
    except ValueError:
        pass
    return DEFAULT_ZFS_SNAP_KEEP


def resolve_default_zfs_arc_daytime_mb(*, env_file: Path | None = None) -> int:
    raw = resolve_env_value("NAS_ZFS_ARC_DAYTIME_MB", str(DEFAULT_ZFS_ARC_DAYTIME_MB), env_file=env_file)
    try:
        val = int(raw)
        if val >= 0:
            return val
    except ValueError:
        pass
    return DEFAULT_ZFS_ARC_DAYTIME_MB


def resolve_default_zfs_arc_vm_mb(*, env_file: Path | None = None) -> int:
    raw = resolve_env_value("NAS_ZFS_ARC_VM_MB", str(DEFAULT_ZFS_ARC_VM_MB), env_file=env_file)
    try:
        val = int(raw)
        if val >= 0:
            return val
    except ValueError:
        pass
    return DEFAULT_ZFS_ARC_VM_MB


def resolve_default_vg(*, env_file: Path | None = None) -> str:
    if resolve_default_storage_backend(env_file=env_file) == "zfs":
        prefix = resolve_zfs_dataset_prefix(env_file=env_file)
        if prefix:
            return prefix
    return resolve_env_value("NAS_VG", DEFAULT_VG, env_file=env_file)


def resolve_default_master_lv(*, env_file: Path | None = None) -> str:
    return resolve_env_value("NAS_MASTER_LV", DEFAULT_MASTER_LV, env_file=env_file)


def resolve_default_thinpool_lv(*, env_file: Path | None = None) -> str:
    return resolve_env_value("NAS_THINPOOL_LV", DEFAULT_THINPOOL_LV, env_file=env_file)


def resolve_default_clones(*, env_file: Path | None = None) -> tuple[str, ...]:
    raw = resolve_env_value(
        "NAS_CLONES",
        "",
        env_file=env_file,
        aliases=("WATCH_CLONES", "CLONES"),
    )
    if raw:
        if raw.strip().lower() == EMPTY_CLONES_SENTINEL:
            return ()
        deduped: list[str] = []
        seen: set[str] = set()
        for item in raw.split(","):
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                deduped.append(cleaned)
        if deduped:
            return tuple(deduped)
    return DEFAULT_CLONES


def resolve_default_clones_csv(*, env_file: Path | None = None) -> str:
    return ",".join(resolve_default_clones(env_file=env_file))


def resolve_default_mount_dir(*, env_file: Path | None = None) -> str:
    return resolve_env_value("NAS_MOUNT_DIR", DEFAULT_MOUNT_DIR, env_file=env_file)


def resolve_default_vm_name(*, env_file: Path | None = None) -> str:
    return resolve_env_value("NAS_VM_NAME", DEFAULT_VM_NAME, env_file=env_file)


def normalize_fco_backend(raw: str | None) -> str:
    val = (raw or "").strip().lower()
    if val in SUPPORTED_FCO_BACKENDS:
        return val
    return DEFAULT_FCO_BACKEND


def resolve_default_fco_backend(*, env_file: Path | None = None) -> str:
    raw = resolve_env_value("FCO_BACKEND", DEFAULT_FCO_BACKEND, env_file=env_file)
    return normalize_fco_backend(raw)


def resolve_default_allow_legacy_vm_update(*, env_file: Path | None = None) -> bool:
    raw = resolve_env_value("NAS_ALLOW_LEGACY_VM_UPDATE", "", env_file=env_file)
    try:
        return parse_bool_flag(raw, default=False, name="NAS_ALLOW_LEGACY_VM_UPDATE")
    except ValueError:
        return False


def resolve_default_hoyo_subdir(*, env_file: Path | None = None) -> str:
    return resolve_env_value("NAS_HOYO_SUBDIR", DEFAULT_HOYO_SUBDIR, env_file=env_file)


def resolve_default_agl_subdir(*, env_file: Path | None = None) -> str:
    raw = resolve_env_value("NAS_AGL_SUBDIR", DEFAULT_AGL_SUBDIR, env_file=env_file)
    try:
        return validate_relative_subdir(raw, label="NAS_AGL_SUBDIR")
    except ValueError:
        return DEFAULT_AGL_SUBDIR


def resolve_default_steam_subdir(*, env_file: Path | None = None) -> str:
    return resolve_env_value("NAS_STEAM_SUBDIR", DEFAULT_STEAM_SUBDIR, env_file=env_file)


def validate_relative_subdir(raw: str, *, label: str = "folder path") -> str:
    """Validate and normalize a safe relative folder path inside the master volume."""
    if not isinstance(raw, str):
        raise ValueError(f"Invalid {label}: must be a string.")
    cleaned = raw.strip().replace("\\", "/")
    if any(ch in cleaned for ch in ("\x00", "\r", "\n")):
        raise ValueError(f"Invalid {label}: control characters are not allowed.")
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise ValueError(
            f"Invalid {label} {raw!r}: must be a relative path inside the NAS game drive (e.g. '32837')."
        )
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if not parts:
        raise ValueError(f"Invalid {label}: folder path cannot be empty.")
    for part in parts:
        if part == ".." or part.startswith("-"):
            raise ValueError(
                f"Invalid {label} {raw!r}: path traversal ('..') and leading '-' are not allowed."
            )
    normalized = "/".join(parts)
    if len(normalized) > 200:
        raise ValueError(f"Invalid {label}: path is too long (max 200 characters).")
    return normalized


def resolve_default_garena_subdir(*, env_file: Path | None = None) -> str:
    raw = resolve_env_value("NAS_GARENA_SUBDIR", DEFAULT_GARENA_SUBDIR, env_file=env_file)
    try:
        return validate_relative_subdir(raw, label="NAS_GARENA_SUBDIR")
    except ValueError:
        return DEFAULT_GARENA_SUBDIR


_ENV_KEY_VALID_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_COMMENTED_ENV_RE = re.compile(r"^(\s*#\s*)(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def format_env_assignment(key: str, value: str) -> str:
    if not _ENV_KEY_VALID_RE.match(key):
        raise ValueError(f"Invalid environment variable key: {key!r}")
    if any(ch in value for ch in ("\n", "\r", "\x00")):
        raise ValueError(f"Environment value for {key} cannot contain newlines or NUL bytes.")
    if '"' in value:
        raise ValueError(f"Environment value for {key} cannot contain double quotes.")
    needs_quotes = bool(
        not value
        or value != value.strip()
        or any(ch in value for ch in (" ", "\t", "#", "'"))
    )
    return f'{key}="{value}"' if needs_quotes else f"{key}={value}"


def upsert_env_file(
    path: Path,
    updates: Mapping[str, str | None],
    *,
    default_mode: int = 0o600,
    owner_user: str | None = None,
) -> dict[str, str]:
    """
    Atomically update or remove `KEY=VALUE` entries in an `.env` / EnvironmentFile
    while preserving comments, ordering, permissions, and ownership.

    Passing `None` or `""` for a key removes any active assignment (commenting it out
    if no commented placeholder exists, or dropping duplicate active lines).
    Returns `parse_env_file(path)` after writing.
    """
    normalized_updates: dict[str, str | None] = {}
    for raw_k, raw_v in updates.items():
        k = str(raw_k).strip()
        if not _ENV_KEY_VALID_RE.match(k):
            raise ValueError(f"Invalid environment variable key: {raw_k!r}")
        if raw_v is None:
            normalized_updates[k] = None
        else:
            cleaned_v = str(raw_v).strip()
            if cleaned_v:
                format_env_assignment(k, cleaned_v)  # pre-validate
                normalized_updates[k] = cleaned_v
            else:
                normalized_updates[k] = None

    existing_lines: list[str] = []
    existing_stat: os.stat_result | None = None
    if path.is_symlink():
        raise ValueError(f"Refusing to modify symlinked environment file: {path}")
    if path.is_file():
        existing_stat = path.lstat()
        existing_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()

    if not normalized_updates and path.is_file():
        return parse_env_file(path)

    # First inspect which updated keys already appear as active (uncommented) lines
    active_keys_in_file: set[str] = set()
    commented_keys_in_file: set[str] = set()
    for raw_line in existing_lines:
        clean = raw_line.rstrip("\r")
        stripped = clean.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            cm = _COMMENTED_ENV_RE.match(clean)
            if cm:
                commented_keys_in_file.add(cm.group(2))
            continue
        am = _ENV_LINE_RE.match(stripped)
        if am:
            active_keys_in_file.add(am.group(1))

    written_keys: set[str] = set()
    out_lines: list[str] = []

    for raw_line in existing_lines:
        clean = raw_line.rstrip("\r")
        stripped = clean.strip()
        if stripped and not stripped.startswith("#"):
            am = _ENV_LINE_RE.match(stripped)
            if am and am.group(1) in normalized_updates:
                k = am.group(1)
                new_val = normalized_updates[k]
                if new_val is None:
                    if k not in commented_keys_in_file and k not in written_keys:
                        out_lines.append(f"# {clean}")
                        commented_keys_in_file.add(k)
                    written_keys.add(k)
                else:
                    if k not in written_keys:
                        out_lines.append(format_env_assignment(k, new_val))
                        written_keys.add(k)
                continue
        elif stripped.startswith("#"):
            cm = _COMMENTED_ENV_RE.match(clean)
            if cm:
                k = cm.group(2)
                if (
                    k in normalized_updates
                    and k not in active_keys_in_file
                    and k not in written_keys
                ):
                    new_val = normalized_updates[k]
                    if new_val is not None:
                        out_lines.append(format_env_assignment(k, new_val))
                        written_keys.add(k)
                        continue
                    written_keys.add(k)
        out_lines.append(clean)

    for k, new_val in normalized_updates.items():
        if k not in written_keys and new_val is not None:
            out_lines.append(format_env_assignment(k, new_val))
            written_keys.add(k)

    path.parent.mkdir(parents=True, exist_ok=True)
    target_mode = (
        stat.S_IMODE(existing_stat.st_mode)
        if existing_stat is not None
        else default_mode
    )
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fp:
            tmp_path = Path(fp.name)
            content = "\n".join(out_lines) + ("\n" if out_lines else "")
            fp.write(content)
            fp.flush()
            os.fsync(fp.fileno())
            os.fchmod(fp.fileno(), target_mode)
            if os.geteuid() == 0:
                if existing_stat is not None:
                    try:
                        os.fchown(fp.fileno(), existing_stat.st_uid, existing_stat.st_gid)
                    except OSError:
                        pass
                elif owner_user and owner_user != "root":
                    try:
                        pw = pwd.getpwnam(owner_user)
                        os.fchown(fp.fileno(), pw.pw_uid, pw.pw_gid)
                    except (KeyError, OSError):
                        pass
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    return parse_env_file(path)


def resolve_default_run_as(
    preferred: str = DEFAULT_RUN_AS,
    *,
    env_file: Path | None = None,
) -> str:
    """Resolve non-root user for HoYo/Steam/Incus (.env / NAS_RUN_AS_USER -> sudo user -> dir owner)."""
    env_user = resolve_env_value(
        "NAS_RUN_AS_USER",
        "",
        env_file=env_file,
        aliases=("RUN_AS_USER",),
    )
    if env_user:
        return env_user
    for candidate in (preferred, os.environ.get("SUDO_USER", "").strip()):
        if not candidate or candidate == "root":
            continue
        try:
            pwd.getpwnam(candidate)
            return candidate
        except KeyError:
            pass
    try:
        owner_uid = SCRIPT_DIR.stat().st_uid
        return pwd.getpwuid(owner_uid).pw_name
    except (OSError, KeyError):
        return "root"


_SENSITIVE_ENV_KEY_TOKENS = ("PASSWORD", "SECRET", "TOKEN", "PASSWD")


_USER_ENV_PASSTHROUGH_KEYS: tuple[str, ...] = (
    "TERM",
    "COLORTERM",
    "HOYO_THREADS",
    "SOPHON_TOOLS_BIN",
    "SOPHON_TOOLS_DOWNLOAD_CMD",
    "SOPHON_TOOLS_UPDATE_CMD",
    "SOPHON_TOOLS_PREDOWNLOAD_CMD",
    "AGL_NAS_RUNNER_BIN",
    "AGL_REGISTRY_URL",
    "DOTNET_GCHeapHardLimit",
    "DOTNET_gcServer",
    "DOTNET_GCConserveMemory",
    "MALLOC_ARENA_MAX",
    "FCO_BACKEND",
    "FCO_WINE_RUNTIME",
    "FCO_WINE_PREFIX",
    "FCO_PROTON_DIR",
    "FCO_UMU_BIN",
    "FCO_WINE_BIN",
    "FCO_WINESERVER_BIN",
    "FCO_GARENA_REGION",
    "FCO_WINE_DISPLAY",
    "FCO_WINE_VNC_PORT",
    "FCO_WINE_NOVNC_PORT",
    "FCO_WINE_VNC_BIND",
    "FCO_WINE_RECORD_VIDEO",
    "FCO_WINE_VIDEO_KEEP",
    "FCO_WINE_LIVE_FRAME",
    "FCO_WINE_SESSION_FILE",
    "FCO_WINE_STATUS_LOG",
    "SOPHON_DOWNLOADER_BIN",
)


def build_user_command(
    cmd: list[str],
    run_as_user: str,
    extra_env: dict[str, str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """
    Wrap `cmd` to execute as `run_as_user` with clean HOME/USER/PATH and full
    supplementary groups (such as `incus-admin`) when currently running as root.
    Sensitive environment variables (passwords, secrets, tokens) are passed via
    `runuser -w` + process environment rather than CLI argv so they never appear
    in `/proc/<pid>/cmdline`.
    """
    base_env = build_base_env()
    if os.geteuid() == 0 and run_as_user and run_as_user != "root":
        _uid, _gid, home_dir = lookup_user_info(run_as_user)
        env_pairs = [
            f"HOME={home_dir}",
            f"USER={run_as_user}",
            f"LOGNAME={run_as_user}",
            f"PATH={base_env['PATH']}",
        ]
        extra_keys = set(extra_env.keys()) if extra_env else set()
        for passthrough in _USER_ENV_PASSTHROUGH_KEYS:
            if passthrough in extra_keys:
                continue
            val = os.environ.get(passthrough)
            if val:
                env_pairs.append(f"{passthrough}={val}")
        secret_keys: list[str] = []
        if extra_env:
            for k, v in extra_env.items():
                upper_k = str(k).upper()
                if any(tok in upper_k for tok in _SENSITIVE_ENV_KEY_TOKENS):
                    base_env[k] = v
                    secret_keys.append(k)
                else:
                    env_pairs.append(f"{k}={v}")
        runuser_args = ["runuser"]
        if secret_keys:
            runuser_args.extend(["-w", ",".join(sorted(secret_keys))])
        wrapped = [*runuser_args, "-u", run_as_user, "--", "env", *env_pairs, *cmd]
        return wrapped, base_env

    if extra_env:
        base_env.update(extra_env)
    return cmd, base_env


def run_capture(
    cmd: list[str],
    env: dict[str, str] | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=env if env is not None else build_base_env(),
        timeout=timeout,
        check=False,
    )


def _signal_process_group_or_proc(proc: subprocess.Popen[Any], sig: int) -> None:
    """Signal a subprocess's whole session/process group, falling back to the leader."""
    pid = getattr(proc, "pid", 0) or 0
    if pid > 1:
        try:
            os.killpg(pid, sig)
            return
        except OSError:
            pass
    try:
        if sig == signal.SIGKILL:
            proc.kill()
        else:
            proc.terminate()
    except OSError:
        pass


def _terminate_streaming_process(proc: subprocess.Popen[Any], grace_sec: float) -> bool:
    """Stop `proc` and all descendants; return True if SIGKILL escalation was needed."""
    killed = False
    was_running = proc.poll() is None
    _signal_process_group_or_proc(proc, signal.SIGTERM)
    if was_running:
        try:
            proc.wait(timeout=grace_sec)
        except (subprocess.TimeoutExpired, OSError):
            killed = True
            _signal_process_group_or_proc(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass
    # Sweep descendants even if the group leader already exited (e.g. runuser
    # exits while the game updater/downloader it launched keeps writing to the
    # mounted master volume).
    if not killed:
        _signal_process_group_or_proc(proc, signal.SIGKILL)
    return killed


def run_streaming(
    cmd: list[str],
    logger: RunLogger,
    prefix: str = "",
    env: dict[str, str] | None = None,
    line_callback: Callable[[str], None] | None = None,
    term_grace_sec: float = 10.0,
    termination_info: dict[str, Any] | None = None,
) -> int:
    """Run subprocess while streaming combined stdout/stderr lines to logger."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env if env is not None else build_base_env(),
        start_new_session=True,
    )
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            text = line.rstrip("\r\n")
            formatted = f"{prefix} {text}" if prefix else text
            logger.log(formatted)
            if line_callback is not None:
                try:
                    line_callback(formatted)
                except Exception:
                    pass
        return proc.wait()
    except BaseException:
        killed = _terminate_streaming_process(proc, term_grace_sec)
        if termination_info is not None:
            termination_info["killed"] = killed
            termination_info["returncode"] = proc.returncode
        raise
    finally:
        proc.stdout.close()


# ---------------------------------------------------------------------------
# Incus & LVM Inspection Helpers
# ---------------------------------------------------------------------------


VM_QUIESCENT_STATES = frozenset({"STOPPED", "NOT_FOUND", "NOT_INSTALLED", "NOT_CONFIGURED"})
VM_ABSENT_STATES = frozenset({"NOT_FOUND", "NOT_INSTALLED", "NOT_CONFIGURED"})


def is_vm_quiescent_state(vm_state: str) -> bool:
    """Return True when the updater VM is STOPPED or not yet installed/created."""
    return str(vm_state or "").strip().upper() in VM_QUIESCENT_STATES


def get_incus_vm_state(vm_name: str, run_as_user: str) -> str:
    """Return Incus instance state ('STOPPED', 'RUNNING', 'NOT_FOUND', 'NOT_INSTALLED', 'NOT_CONFIGURED', or 'UNKNOWN')."""
    cleaned_vm = (vm_name or "").strip()
    if not cleaned_vm or cleaned_vm.lower() in {"none", "disabled", "-"}:
        return "NOT_CONFIGURED"
    search_path = build_base_env().get("PATH", ENRICHED_PATH)
    if not shutil.which("incus", path=search_path):
        return "NOT_INSTALLED"
    cmd, env = build_user_command(
        ["incus", "list", f"^{cleaned_vm}$", "--format", "csv", "--columns", "s"],
        run_as_user=run_as_user,
    )
    try:
        res = run_capture(cmd, env=env, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return "UNKNOWN"
    if res.returncode != 0:
        return "UNKNOWN"
    first = next((ln.strip() for ln in res.stdout.splitlines() if ln.strip()), "")
    return first or "NOT_FOUND"


def _parse_optional_float(raw: str) -> float | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _parse_optional_int(raw: str) -> int | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError:
        return None


def _parse_lv_info_lines(stdout: str) -> dict[tuple[str, str], LvInfo]:
    """Parse `lvs --noheadings --nosuffix --separator '|'` lines keyed by `(vg, lv)`."""
    parsed: dict[tuple[str, str], LvInfo] = {}
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 7:
            continue
        info = LvInfo(
            lv=parts[0],
            vg=parts[1],
            attr=parts[2],
            origin=parts[3],
            pool_lv=parts[4],
            data_percent=_parse_optional_float(parts[5]),
            metadata_percent=_parse_optional_float(parts[6]),
            lv_uuid=parts[7] if len(parts) >= 8 else "",
            thin_id=_parse_optional_int(parts[8]) if len(parts) >= 9 else None,
        )
        parsed[(info.vg, info.lv)] = info
    return parsed


def get_lv_info(vg: str, lv: str, *, backend: str | None = None) -> LvInfo | None:
    """Query LVM LV or ZFS ZVOL metadata for `<vg>/<lv>`, returning None if not found."""
    if is_zfs_backend(backend):
        import zfs_backend as zb

        return zb.get_zvol_as_lv_info(vg, lv)

    res = run_capture(
        [
            "lvs",
            "--noheadings",
            "--nosuffix",
            "--separator",
            "|",
            "-o",
            "lv_name,vg_name,lv_attr,origin,pool_lv,data_percent,metadata_percent,lv_uuid,thin_id",
            f"{vg}/{lv}",
        ],
        timeout=30,
    )
    if res.returncode != 0:
        return None
    parsed = _parse_lv_info_lines(res.stdout)
    return parsed.get((vg, lv)) or next(iter(parsed.values()), None)


_DEFAULT_GET_LV_INFO = get_lv_info


def query_lv_info(
    vg: str,
    lv: str,
    *,
    backend: str | None = None,
) -> LvInfo | None:
    """Backend-aware wrapper around `get_lv_info` compatible with 2-arg test mocks."""
    if backend is None or (get_lv_info is not _DEFAULT_GET_LV_INFO and not is_zfs_backend(backend)):
        return get_lv_info(vg, lv)
    return get_lv_info(vg, lv, backend=backend)


def get_lvs_info(
    vg: str,
    lvs: Sequence[str],
    *,
    backend: str | None = None,
) -> dict[str, LvInfo | None]:
    """
    Query LVM LV or ZFS ZVOL metadata for multiple volumes in a single batch call to
    minimize subprocess and VG-lock overhead on HDD-backed storage pools.

    Transparently falls back to `get_lv_info(vg, lv)` if `get_lv_info` is patched
    (e.g. in unit tests) or if a requested LV is missing so `lvs` exits non-zero.
    """
    unique_lvs = list(dict.fromkeys(lv for lv in lvs if lv))
    if not unique_lvs:
        return {}
    if get_lv_info is not _DEFAULT_GET_LV_INFO or len(unique_lvs) == 1:
        return {lv: query_lv_info(vg, lv, backend=backend) for lv in unique_lvs}

    if is_zfs_backend(backend):
        import zfs_backend as zb

        found = zb.get_zvols_as_lvs_info(vg, unique_lvs)
        return {lv: found.get(lv) for lv in unique_lvs}

    res = run_capture(
        [
            "lvs",
            "--noheadings",
            "--nosuffix",
            "--separator",
            "|",
            "-o",
            "lv_name,vg_name,lv_attr,origin,pool_lv,data_percent,metadata_percent,lv_uuid,thin_id",
            *(f"{vg}/{lv}" for lv in unique_lvs),
        ],
        timeout=30,
    )
    parsed = _parse_lv_info_lines(res.stdout) if res.stdout else {}
    if res.returncode == 0 or parsed:
        return {lv: parsed.get((vg, lv)) for lv in unique_lvs}
    return {lv: get_lv_info(vg, lv) for lv in unique_lvs}


def _parse_thin_delta_stream(stream: Any) -> int | None:
    """Stream-parse `thin_delta` XML output in O(1) memory via `ET.iterparse`."""
    import xml.etree.ElementTree as ET

    diff_depth = 0
    saw_diff = False
    changed = 0
    root_el = None
    diff_el = None
    try:
        for event, elem in ET.iterparse(stream, events=("start", "end")):
            if event == "start":
                if root_el is None:
                    root_el = elem
                if elem.tag == "diff":
                    diff_depth += 1
                    saw_diff = True
                    diff_el = elem
            else:
                if elem.tag == "diff":
                    diff_depth = max(0, diff_depth - 1)
                    elem.clear()
                    diff_el = None
                    if root_el is not None and elem is not root_el:
                        root_el.clear()
                elif diff_depth > 0:
                    if elem.tag in {"different", "left_only", "right_only"}:
                        raw_len = elem.attrib.get("length", "0")
                        try:
                            changed += max(0, int(raw_len))
                        except ValueError:
                            return None
                    elem.clear()
                    if diff_el is not None and elem is not diff_el:
                        diff_el.clear()
                else:
                    elem.clear()
                    if root_el is not None and elem is not root_el:
                        root_el.clear()
    except ET.ParseError:
        return None
    if not saw_diff:
        return None
    return changed


def parse_thin_delta_changed_blocks(xml_text: str) -> int | None:
    """Count total differing/unique thin chunks reported by `thin_delta` XML output."""
    if not xml_text or not xml_text.strip():
        return None
    return _parse_thin_delta_stream(io.StringIO(xml_text))


def query_thin_delta_changed_blocks(
    vg: str,
    thinpool_lv: str,
    snap1_thin_id: int | None,
    snap2_thin_id: int | None,
) -> int | None:
    """
    Query exact changed thin-pool chunk count between two thin volumes via
    `thin_delta` + live metadata snapshot, streaming XML in O(1) memory.

    Returns an integer count (`0` means provably zero block differences), or
    `None` whenever `thin_delta`/`dmsetup` is unavailable, lacks privileges, or
    fails so callers can fall back safely to filesystem scanning.
    """
    if snap1_thin_id is None or snap2_thin_id is None:
        return None
    if snap1_thin_id == snap2_thin_id:
        return 0
    if not shutil.which("thin_delta") or not shutil.which("dmsetup"):
        return None

    vg_esc = vg.replace("-", "--")
    pool_esc = thinpool_lv.replace("-", "--")
    tpool_dev = f"/dev/mapper/{vg_esc}-{pool_esc}-tpool"
    tmeta_dev = f"/dev/mapper/{vg_esc}-{pool_esc}_tmeta"
    if not (os.path.exists(tpool_dev) and os.path.exists(tmeta_dev)):
        return None

    reserved = False
    try:
        res_reserve = run_capture(
            ["dmsetup", "message", tpool_dev, "0", "reserve_metadata_snap"],
            timeout=15,
        )
        if res_reserve.returncode != 0:
            return None
        reserved = True
        cmd = [
            "thin_delta",
            "-m",
            f"--snap1={int(snap1_thin_id)}",
            f"--snap2={int(snap2_thin_id)}",
            tmeta_dev,
        ]
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        timed_out = False

        def _kill_on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            try:
                proc.kill()
            except OSError:
                pass

        timer = threading.Timer(30.0, _kill_on_timeout)
        timer.daemon = True
        timer.start()
        try:
            assert proc.stdout is not None
            changed = _parse_thin_delta_stream(proc.stdout)
        finally:
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except OSError:
                pass
            try:
                rc = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except OSError:
                    pass
                rc = -1
            timer.cancel()
        if timed_out or rc != 0:
            return None
        return changed
    except Exception:
        return None
    finally:
        if reserved:
            try:
                run_capture(
                    ["dmsetup", "message", tpool_dev, "0", "release_metadata_snap"],
                    timeout=15,
                )
            except Exception:
                pass


def lv_mapper_path(vg: str, lv: str) -> str:
    """Return the /dev/mapper/<vg>-<lv> path with LVM hyphen escaping."""
    return f"/dev/mapper/{vg.replace('-', '--')}-{lv.replace('-', '--')}"


def volume_dev_path(vg: str, lv: str, *, backend: str | None = None) -> str:
    """Return the canonical block device path for an LVM LV or ZFS ZVOL."""
    if is_zfs_backend(backend):
        return f"/dev/zvol/{vg}/{lv}"
    return f"/dev/{vg}/{lv}"


def canonical_dev_identities(dev_path: str) -> set[str]:
    """Return literal and realpath variants for matching a block device reliably."""
    ids = {dev_path}
    try:
        ids.add(os.path.realpath(dev_path))
    except OSError:
        pass
    return ids


def clone_dev_identities(vg: str, lv: str, *, backend: str | None = None) -> set[str]:
    """Return all path aliases for an LVM LV or ZFS ZVOL (including resolved /dev/dm-N or /dev/zdN)."""
    ids: set[str] = set()
    if is_zfs_backend(backend):
        ids.update(canonical_dev_identities(f"/dev/zvol/{vg}/{lv}"))
        return ids
    for p in (f"/dev/{vg}/{lv}", lv_mapper_path(vg, lv)):
        ids.update(canonical_dev_identities(p))
    return ids


def is_mountpoint(path: Path) -> bool:
    res = run_capture(["mountpoint", "-q", str(path)], timeout=15)
    return res.returncode == 0


def find_mounted_children(dev_path: str) -> list[tuple[str, str]]:
    """Return list of (block_name, mountpoint) currently mounted on dev_path or its children."""
    mounted: list[tuple[str, str]] = []
    res = run_capture(["lsblk", "-nrpo", "NAME,MOUNTPOINT", dev_path], timeout=15)
    if res.returncode == 0:
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[1].strip():
                mounted.append((parts[0].strip(), parts[1].strip()))
    return mounted


def find_sysfs_dm_holders(
    dev_path: str,
    sys_block_root: Path = Path("/sys/block"),
) -> list[tuple[str, str]]:
    """Return [(dm_name, kernel_name)] for block devices holding `dev_path` in sysfs."""
    try:
        real_name = Path(os.path.realpath(dev_path)).name
    except OSError:
        real_name = Path(dev_path).name
    holders_dir = sys_block_root / real_name / "holders"
    if not holders_dir.is_dir():
        return []
    found: list[tuple[str, str]] = []
    try:
        entries = sorted(holders_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for entry in entries:
        kernel_name = entry.name
        dm_name = read_text_safe(sys_block_root / kernel_name / "dm" / "name") or kernel_name
        found.append((dm_name, kernel_name))
    return found


def find_loop_holders(
    vg: str,
    lv: str,
    sys_block_root: Path = Path("/sys/block"),
    backend: str | None = None,
) -> list[tuple[str, str]]:
    """Return [(/dev/loopN, backing_file)] for loop devices backed by `<vg>/<lv>`."""
    target_ids = (
        clone_dev_identities(vg, lv)
        if backend is None
        else clone_dev_identities(vg, lv, backend=backend)
    )
    found: list[tuple[str, str]] = []
    seen_loops: set[str] = set()

    if sys_block_root.is_dir():
        try:
            loop_dirs = sorted(sys_block_root.glob("loop*"), key=lambda p: p.name)
        except OSError:
            loop_dirs = []
        for loop_dir in loop_dirs:
            backing = read_text_safe(loop_dir / "loop" / "backing_file")
            if not backing:
                continue
            clean_backing = backing[:-10] if backing.endswith(" (deleted)") else backing
            if target_ids & canonical_dev_identities(clean_backing):
                loop_dev = f"/dev/{loop_dir.name}"
                seen_loops.add(loop_dev)
                found.append((loop_dev, backing))

    if not found and sys_block_root == Path("/sys/block") and shutil.which("losetup"):
        res = run_capture(["losetup", "-O", "NAME,BACK-FILE", "-n"], timeout=15)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) < 2:
                    continue
                loop_dev, backing = parts[0].strip(), parts[1].strip()
                if loop_dev in seen_loops:
                    continue
                clean_backing = backing[:-10] if backing.endswith(" (deleted)") else backing
                if target_ids & canonical_dev_identities(clean_backing):
                    seen_loops.add(loop_dev)
                    found.append((loop_dev, backing))

    return found


def find_process_holders(
    dev_paths: list[str],
    proc_root: Path = Path("/proc"),
) -> list[tuple[int, str, str]]:
    """Return [(pid, comm, fd_target)] for userspace processes holding any of `dev_paths` open."""
    if not proc_root.is_dir():
        return []
    target_paths: set[str] = set()
    target_rdevs: set[int] = set()
    for p in dev_paths:
        target_paths.update(canonical_dev_identities(p))
        try:
            st = os.stat(p)
            if stat.S_ISBLK(st.st_mode):
                target_rdevs.add(st.st_rdev)
        except OSError:
            pass

    if not target_paths and not target_rdevs:
        return []

    my_pid = os.getpid()
    found: list[tuple[int, str, str]] = []
    try:
        proc_it = os.scandir(proc_root)
    except OSError:
        return []

    with proc_it:
        for proc_entry in proc_it:
            if not proc_entry.name.isdigit():
                continue
            pid = int(proc_entry.name)
            if pid == my_pid:
                continue
            fd_dir = os.path.join(proc_entry.path, "fd")
            try:
                fd_it = os.scandir(fd_dir)
            except OSError:
                continue
            with fd_it:
                for fd_entry in fd_it:
                    try:
                        link = os.readlink(fd_entry.path)
                    except OSError:
                        continue
                    clean_link = link[:-10] if link.endswith(" (deleted)") else link
                    matched = clean_link in target_paths
                    if not matched and target_rdevs and clean_link.startswith(("/dev/", "/run/", "/var/", "/tmp/")):
                        try:
                            fd_st = os.stat(fd_entry.path)
                            matched = stat.S_ISBLK(fd_st.st_mode) and fd_st.st_rdev in target_rdevs
                        except OSError:
                            matched = False
                    if matched:
                        comm = read_text_safe(Path(proc_entry.path) / "comm") or "unknown"
                        found.append((pid, comm, link))
                        break

    found.sort(key=lambda item: item[0])
    return found


def udev_settle() -> None:
    if shutil.which("udevadm"):
        run_capture(["udevadm", "settle"], timeout=30)


def check_thinpool_headroom(cfg: Any, logger: RunLogger) -> LvInfo | None:
    """Log LVM thin pool or ZFS pool utilization and raise SafetyAbortError if dangerously full."""
    cfg_backend = getattr(cfg, "storage_backend", None)
    if is_zfs_backend(cfg_backend):
        import zfs_backend as zb

        info = zb.query_pool_headroom(cfg.vg)
        if info is None:
            logger.log(f"[WARN] ZFS pool for '{cfg.vg}' not found via zpool.")
            return None
        pname = info["name"]
        cap = float(info["cap_percent"])
        health = str(info["health"]).upper()
        alloc_gib = info["alloc_bytes"] / (1024 ** 3)
        free_gib = info["free_bytes"] / (1024 ** 3)
        max_pct = getattr(cfg, "max_zfs_pool_pct", None)
        if max_pct is None:
            max_pct = resolve_default_zfs_max_pool_pct()
        logger.log(
            f"[ZFS] Pool {pname}: Cap={cap:.1f}% (Alloc={alloc_gib:.1f} GiB, Free={free_gib:.1f} GiB, Health={health})"
        )
        if health in {"FAULTED", "UNAVAIL", "SUSPENDED", "REMOVED"}:
            raise SafetyAbortError(
                f"ZFS pool '{pname}' health is {health}. Aborting write/refresh operations."
            )
        if health == "DEGRADED":
            logger.log(f"[WARN] ZFS pool '{pname}' is DEGRADED; check `zpool status {pname}`.")
        if cap >= float(max_pct):
            raise SafetyAbortError(
                f"ZFS pool '{pname}' capacity is {cap:.1f}% (>= {float(max_pct):.1f}% limit). "
                "Aborting to prevent ZFS CoW fragmentation and pool exhaustion."
            )
        return LvInfo(
            vg=cfg.vg,
            lv=pname,
            attr="Vwi-a-z---",
            pool_lv=pname,
            data_percent=cap,
            metadata_percent=None,
            backend="zfs",
        )

    pool = get_lv_info(cfg.vg, cfg.thinpool_lv)
    if pool is None:
        logger.log(f"[WARN] Thin pool {cfg.vg}/{cfg.thinpool_lv} not found via lvs.")
        return None
    data_s = f"{pool.data_percent:.2f}%" if pool.data_percent is not None else "N/A"
    meta_s = f"{pool.metadata_percent:.2f}%" if pool.metadata_percent is not None else "N/A"
    logger.log(
        f"[LVM] Thin pool {cfg.vg}/{cfg.thinpool_lv}: Data%={data_s}, Meta%={meta_s}"
    )
    if pool.data_percent is not None and pool.data_percent >= cfg.max_pool_data_pct:
        raise SafetyAbortError(
            f"Thin pool {cfg.vg}/{cfg.thinpool_lv} Data% is {pool.data_percent:.2f}% "
            f"(>= {cfg.max_pool_data_pct:.1f}% limit). Aborting to avoid thin-pool exhaustion."
        )
    if pool.metadata_percent is not None and pool.metadata_percent >= cfg.max_pool_meta_pct:
        raise SafetyAbortError(
            f"Thin pool {cfg.vg}/{cfg.thinpool_lv} Meta% is {pool.metadata_percent:.2f}% "
            f"(>= {cfg.max_pool_meta_pct:.1f}% limit). Aborting to avoid metadata exhaustion."
        )
    return pool


# ---------------------------------------------------------------------------
# Config & Schedule Time Parsing / Rendering Helpers
# ---------------------------------------------------------------------------


def parse_bool_flag(
    raw: str | None,
    *,
    default: bool = True,
    name: str = "value",
) -> bool:
    """Parse an environment boolean switch such as true/false, yes/no, on/off, or 1/0."""
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on", "enable", "enabled"}:
        return True
    if normalized in {"0", "false", "no", "off", "disable", "disabled"}:
        return False
    raise ValueError(
        f"Invalid boolean value for {name}: {raw!r} "
        "(expected true/false, yes/no, on/off, or 1/0)."
    )


def parse_env_float(
    env_names: tuple[str, ...],
    default: float,
    env: Mapping[str, str] | None = None,
) -> float:
    """Return the first non-empty float value from `env_names`, or `default`."""
    source_env = os.environ if env is None else env
    for name in env_names:
        raw = source_env.get(name)
        if raw is None or not raw.strip():
            continue
        try:
            val = float(raw.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid numeric value for {name}: {raw!r}") from exc
        if not math.isfinite(val):
            raise ValueError(f"Invalid numeric value for {name}: {raw!r}")
        return val
    return default


_TIME_12H_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*([aApP][mM])$")
_TIME_24H_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?$")


def _parse_single_time(token: str) -> str:
    cleaned = token.strip()
    if not cleaned:
        raise ValueError("Empty time entry in schedule list.")

    m12 = _TIME_12H_RE.match(cleaned)
    if m12:
        hour = int(m12.group(1))
        minute = int(m12.group(2) or "0")
        ampm = m12.group(3).lower()
        if hour < 1 or hour > 12:
            raise ValueError(
                f"Invalid 12-hour time {token!r}: hour must be between 1 and 12."
            )
        if minute < 0 or minute > 59:
            raise ValueError(
                f"Invalid time {token!r}: minute must be between 00 and 59."
            )
        if ampm == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
        return f"{hour:02d}:{minute:02d}"

    m24 = _TIME_24H_RE.match(cleaned)
    if m24:
        hour = int(m24.group(1))
        minute = int(m24.group(2) or "0")
        if hour < 0 or hour > 23:
            raise ValueError(
                f"Invalid 24-hour time {token!r}: hour must be between 0 and 23."
            )
        if minute < 0 or minute > 59:
            raise ValueError(
                f"Invalid time {token!r}: minute must be between 00 and 59."
            )
        return f"{hour:02d}:{minute:02d}"

    raise ValueError(
        f"Invalid schedule time {token!r} (expected e.g. '04:00', '4', '4AM', or '6:30 PM')."
    )


def parse_schedule_times(raw: str) -> tuple[str, ...]:
    """
    Parse a comma-separated list of local update times into sorted, unique `HH:MM` strings.

    Accepts 24-hour (`04:00`, `4`, `6:30`, `23:59`) and 12-hour AM/PM (`4AM`, `6:30pm`,
    `12am`, `12pm`) tokens. Rejects empty strings or empty intermediate tokens such as
    `"04:00,,06:00"`.
    """
    if not isinstance(raw, str):
        raise ValueError("Schedule times must be a string.")
    parts = [p.strip() for p in raw.split(",")]
    while parts and parts[-1] == "":
        parts.pop()
    if not parts or any(p == "" for p in parts):
        raise ValueError(
            f"Invalid schedule times {raw!r}: expected comma-separated times like '04:00,06:00,08:00'."
        )
    parsed = {_parse_single_time(p) for p in parts}
    return tuple(sorted(parsed))


def _group_times_by_minute(times: Sequence[str]) -> list[tuple[str, list[str]]]:
    if not times:
        raise ValueError("At least one schedule time is required.")
    normalized = sorted({_parse_single_time(t) for t in times})
    by_min: dict[str, list[str]] = {}
    for item in normalized:
        hh, mm = item.split(":")
        by_min.setdefault(mm, []).append(hh)
    return sorted(by_min.items(), key=lambda kv: (int(kv[0]), kv[1]))


def format_systemd_on_calendar(times: Sequence[str]) -> list[str]:
    """Format `HH:MM` schedule times into grouped systemd `OnCalendar=` expressions."""
    groups = _group_times_by_minute(times)
    return [f"*-*-* {','.join(hours)}:{mm}:00" for mm, hours in groups]


def format_cron_schedules(times: Sequence[str]) -> list[str]:
    """Format `HH:MM` schedule times into grouped 5-field cron schedule expressions."""
    groups = _group_times_by_minute(times)
    return [f"{int(mm)} {','.join(str(int(h)) for h in hours)} * * *" for mm, hours in groups]


_INTERVAL_RE = re.compile(r"^(\d+)\s*(m|min|mins|minute|minutes|h|hr|hrs|hour|hours)?$", re.IGNORECASE)


def _format_allowed_intervals_msg() -> str:
    return ", ".join(str(v) for v in ALLOWED_UPDATE_INTERVALS_MIN)


def parse_interval_minutes(raw: str | int) -> int:
    """
    Parse an update interval (e.g. `10`, `"10m"`, `"10min"`, `"1h"`, `"24h"`)
    into an integer number of minutes from `ALLOWED_UPDATE_INTERVALS_MIN`.
    """
    if isinstance(raw, bool):
        raise ValueError(
            f"Invalid update interval {raw!r}. Allowed values (minutes): {_format_allowed_intervals_msg()}."
        )
    if isinstance(raw, int):
        minutes = raw
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise ValueError(
                f"Invalid update interval {raw!r}. Allowed values (minutes): {_format_allowed_intervals_msg()}."
            )
        m = _INTERVAL_RE.match(cleaned)
        if not m:
            raise ValueError(
                f"Invalid update interval {raw!r}. Expected minutes or hours like '10', '10m', '1h'. "
                f"Allowed values (minutes): {_format_allowed_intervals_msg()}."
            )
        num = int(m.group(1))
        unit = (m.group(2) or "m").lower()
        minutes = num * 60 if unit.startswith("h") else num
    else:
        raise ValueError(
            f"Invalid update interval {raw!r}. Allowed values (minutes): {_format_allowed_intervals_msg()}."
        )

    if minutes not in ALLOWED_UPDATE_INTERVALS_MIN:
        raise ValueError(
            f"Unsupported update interval {minutes} minute(s). "
            f"Allowed values (minutes): {_format_allowed_intervals_msg()}."
        )
    return minutes


def format_systemd_interval_calendar(minutes: int) -> str:
    """Format an allowed interval in minutes into a systemd `OnCalendar=` expression."""
    mins = parse_interval_minutes(minutes)
    if mins < 60:
        return f"*-*-* *:00/{mins:02d}:00"
    if mins == 1440:
        return "*-*-* 00:00:00"
    hours = mins // 60
    return f"*-*-* 00/{hours:02d}:00:00"


def format_cron_interval(minutes: int) -> str:
    """Format an allowed interval in minutes into a 5-field cron schedule expression."""
    mins = parse_interval_minutes(minutes)
    if mins < 60:
        return f"*/{mins} * * * *"
    if mins == 1440:
        return "0 0 * * *"
    hours = mins // 60
    return f"0 */{hours} * * *"


def parse_garena_schedule_mode(raw: str | None) -> str:
    """Normalize Garena schedule mode into `'interval'` or `'daily'`."""
    val = (raw or "").strip().lower()
    if not val:
        return DEFAULT_GARENA_SCHEDULE_MODE
    if val in ("interval", "every", "minutes", "periodic"):
        return "interval"
    if val in ("daily", "times", "time", "clock"):
        return "daily"
    raise ValueError(
        f"Invalid Garena schedule mode {raw!r} (expected 'interval' or 'daily')."
    )


def parse_custom_interval_minutes(raw: str | int) -> int:
    """Parse any user-defined positive interval (1..10080 min, e.g. '25', '45m', '2h')."""
    if isinstance(raw, bool):
        raise ValueError(
            f"Invalid interval {raw!r}. Enter a positive number of minutes ({MIN_CUSTOM_INTERVAL_MIN}..{MAX_CUSTOM_INTERVAL_MIN})."
        )
    if isinstance(raw, int):
        minutes = raw
    elif isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise ValueError(
                f"Invalid interval {raw!r}. Enter a positive number of minutes ({MIN_CUSTOM_INTERVAL_MIN}..{MAX_CUSTOM_INTERVAL_MIN})."
            )
        m = _INTERVAL_RE.match(cleaned)
        if not m:
            raise ValueError(
                f"Invalid interval {raw!r}. Expected minutes or hours like '15', '45m', or '2h'."
            )
        num = int(m.group(1))
        unit = (m.group(2) or "m").lower()
        minutes = num * 60 if unit.startswith("h") else num
    else:
        raise ValueError(
            f"Invalid interval {raw!r}. Enter a positive number of minutes ({MIN_CUSTOM_INTERVAL_MIN}..{MAX_CUSTOM_INTERVAL_MIN})."
        )

    if minutes < MIN_CUSTOM_INTERVAL_MIN or minutes > MAX_CUSTOM_INTERVAL_MIN:
        raise ValueError(
            f"Interval {minutes} minute(s) out of range "
            f"(allowed: {MIN_CUSTOM_INTERVAL_MIN}..{MAX_CUSTOM_INTERVAL_MIN} minutes)."
        )
    return minutes


def format_systemd_custom_interval_lines(minutes: int) -> list[str]:
    """Return systemd `[Timer]` schedule directives for any user-defined interval in minutes."""
    mins = parse_custom_interval_minutes(minutes)
    if mins in ALLOWED_UPDATE_INTERVALS_MIN:
        return [f"OnCalendar={format_systemd_interval_calendar(mins)}"]
    return ["OnBootSec=2min", f"OnUnitActiveSec={mins}min"]


def format_cron_custom_interval(minutes: int) -> str:
    """Format a user-defined interval in minutes into a 5-field cron expression (best-effort)."""
    mins = parse_custom_interval_minutes(minutes)
    if mins in ALLOWED_UPDATE_INTERVALS_MIN:
        return format_cron_interval(mins)
    if mins < 60:
        return f"*/{mins} * * * *"
    if mins % 1440 == 0:
        days = max(1, mins // 1440)
        return "0 0 * * *" if days == 1 else f"0 0 */{days} * *"
    hours = max(1, min(23, round(mins / 60)))
    return f"0 */{hours} * * *"


def _build_cli_parser():
    import argparse

    parser = argparse.ArgumentParser(
        description="Validate and render NAS updater schedule times."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--normalize-times",
        metavar="TIMES",
        help="Validate and print comma-separated HH:MM local times",
    )
    group.add_argument(
        "--systemd-calendar",
        metavar="TIMES",
        help="Print systemd OnCalendar expressions (one per line)",
    )
    group.add_argument(
        "--cron-schedules",
        metavar="TIMES",
        help="Print 5-field cron schedule expressions (one per line)",
    )
    group.add_argument(
        "--normalize-interval",
        metavar="INTERVAL",
        help="Validate and print interval in integer minutes",
    )
    group.add_argument(
        "--systemd-interval-calendar",
        metavar="INTERVAL",
        help="Print systemd OnCalendar expression for an interval",
    )
    group.add_argument(
        "--cron-interval",
        metavar="INTERVAL",
        help="Print 5-field cron expression for an interval",
    )
    group.add_argument(
        "--normalize-custom-interval",
        metavar="INTERVAL",
        help="Validate and print any user-defined interval (1..10080 minutes)",
    )
    group.add_argument(
        "--systemd-custom-interval",
        metavar="INTERVAL",
        help="Print systemd [Timer] directive lines for a user-defined interval",
    )
    group.add_argument(
        "--cron-custom-interval",
        metavar="INTERVAL",
        help="Print 5-field cron expression for a user-defined interval",
    )
    group.add_argument(
        "--normalize-garena-mode",
        metavar="MODE",
        help="Validate and print Garena schedule mode ('interval' or 'daily')",
    )
    group.add_argument(
        "--default-run-as",
        action="store_true",
        help="Print resolved non-root user (from NAS_RUN_AS_USER / .env / auto-detection)",
    )
    group.add_argument(
        "--get-env",
        metavar="KEY",
        help="Print configuration value from environment or .env (empty if unset)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    try:
        if args.normalize_times is not None:
            print(",".join(parse_schedule_times(args.normalize_times)))
        elif args.systemd_calendar is not None:
            times = parse_schedule_times(args.systemd_calendar)
            for expr in format_systemd_on_calendar(times):
                print(expr)
        elif args.cron_schedules is not None:
            times = parse_schedule_times(args.cron_schedules)
            for expr in format_cron_schedules(times):
                print(expr)
        elif args.normalize_interval is not None:
            print(parse_interval_minutes(args.normalize_interval))
        elif args.systemd_interval_calendar is not None:
            mins = parse_interval_minutes(args.systemd_interval_calendar)
            print(format_systemd_interval_calendar(mins))
        elif args.cron_interval is not None:
            mins = parse_interval_minutes(args.cron_interval)
            print(format_cron_interval(mins))
        elif args.normalize_custom_interval is not None:
            print(parse_custom_interval_minutes(args.normalize_custom_interval))
        elif args.systemd_custom_interval is not None:
            for line in format_systemd_custom_interval_lines(
                parse_custom_interval_minutes(args.systemd_custom_interval)
            ):
                print(line)
        elif args.cron_custom_interval is not None:
            print(
                format_cron_custom_interval(
                    parse_custom_interval_minutes(args.cron_custom_interval)
                )
            )
        elif args.normalize_garena_mode is not None:
            print(parse_garena_schedule_mode(args.normalize_garena_mode))
        elif args.default_run_as:
            print(resolve_default_run_as())
        elif args.get_env is not None:
            print(resolve_env_value(args.get_env))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
