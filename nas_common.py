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

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import fcntl
import math
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import sys
import time
from typing import Any

# Avoid writing root-owned __pycache__/*.pyc inside the user's repo when invoked via sudo/systemd
if os.geteuid() == 0:
    sys.dont_write_bytecode = True

# Default PATH including /usr/games (Ubuntu apt steamcmd) and /snap/bin (snap incus)
ENRICHED_PATH = (
    "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/games:/snap/bin"
)

DEFAULT_VG = "vg_raid0"
DEFAULT_MASTER_LV = "lv_game_master"
DEFAULT_THINPOOL_LV = "thinpool_game"
DEFAULT_CLONES = ("lv_game_pc1", "lv_game_pc2", "lv_game_pc3")
DEFAULT_MOUNT_DIR = "/mnt/game_master"
DEFAULT_HOYO_SUBDIR = "hoyo"
DEFAULT_STEAM_SUBDIR = "SteamLibrary"
DEFAULT_VM_NAME = "tiny10"
DEFAULT_RUN_AS = ""
DEFAULT_LOCK_FILE = "/run/lock/nas-game-updater.lock"
DEFAULT_MAX_POOL_DATA_PCT = 95.0
DEFAULT_MAX_POOL_META_PCT = 95.0
DEFAULT_LOG_RETENTION = 30
DEFAULT_UPDATE_TIMES = ("04:00", "06:00", "08:00")
ALLOWED_UPDATE_INTERVALS_MIN = (5, 10, 15, 20, 30, 60, 120, 180, 240, 360, 480, 720, 1440)
DEFAULT_UPDATE_INTERVAL_MIN = 10
DEFAULT_DISCONNECT_DEBOUNCE_SEC = 5.0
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

    @property
    def is_active(self) -> bool:
        return len(self.attr) >= 5 and self.attr[4] == "a"

    @property
    def is_open(self) -> bool:
        return len(self.attr) >= 6 and self.attr[5] == "o"

    @property
    def dev_path(self) -> str:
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

    def open(self) -> Path | None:
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d-%H%M%S")
            self.log_file = self.log_dir / f"{self.file_prefix}-{stamp}.log"
            self._fp = self.log_file.open("a", encoding="utf-8", buffering=1)
            self._chown_best_effort(self.log_dir)
            self._chown_best_effort(self.log_file)
            self._prune_old_logs()
        except OSError as exc:
            self.log_file = None
            self._fp = None
            self.log(f"[WARN] Could not open log file in {self.log_dir}: {exc}")
        return self.log_file

    def _chown_best_effort(self, path: Path) -> None:
        if os.geteuid() != 0 or not self.owner_user:
            return
        try:
            pw = pwd.getpwnam(self.owner_user)
            os.chown(path, pw.pw_uid, pw.pw_gid)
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
        for line in str(message).splitlines() or [""]:
            formatted = f"[{stamp}] {line}"
            print(formatted, flush=True)
            if self._fp is not None:
                try:
                    self._fp.write(formatted + "\n")
                except OSError:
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
        fallback = Path("/tmp") / self.requested_path.name
        if fallback != self.requested_path:
            candidates.append(fallback)

        deadline: float | None = None
        if timeout > 0:
            deadline = time.monotonic() + timeout
        wait_forever = timeout < 0
        step = max(0.01, float(poll_interval))

        last_err: OSError | None = None
        for path in candidates:
            writable = True
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                fp = path.open("a+")
            except OSError as exc:
                # If the lock file already exists (e.g. root-owned 0644 in /run/lock when
                # running --dry-run as non-root, or user-owned in sticky /tmp under
                # fs.protected_regular=2), open read-only so flock locks the SAME inode
                # instead of silently splitting across a second fallback lock file.
                if path.is_file():
                    try:
                        fp = path.open("r")
                        writable = False
                    except OSError as ro_exc:
                        last_err = ro_exc
                        continue
                else:
                    last_err = exc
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


def build_user_command(
    cmd: list[str],
    run_as_user: str,
    extra_env: dict[str, str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """
    Wrap `cmd` to execute as `run_as_user` with clean HOME/USER/PATH and full
    supplementary groups (such as `incus-admin`) when currently running as root.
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
        for passthrough in ("TERM", "COLORTERM"):
            val = os.environ.get(passthrough)
            if val:
                env_pairs.append(f"{passthrough}={val}")
        if extra_env:
            for k, v in extra_env.items():
                env_pairs.append(f"{k}={v}")
        wrapped = ["runuser", "-u", run_as_user, "--", "env", *env_pairs, *cmd]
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


def run_streaming(
    cmd: list[str],
    logger: RunLogger,
    prefix: str = "",
    env: dict[str, str] | None = None,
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
    )
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            text = line.rstrip("\r\n")
            if prefix:
                logger.log(f"{prefix} {text}")
            else:
                logger.log(text)
        return proc.wait()
    except BaseException:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    proc.kill()
                    proc.wait()
                except OSError:
                    pass
        raise
    finally:
        proc.stdout.close()


# ---------------------------------------------------------------------------
# Incus & LVM Inspection Helpers
# ---------------------------------------------------------------------------


def get_incus_vm_state(vm_name: str, run_as_user: str) -> str:
    """Return Incus instance state (e.g. 'STOPPED', 'RUNNING', or 'UNKNOWN')."""
    cmd, env = build_user_command(
        ["incus", "list", f"^{vm_name}$", "--format", "csv", "--columns", "s"],
        run_as_user=run_as_user,
    )
    try:
        res = run_capture(cmd, env=env, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return "UNKNOWN"
    if res.returncode != 0:
        return "UNKNOWN"
    first = next((ln.strip() for ln in res.stdout.splitlines() if ln.strip()), "")
    return first or "UNKNOWN"


def _parse_optional_float(raw: str) -> float | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def get_lv_info(vg: str, lv: str) -> LvInfo | None:
    """Query LVM metadata for `<vg>/<lv>`, returning None if LV does not exist."""
    res = run_capture(
        [
            "lvs",
            "--noheadings",
            "--nosuffix",
            "--separator",
            "|",
            "-o",
            "lv_name,vg_name,lv_attr,origin,pool_lv,data_percent,metadata_percent",
            f"{vg}/{lv}",
        ],
        timeout=30,
    )
    if res.returncode != 0:
        return None
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 7:
            continue
        return LvInfo(
            lv=parts[0],
            vg=parts[1],
            attr=parts[2],
            origin=parts[3],
            pool_lv=parts[4],
            data_percent=_parse_optional_float(parts[5]),
            metadata_percent=_parse_optional_float(parts[6]),
        )
    return None


def lv_mapper_path(vg: str, lv: str) -> str:
    """Return the /dev/mapper/<vg>-<lv> path with LVM hyphen escaping."""
    return f"/dev/mapper/{vg.replace('-', '--')}-{lv.replace('-', '--')}"


def canonical_dev_identities(dev_path: str) -> set[str]:
    """Return literal and realpath variants for matching a block device reliably."""
    ids = {dev_path}
    try:
        ids.add(os.path.realpath(dev_path))
    except OSError:
        pass
    return ids


def clone_dev_identities(vg: str, lv: str) -> set[str]:
    """Return all path aliases (/dev/vg/lv, /dev/mapper/vg-lv, /dev/dm-N) for an LV."""
    ids: set[str] = set()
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
) -> list[tuple[str, str]]:
    """Return [(/dev/loopN, backing_file)] for loop devices backed by `<vg>/<lv>`."""
    target_ids = clone_dev_identities(vg, lv)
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
        proc_entries = list(proc_root.iterdir())
    except OSError:
        return []

    for proc_dir in proc_entries:
        if not proc_dir.name.isdigit():
            continue
        pid = int(proc_dir.name)
        if pid == my_pid:
            continue
        fd_dir = proc_dir / "fd"
        try:
            fds = list(fd_dir.iterdir())
        except OSError:
            continue
        for fd_entry in fds:
            try:
                link = os.readlink(fd_entry)
            except OSError:
                continue
            clean_link = link[:-10] if link.endswith(" (deleted)") else link
            matched = clean_link in target_paths
            if not matched and target_rdevs and clean_link.startswith(("/dev/", "/run/", "/var/", "/tmp/")):
                try:
                    fd_st = os.stat(fd_entry)
                    matched = stat.S_ISBLK(fd_st.st_mode) and fd_st.st_rdev in target_rdevs
                except OSError:
                    matched = False
            if matched:
                comm = read_text_safe(proc_dir / "comm") or "unknown"
                found.append((pid, comm, link))
                break

    found.sort(key=lambda item: item[0])
    return found


def udev_settle() -> None:
    if shutil.which("udevadm"):
        run_capture(["udevadm", "settle"], timeout=30)


def check_thinpool_headroom(cfg: Any, logger: RunLogger) -> LvInfo | None:
    """Log thin pool utilization and raise SafetyAbortError if dangerously full."""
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


def _build_cli_parser() -> argparse.ArgumentParser:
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
