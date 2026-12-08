#!/usr/bin/env python3
"""
Unified NAS Game Auto-Updater & LVM Thin-Clone Refresher (`update_all_games.py`)

Orchestrates all game updates on `vg_raid0/lv_game_master` safely in strict
serialized phases so Linux `ntfs3` and the Windows Updater VM (`tiny10`) NEVER
access the NTFS volume at the same time:

  Phase 1 (Host Mounted, tiny10 STOPPED):
    - Dynamically exposes & mounts the NTFS partition on /dev/vg_raid0/lv_game_master
      (supports direct NTFS, MBR, or GPT with MSR/EFI partitions via kpartx or losetup).
    - Updates all HoYoPlay games in <mount>/hoyo via hoyo_sophon/hoyo_nas_updater.py.
    - Updates all Steam games in <mount>/SteamLibrary via steamcmd/update_steam_library.py
      using your cached SteamCMD login session (--steam-user auto).
    - Trims freed blocks (fstrim), flushes (sync), unmounts, and detaches partitions.

  Phase 2 (Host Unmounted):
    - Verifies lv_game_master is completely unmounted and closed on the host.
    - Runs fco/update-fco.sh to boot Incus VM 'tiny10', update FC Online, and wait for
      clean shutdown.

  Phase 3 (Quiescent Master -> Refresh Clones):
    - Verifies tiny10 is STOPPED and lv_game_master is closed/unmounted.
    - Refreshes each clone (lv_game_pc1, lv_game_pc2, lv_game_pc3) independently:
        * Detects LIO (targetcli-fb / rtslib_fb) or tgt (tgtadm) iSCSI targets.
        * Skips any clone that currently has an active PC iSCSI session (checks both
          static ACLs and demo-mode dynamic_sessions in configfs).
        * For idle clones: detaches the iSCSI LUN/backstore, recreates the LVM thin
          snapshot with `--setactivationskip n` (matching Vwi-a-tz--), and re-attaches
          the iSCSI backstore/LUN preserving the exact original WWN & ACL mappings.

Zero external Python dependencies (uses stdlib only; imports system `rtslib_fb`
automatically when LIO / targetcli-fb is installed on the NAS).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from dataclasses import dataclass, field
import errno
import fcntl
import inspect
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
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
DEFAULT_RUN_AS = "nasuser"
DEFAULT_LOCK_FILE = "/run/lock/nas-game-updater.lock"
DEFAULT_MAX_POOL_DATA_PCT = 95.0
DEFAULT_MAX_POOL_META_PCT = 95.0
DEFAULT_LOG_RETENTION = 30
ENV_AUTO_REFRESH_CLONES = "AUTO_REFRESH_CLONES"

SCRIPT_DIR = Path(__file__).resolve().parent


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


@dataclass
class LioMappedLunSpec:
    initiator_wwn: str
    mapped_lun: int
    write_protect: bool


@dataclass
class LioLunSpec:
    target_wwn: str
    fabric: str
    tpg_tag: int
    lun_index: int
    mapped_luns: list[LioMappedLunSpec] = field(default_factory=list)


@dataclass
class LioStorageBackup:
    plugin: str  # "block" or "fileio"
    name: str
    dev: str
    wwn: str | None
    readonly: bool = False
    write_back: bool = False
    attributes: dict[str, Any] = field(default_factory=dict)
    luns: list[LioLunSpec] = field(default_factory=list)


@dataclass
class TgtLunSpec:
    tid: int
    target_iqn: str
    lun: int
    backing_store: str
    scsi_id: str | None = None
    scsi_sn: str | None = None
    active_sessions: list[str] = field(default_factory=list)


@dataclass
class OrchestratorConfig:
    repo_dir: Path = SCRIPT_DIR
    vg: str = DEFAULT_VG
    master_lv: str = DEFAULT_MASTER_LV
    thinpool_lv: str = DEFAULT_THINPOOL_LV
    clones: tuple[str, ...] = DEFAULT_CLONES
    mount_dir: Path = Path(DEFAULT_MOUNT_DIR)
    hoyo_subdir: str = DEFAULT_HOYO_SUBDIR
    steam_subdir: str = DEFAULT_STEAM_SUBDIR
    vm_name: str = DEFAULT_VM_NAME
    run_as_user: str = DEFAULT_RUN_AS
    steam_user: str = "auto"
    lock_file: Path = Path(DEFAULT_LOCK_FILE)
    log_dir: Path = SCRIPT_DIR / "logs"
    log_retention: int = DEFAULT_LOG_RETENTION
    max_pool_data_pct: float = DEFAULT_MAX_POOL_DATA_PCT
    max_pool_meta_pct: float = DEFAULT_MAX_POOL_META_PCT
    run_hoyo: bool = True
    run_steam: bool = True
    run_fco: bool = True
    run_clones: bool = True
    run_fstrim: bool = True
    refresh_on_partial_error: bool = True
    dry_run: bool = False
    python_bin: str = sys.executable or "/usr/bin/python3"

    @property
    def master_dev_path(self) -> str:
        return f"/dev/{self.vg}/{self.master_lv}"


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
    ) -> None:
        self.log_dir = log_dir
        self.retention = retention
        self.owner_user = owner_user
        self.log_file: Path | None = None
        self._fp = None

    def open(self) -> Path | None:
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y-%m-%d-%H%M%S")
            self.log_file = self.log_dir / f"update-{stamp}.log"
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
            logs = sorted(self.log_dir.glob("update-*.log"))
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

    def acquire(self) -> bool:
        candidates = [self.requested_path]
        fallback = Path("/tmp") / self.requested_path.name
        if fallback != self.requested_path:
            candidates.append(fallback)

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
            try:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fp.close()
                self.active_path = path
                return False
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


# ---------------------------------------------------------------------------
# Subprocess & User Privilege Helpers
# ---------------------------------------------------------------------------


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


def resolve_default_run_as(preferred: str = DEFAULT_RUN_AS) -> str:
    """Resolve non-root user for HoYo/Steam/Incus (preferred -> sudo user -> dir owner)."""
    env_user = os.environ.get("NAS_RUN_AS_USER", "").strip()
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
        dm_name = _read_text_safe(sys_block_root / kernel_name / "dm" / "name") or kernel_name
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
            backing = _read_text_safe(loop_dir / "loop" / "backing_file")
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


def find_lio_backstore_holders(
    vg: str,
    lv: str,
    configfs_root: Path = Path("/sys/kernel/config/target"),
) -> list[tuple[str, str]]:
    """Return [(hba/name, udev_path)] for LIO configfs backstores referencing `<vg>/<lv>`."""
    core_dir = configfs_root / "core"
    if not core_dir.is_dir():
        return []
    target_ids = clone_dev_identities(vg, lv)
    found: list[tuple[str, str]] = []
    try:
        hba_dirs = sorted(core_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for hba_dir in hba_dirs:
        if not hba_dir.is_dir():
            continue
        try:
            so_dirs = sorted(hba_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for so_dir in so_dirs:
            if not so_dir.is_dir():
                continue
            udev_path = _read_text_safe(so_dir / "udev_path")
            if udev_path and (target_ids & canonical_dev_identities(udev_path)):
                found.append((f"{hba_dir.name}/{so_dir.name}", udev_path))
    return found


def find_tgt_holders(vg: str, lv: str) -> list[str]:
    """Return list of tgt LUN descriptions referencing `<vg>/<lv>`."""
    if not shutil.which("tgtadm"):
        return []
    res = run_capture(["tgtadm", "--lld", "iscsi", "--op", "show", "--mode", "target"], timeout=10)
    if res.returncode != 0:
        return []
    target_ids = clone_dev_identities(vg, lv)
    return [
        f"tid={spec.tid}/lun={spec.lun} ({spec.target_iqn})"
        for spec in parse_tgtadm_targets(res.stdout)
        if target_ids & canonical_dev_identities(spec.backing_store)
    ]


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
                comm = _read_text_safe(proc_dir / "comm") or "unknown"
                found.append((pid, comm, link))
                break

    found.sort(key=lambda item: item[0])
    return found


def inspect_lv_holders(
    vg: str,
    lv: str,
    sys_block_root: Path = Path("/sys/block"),
    configfs_root: Path = Path("/sys/kernel/config/target"),
    proc_root: Path = Path("/proc"),
) -> OpenLvHolders:
    """Read-only inspection of mounts, DM/kpartx maps, loops, iSCSI backstores, and processes holding `<vg>/<lv>`."""
    dev_path = f"/dev/{vg}/{lv}"
    dm_holders = find_sysfs_dm_holders(dev_path, sys_block_root=sys_block_root)
    loop_devs = find_loop_holders(vg, lv, sys_block_root=sys_block_root)

    mounts = list(find_mounted_children(dev_path))
    seen_mounts = set(mounts)
    for loop_dev, _backing in loop_devs:
        for item in find_mounted_children(loop_dev):
            if item not in seen_mounts:
                seen_mounts.add(item)
                mounts.append(item)

    lio_backstores = find_lio_backstore_holders(vg, lv, configfs_root=configfs_root)
    tgt_luns = find_tgt_holders(vg, lv)

    proc_targets = [dev_path, lv_mapper_path(vg, lv)]
    for dm_name, kernel_name in dm_holders:
        proc_targets.append(f"/dev/{kernel_name}")
        proc_targets.append(f"/dev/mapper/{dm_name}")
    for loop_dev, _backing in loop_devs:
        proc_targets.append(loop_dev)
    processes = find_process_holders(proc_targets, proc_root=proc_root)

    return OpenLvHolders(
        mounts=mounts,
        dm_holders=dm_holders,
        loop_devs=loop_devs,
        lio_backstores=lio_backstores,
        tgt_luns=tgt_luns,
        processes=processes,
    )


def format_open_lv_error(
    vg: str,
    lv: str,
    attr: str,
    vm_name: str = DEFAULT_VM_NAME,
    holders: OpenLvHolders | None = None,
) -> str:
    """Build an actionable diagnostic message explaining why `<vg>/<lv>` is open."""
    dev_path = f"/dev/{vg}/{lv}"
    info = holders if holders is not None else inspect_lv_holders(vg, lv)
    base = f"Master LV {vg}/{lv} is currently open (attr={attr})."

    if not info.any_found:
        return (
            f"{base} No userspace/DM/loop/iSCSI holder was automatically identified. "
            f"Ensure {vm_name} is stopped and inspect active holders with: "
            f"`sudo lsblk {dev_path}`, `sudo dmsetup ls --tree`, `sudo losetup -a`, "
            f"`sudo targetcli ls /backstores`, and `sudo lsof {dev_path}` "
            f"(if stale kpartx maps remain, run `sudo kpartx -dvs {dev_path}`)."
        )

    details: list[str] = []
    hints: list[str] = []

    if info.mounts:
        desc = ", ".join(f"{d}->{m}" for d, m in info.mounts)
        details.append(f"mounted: {desc}")
        mnt_args = " ".join(m for _, m in info.mounts)
        hints.append(f"unmount first (`sudo umount {mnt_args}`)")

    if info.dm_holders:
        desc = ", ".join(f"{name} (/dev/{kern})" for name, kern in info.dm_holders)
        details.append(f"dm-holder: {desc}")
        escaped_prefix = f"{vg.replace('-', '--')}-{lv.replace('-', '--')}"
        if any(name.startswith(escaped_prefix) for name, _ in info.dm_holders):
            hints.append(f"detach partition maps (`sudo kpartx -dvs {dev_path}`)")
        else:
            dm_names = " ".join(name for name, _ in info.dm_holders)
            hints.append(f"remove DM holder(s) (`sudo dmsetup remove {dm_names}`)")

    if info.loop_devs:
        desc = ", ".join(f"{loop} ({backing})" for loop, backing in info.loop_devs)
        details.append(f"loop: {desc}")
        loop_args = " ".join(loop for loop, _ in info.loop_devs)
        hints.append(f"detach loop device(s) (`sudo losetup -d {loop_args}`)")

    if info.lio_backstores:
        desc = ", ".join(name for name, _ in info.lio_backstores)
        details.append(f"lio-backstore: {desc}")
        hints.append(
            f"remove the LIO backstore pointing to {vg}/{lv} in `targetcli` "
            "(only thin clones should be exposed via iSCSI)"
        )

    if info.tgt_luns:
        details.append(f"tgt-lun: {', '.join(info.tgt_luns)}")
        hints.append(f"remove the tgt LUN referencing {vg}/{lv} via `tgtadm`")

    if info.processes:
        desc = ", ".join(f"{comm} (pid {pid})" for pid, comm, _ in info.processes)
        details.append(f"process: {desc}")
        hints.append(f"stop the process(es) holding {dev_path} (e.g. VM '{vm_name}' or disk tool)")

    return f"{base} Detected holder(s): {'; '.join(details)}. Remediation: {'; '.join(hints)}."


def udev_settle() -> None:
    if shutil.which("udevadm"):
        run_capture(["udevadm", "settle"], timeout=30)


def check_thinpool_headroom(cfg: OrchestratorConfig, logger: RunLogger) -> LvInfo | None:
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
# Phase 1: Dynamic NTFS Mount Context Manager (Direct, MBR, or GPT)
# ---------------------------------------------------------------------------


def probe_blkid_type(dev_path: str) -> str:
    res = run_capture(["blkid", "-o", "value", "-s", "TYPE", dev_path], timeout=15)
    if res.returncode != 0:
        return ""
    return res.stdout.strip().lower()


def get_blockdev_size(dev_path: str) -> int:
    res = run_capture(["blockdev", "--getsize64", dev_path], timeout=15)
    if res.returncode != 0:
        return 0
    try:
        return int(res.stdout.strip())
    except ValueError:
        return 0


def parse_kpartx_output(output: str) -> list[str]:
    """Parse `kpartx -avs` stdout into `/dev/mapper/<name>` paths."""
    devices: list[str] = []
    for line in output.splitlines():
        m = re.match(r"^\s*add\s+map\s+(\S+)\s+\(", line)
        if m:
            devices.append(f"/dev/mapper/{m.group(1)}")
    return devices


def select_largest_ntfs_partition(candidates: list[str]) -> str | None:
    """Pick the largest NTFS partition from candidates (skips MSR/EFI partitions)."""
    ntfs_parts: list[tuple[int, str]] = []
    for dev in candidates:
        if probe_blkid_type(dev) == "ntfs":
            ntfs_parts.append((get_blockdev_size(dev), dev))
    if not ntfs_parts:
        return None
    ntfs_parts.sort(key=lambda item: item[0], reverse=True)
    return ntfs_parts[0][1]


def detect_ntfs_driver() -> tuple[str, str]:
    """Return (mount_type, extra_mount_opts) preferring kernel ntfs3 over ntfs-3g."""
    try:
        fs_list = Path("/proc/filesystems").read_text(encoding="utf-8", errors="replace")
    except OSError:
        fs_list = ""

    if not re.search(r"\bntfs3\b", fs_list):
        if shutil.which("modprobe"):
            run_capture(["modprobe", "ntfs3"], timeout=15)
            try:
                fs_list = Path("/proc/filesystems").read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                fs_list = ""

    if re.search(r"\bntfs3\b", fs_list):
        return "ntfs3", "iocharset=utf8"
    if shutil.which("mount.ntfs-3g") or shutil.which("ntfs-3g"):
        return "ntfs-3g", ""
    raise RuntimeError(
        "Neither Linux kernel 'ntfs3' nor 'ntfs-3g' is available to mount NTFS."
    )


def resolve_case_insensitive_subdir(base_dir: Path, target_name: str) -> Path:
    """
    Resolve `base_dir / target_name`, falling back to a case-insensitive top-level
    match on Linux ntfs3 (e.g. 'hoyo' matches 'HoYo' if Windows created it capitalized).
    """
    direct = base_dir / target_name
    if direct.exists():
        return direct
    want = target_name.lower()
    try:
        for entry in sorted(base_dir.iterdir(), key=lambda p: p.name):
            if entry.is_dir() and entry.name.lower() == want:
                return entry
    except OSError:
        pass
    return direct


class MasterVolumeMount:
    """
    Safely mounts the NTFS filesystem on `vg_raid0/lv_game_master` on demand and
    guarantees clean fstrim + sync + umount + partition teardown on exit.
    """

    def __init__(self, cfg: OrchestratorConfig, logger: RunLogger) -> None:
        self.cfg = cfg
        self.logger = logger
        self.mounted = False
        self.mapper_mode: str = "none"  # "direct" | "kpartx" | "losetup" | "none"
        self.loop_dev: str | None = None
        self.target_dev: str | None = None

    def __enter__(self) -> Path:
        master_dev = self.cfg.master_dev_path

        if is_mountpoint(self.cfg.mount_dir):
            raise SafetyAbortError(
                f"Mountpoint {self.cfg.mount_dir} is already mounted. "
                "Aborting to avoid interfering with an active manual session."
            )

        lv_info = get_lv_info(self.cfg.vg, self.cfg.master_lv)
        if lv_info is None:
            raise SafetyAbortError(
                f"Master LV {self.cfg.vg}/{self.cfg.master_lv} does not exist."
            )
        if not lv_info.is_active:
            raise SafetyAbortError(
                f"Master LV {self.cfg.vg}/{self.cfg.master_lv} is inactive (attr={lv_info.attr})."
            )
        mounted_kids = find_mounted_children(master_dev)
        if mounted_kids:
            desc = ", ".join(f"{d}->{m}" for d, m in mounted_kids)
            raise SafetyAbortError(
                f"Master LV {master_dev} already has mounted partition(s): {desc}"
            )
        if lv_info.is_open:
            raise SafetyAbortError(
                format_open_lv_error(
                    self.cfg.vg,
                    self.cfg.master_lv,
                    lv_info.attr,
                    vm_name=self.cfg.vm_name,
                )
            )

        try:
            self.target_dev = self._expose_ntfs_device(master_dev)
            self.cfg.mount_dir.mkdir(parents=True, exist_ok=True)
            uid, gid, _home = lookup_user_info(self.cfg.run_as_user)
            fs_driver, extra_opt = detect_ntfs_driver()
            opts = f"rw,uid={uid},gid={gid},dmask=002,fmask=113"
            if extra_opt:
                opts = f"{opts},{extra_opt}"

            self.logger.log(
                f"[MOUNT] Mounting {self.target_dev} -> {self.cfg.mount_dir} "
                f"(type={fs_driver}, mode={self.mapper_mode}, uid={uid}, gid={gid})"
            )
            res = run_capture(
                ["mount", "-t", fs_driver, "-o", opts, self.target_dev, str(self.cfg.mount_dir)],
                timeout=60,
            )
            if res.returncode != 0:
                err_txt = (res.stderr or res.stdout).strip()
                raise RuntimeError(
                    f"Failed to mount {self.target_dev} on {self.cfg.mount_dir}: {err_txt}. "
                    "If NTFS is marked dirty/hibernated, boot tiny10, run `powercfg /h off` "
                    "and `chkdsk /f` on the game drive, then shut down cleanly."
                )
            self.mounted = True
            return self.cfg.mount_dir
        except BaseException:
            self._teardown(do_fstrim=False)
            raise

    def _expose_ntfs_device(self, master_dev: str) -> str:
        direct_type = probe_blkid_type(master_dev)
        if direct_type == "ntfs":
            self.mapper_mode = "direct"
            return master_dev

        # Partitioned Windows disk (MBR or GPT): map child partitions cleanly
        if shutil.which("kpartx"):
            res = run_capture(["kpartx", "-avs", master_dev], timeout=30)
            if res.returncode != 0:
                if find_sysfs_dm_holders(master_dev):
                    self.mapper_mode = "kpartx"
                raise RuntimeError(
                    f"kpartx failed on {master_dev}: {(res.stderr or res.stdout).strip()}"
                )
            self.mapper_mode = "kpartx"
            udev_settle()
            parts = parse_kpartx_output(res.stdout)
            if not parts:
                # Fallback: discover mapped partition devices via lsblk
                lsblk_res = run_capture(["lsblk", "-nrpo", "NAME,TYPE", master_dev], timeout=15)
                if lsblk_res.returncode == 0:
                    master_ids = canonical_dev_identities(master_dev)
                    for line in lsblk_res.stdout.splitlines():
                        cols = line.split()
                        if len(cols) >= 2 and cols[1] in ("part", "dm"):
                            if not (master_ids & canonical_dev_identities(cols[0])):
                                parts.append(cols[0])
            chosen = select_largest_ntfs_partition(parts)
            if not chosen:
                raise RuntimeError(
                    f"No NTFS partition found on {master_dev} via kpartx (checked: {parts})."
                )
            return chosen

        if shutil.which("losetup"):
            res = run_capture(
                ["losetup", "--find", "--show", "--partscan", master_dev], timeout=30
            )
            if res.returncode != 0:
                raise RuntimeError(
                    f"losetup --partscan failed on {master_dev}: {(res.stderr or res.stdout).strip()}"
                )
            self.loop_dev = res.stdout.strip()
            self.mapper_mode = "losetup"
            udev_settle()
            parts: list[str] = []
            lsblk_res = run_capture(["lsblk", "-nrpo", "NAME,TYPE", self.loop_dev], timeout=15)
            if lsblk_res.returncode == 0:
                for line in lsblk_res.stdout.splitlines():
                    cols = line.split()
                    if len(cols) >= 2 and cols[1] == "part":
                        parts.append(cols[0])
            if not parts:
                parts = sorted(str(p) for p in Path("/dev").glob(f"{Path(self.loop_dev).name}p*"))
            chosen = select_largest_ntfs_partition(parts)
            if not chosen:
                raise RuntimeError(
                    f"No NTFS partition found on {master_dev} via {self.loop_dev} (checked: {parts})."
                )
            return chosen

        raise RuntimeError(
            f"{master_dev} is not directly NTFS (type='{direct_type}') and neither "
            "'kpartx' nor 'losetup' is available to scan its partition table."
        )

    def _teardown(self, do_fstrim: bool) -> None:
        errors: list[str] = []

        if self.mounted:
            if do_fstrim and self.cfg.run_fstrim and shutil.which("fstrim"):
                self.logger.log(f"[MOUNT] Trimming freed blocks on {self.cfg.mount_dir}...")
                trim_res = run_capture(["fstrim", "-v", str(self.cfg.mount_dir)], timeout=300)
                if trim_res.returncode == 0:
                    out = trim_res.stdout.strip()
                    if out:
                        self.logger.log(f"[MOUNT] fstrim: {out}")
                else:
                    self.logger.log(
                        f"[MOUNT] fstrim skipped/unsupported: {(trim_res.stderr or trim_res.stdout).strip()}"
                    )

            run_capture(["sync"], timeout=120)

            unmounted = False
            last_umount_err = ""
            for attempt in range(1, 4):
                res = run_capture(["umount", str(self.cfg.mount_dir)], timeout=60)
                if res.returncode == 0 or not is_mountpoint(self.cfg.mount_dir):
                    unmounted = True
                    break
                last_umount_err = (res.stderr or res.stdout).strip()
                self.logger.log(
                    f"[MOUNT] umount attempt {attempt}/3 busy ({last_umount_err}); retrying..."
                )
                time.sleep(2)

            if unmounted:
                self.mounted = False
                self.logger.log(f"[MOUNT] Unmounted {self.cfg.mount_dir} cleanly.")
            else:
                errors.append(f"umount {self.cfg.mount_dir} failed: {last_umount_err}")

        # Detach partition mappings only if mount is no longer active
        if not self.mounted:
            udev_settle()
            if self.mapper_mode == "kpartx":
                detached = False
                last_kpartx_err = ""
                for attempt in range(1, 4):
                    res = run_capture(["kpartx", "-dvs", self.cfg.master_dev_path], timeout=30)
                    if res.returncode == 0:
                        detached = True
                        break
                    last_kpartx_err = (res.stderr or res.stdout).strip()
                    self.logger.log(
                        f"[MOUNT] kpartx -dvs attempt {attempt}/3 busy ({last_kpartx_err}); retrying..."
                    )
                    udev_settle()
                    time.sleep(1)
                if detached:
                    self.mapper_mode = "none"
                    udev_settle()
                else:
                    errors.append(
                        f"kpartx -dvs {self.cfg.master_dev_path} failed: {last_kpartx_err}"
                    )
            elif self.mapper_mode == "losetup" and self.loop_dev:
                detached = False
                last_loop_err = ""
                for attempt in range(1, 4):
                    res = run_capture(["losetup", "-d", self.loop_dev], timeout=30)
                    if res.returncode == 0:
                        detached = True
                        break
                    last_loop_err = (res.stderr or res.stdout).strip()
                    self.logger.log(
                        f"[MOUNT] losetup -d {self.loop_dev} attempt {attempt}/3 busy ({last_loop_err}); retrying..."
                    )
                    udev_settle()
                    time.sleep(1)
                if detached:
                    self.loop_dev = None
                    self.mapper_mode = "none"
                    udev_settle()
                else:
                    errors.append(
                        f"losetup -d {self.loop_dev} failed: {last_loop_err}"
                    )

        if errors:
            raise RuntimeError("Teardown error(s): " + "; ".join(errors))

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self._teardown(do_fstrim=(exc_type is None))


# ---------------------------------------------------------------------------
# Phase 1 & 2: Game Updater Runners
# ---------------------------------------------------------------------------


def run_hoyo_update(cfg: OrchestratorConfig, mount_dir: Path, logger: RunLogger) -> StepResult:
    updater = cfg.repo_dir / "hoyo_sophon" / "hoyo_nas_updater.py"
    if not updater.is_file():
        return StepResult("HoYo", "FAILED", f"Missing updater script: {updater}")

    hoyo_dir = resolve_case_insensitive_subdir(mount_dir, cfg.hoyo_subdir)
    if not hoyo_dir.is_dir():
        return StepResult("HoYo", "FAILED", f"HoYo directory not found: {hoyo_dir}")

    logger.log(f"=== [Phase 1a] Updating HoYo games in {hoyo_dir} ===")
    cmd, env = build_user_command(
        [cfg.python_bin, str(updater), "--cli", str(hoyo_dir)],
        run_as_user=cfg.run_as_user,
    )
    rc = run_streaming(cmd, logger, prefix="[HoYo]", env=env)
    if rc == 0:
        return StepResult("HoYo", "OK", str(hoyo_dir))
    return StepResult("HoYo", "FAILED", f"Exit code {rc} ({hoyo_dir})")


def run_steam_update(cfg: OrchestratorConfig, mount_dir: Path, logger: RunLogger) -> StepResult:
    updater = cfg.repo_dir / "steamcmd" / "update_steam_library.py"
    if not updater.is_file():
        return StepResult("Steam", "FAILED", f"Missing updater script: {updater}")

    steam_dir = resolve_case_insensitive_subdir(mount_dir, cfg.steam_subdir)
    if not steam_dir.is_dir():
        return StepResult("Steam", "FAILED", f"SteamLibrary directory not found: {steam_dir}")

    logger.log(
        f"=== [Phase 1b] Updating Steam games in {steam_dir} "
        f"(steam-user={cfg.steam_user}) ==="
    )
    cmd, env = build_user_command(
        [
            cfg.python_bin,
            str(updater),
            str(steam_dir),
            "--steam-user",
            cfg.steam_user,
        ],
        run_as_user=cfg.run_as_user,
    )
    rc = run_streaming(cmd, logger, prefix="[Steam]", env=env)
    if rc == 0:
        return StepResult("Steam", "OK", str(steam_dir))
    return StepResult("Steam", "FAILED", f"Exit code {rc} ({steam_dir})")


def verify_master_quiescent(
    cfg: OrchestratorConfig,
    allow_dry_run_lio_open: bool = False,
) -> None:
    """Ensure tiny10 is STOPPED and lv_game_master is completely unmounted & closed."""
    vm_state = get_incus_vm_state(cfg.vm_name, cfg.run_as_user)
    if vm_state != "STOPPED":
        raise SafetyAbortError(
            f"VM '{cfg.vm_name}' is in state '{vm_state}' (expected 'STOPPED')."
        )
    if is_mountpoint(cfg.mount_dir):
        raise SafetyAbortError(f"Host mountpoint {cfg.mount_dir} is still mounted.")
    mounted_kids = find_mounted_children(cfg.master_dev_path)
    if mounted_kids:
        desc = ", ".join(f"{d}->{m}" for d, m in mounted_kids)
        raise SafetyAbortError(f"Master LV {cfg.master_dev_path} still has mounts: {desc}")
    lv_info = get_lv_info(cfg.vg, cfg.master_lv)
    if lv_info is None:
        raise SafetyAbortError(f"Master LV {cfg.vg}/{cfg.master_lv} not found.")
    if lv_info.is_open:
        if cfg.dry_run and allow_dry_run_lio_open:
            holders = inspect_lv_holders(cfg.vg, cfg.master_lv)
            only_lio = (
                bool(holders.lio_backstores)
                and not holders.mounts
                and not holders.dm_holders
                and not holders.loop_devs
                and not holders.tgt_luns
                and not holders.processes
            )
            if only_lio:
                return
        raise SafetyAbortError(
            format_open_lv_error(
                cfg.vg,
                cfg.master_lv,
                lv_info.attr,
                vm_name=cfg.vm_name,
            )
        )


def _prepare_fco_status_file(status_path: Path, run_as_user: str, logger: RunLogger) -> None:
    """
    Reset and pre-create QEMU's COM1 serial log as `root:<run_as_gid>` (mode 0640)
    when running as root. Because `root` owns the inode, Linux `fs.protected_regular`
    allows QEMU (`root`) to open it with `O_CREAT|O_TRUNC` in sticky `/tmp` while
    preserving group ownership and `0640` permissions so unprivileged `update-fco.sh`
    (`run_as_user`) can read live VM logs instead of hitting EACCES on a QEMU-created 0600 file.
    """
    if os.geteuid() != 0:
        return
    try:
        if status_path.is_symlink() or status_path.exists():
            status_path.unlink(missing_ok=True)
        gid = 0
        if run_as_user and run_as_user != "root":
            try:
                _uid, gid, _home = lookup_user_info(run_as_user)
            except KeyError:
                gid = 0
        mode = 0o640 if gid else 0o644
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(status_path), flags, mode)
        try:
            os.fchown(fd, 0, gid)
            os.fchmod(fd, mode)
        finally:
            os.close(fd)
    except OSError as exc:
        logger.log(f"[WARN] Could not prepare {status_path}: {exc}")


def run_fco_update(cfg: OrchestratorConfig, logger: RunLogger) -> StepResult:
    updater = cfg.repo_dir / "fco" / "update-fco.sh"
    if not updater.is_file():
        return StepResult("FCO", "FAILED", f"Missing updater script: {updater}")

    verify_master_quiescent(cfg)
    logger.log(f"=== [Phase 2] Updating FC Online via Incus VM '{cfg.vm_name}' ===")

    # Pre-create COM1 log as root:<run_as_gid> (0640) before dropping privileges to
    # run_as_user so neither QEMU (O_CREAT in sticky /tmp) nor update-fco.sh (read) hits EACCES.
    _prepare_fco_status_file(Path("/tmp/fco_vm_status.log"), cfg.run_as_user, logger)

    cmd, env = build_user_command(
        ["bash", str(updater)],
        run_as_user=cfg.run_as_user,
        extra_env={
            "VM_NAME": cfg.vm_name,
            "MOUNT_DIR": str(cfg.mount_dir),
            "MASTER_LV_PATH": cfg.master_dev_path,
        },
    )
    rc = run_streaming(cmd, logger, prefix="[FCO]", env=env)
    udev_settle()
    if rc == 0:
        return StepResult("FCO", "OK", f"VM {cfg.vm_name} finished cleanly")
    return StepResult("FCO", "FAILED", f"Exit code {rc} (VM {cfg.vm_name})")


# ---------------------------------------------------------------------------
# Phase 3: Per-Clone iSCSI (LIO / tgt) + LVM Thin-Snapshot Refresh
# ---------------------------------------------------------------------------


def _read_text_safe(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def check_lio_tpg_active_sessions(
    target_wwn: str,
    tpg_tag: int,
    configfs_root: Path = Path("/sys/kernel/config/target"),
    node_acls: list[Any] | None = None,
) -> list[str]:
    """
    Detect active LIO iSCSI sessions on a target/TPG across ALL mechanisms:
      1. Configfs `tpgt_<tag>/dynamic_sessions` (catches demo-mode generate_node_acls=1!)
      2. Configfs `tpgt_<tag>/acls/*/info` (catches static ACL sessions)
      3. Configfs `fabric_statistics/iscsi_instance/sessions` (kernel numeric session counter)
      4. `rtslib_fb` `node_acl.session` (when node_acls are supplied)
    """
    active: list[str] = []
    target_dir = configfs_root / "iscsi" / target_wwn
    tpg_dir = target_dir / f"tpgt_{tpg_tag}"

    # 1. Dynamic (demo-mode) sessions
    dyn_txt = _read_text_safe(tpg_dir / "dynamic_sessions")
    if dyn_txt:
        for line in dyn_txt.splitlines():
            line = line.strip()
            if line:
                active.append(f"dynamic:{line}")

    # 2. Static ACL session info
    acls_dir = tpg_dir / "acls"
    if acls_dir.is_dir():
        try:
            for acl_entry in sorted(acls_dir.iterdir()):
                info_txt = _read_text_safe(acl_entry / "info")
                if not info_txt:
                    continue
                if "No active iSCSI Session" in info_txt:
                    continue
                if "Session State:" in info_txt or "LOGGED_IN" in info_txt:
                    active.append(f"acl:{acl_entry.name}")
        except OSError:
            pass

    # 3. Kernel fabric statistics session counter
    sess_count_txt = _read_text_safe(
        target_dir / "fabric_statistics" / "iscsi_instance" / "sessions"
    )
    if sess_count_txt.isdigit() and int(sess_count_txt) > 0 and not active:
        active.append(f"fabric_sessions:{sess_count_txt}")

    # 4. rtslib_fb NodeACL.session fallback
    if node_acls:
        for acl in node_acls:
            try:
                if getattr(acl, "session", None):
                    tag = f"rtslib:{getattr(acl, 'node_wwn', 'initiator')}"
                    if tag not in active:
                        active.append(tag)
            except Exception:
                pass

    return active


def _call_with_supported_kwargs(callable_obj: Any, *args: Any, **kwargs: Any) -> Any:
    """Invoke callable passing only kwargs accepted by its signature (rtslib-fb version safe)."""
    try:
        sig = inspect.signature(callable_obj)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if has_var_kw:
            filtered = kwargs
        else:
            filtered = {k: v for k, v in kwargs.items() if k in params}
    except (TypeError, ValueError):
        filtered = kwargs
    return callable_obj(*args, **filtered)


def _import_rtslib() -> Any | None:
    try:
        import rtslib_fb  # type: ignore[import-not-found]

        return rtslib_fb
    except ImportError:
        return None


def _normalize_clone_backing_dev(dev_path: str, vg: str, clone_lv: str) -> str:
    """
    Replace ephemeral `/dev/dm-<N>` device paths (whose kernel minor can change across
    `lvremove` + `lvcreate`) with the stable `/dev/<vg>/<clone_lv>` symlink.
    """
    stable = f"/dev/{vg}/{clone_lv}"
    if re.match(r"^/dev/dm-\d+$", dev_path.strip()):
        return stable
    return dev_path


def _extract_mapped_tpg_lun_index(ml: Any) -> int | None:
    try:
        return int(ml.tpg_lun.lun)
    except AttributeError:
        try:
            return int(ml.tpg_lun)
        except (TypeError, ValueError):
            return None


def recreate_thin_snapshot(
    vg: str,
    master_lv: str,
    clone_lv: str,
    logger: RunLogger,
    dry_run: bool = False,
) -> None:
    """Remove existing thin clone (if present) and recreate it active without activationskip."""
    existing = get_lv_info(vg, clone_lv)
    if existing is not None:
        if existing.is_open:
            raise SafetyAbortError(
                f"Clone {vg}/{clone_lv} is still open (attr={existing.attr}); refusing lvremove."
            )
        if dry_run:
            logger.log(f"[DRY-RUN] Would run: lvremove -y {vg}/{clone_lv}")
        else:
            res = run_capture(["lvremove", "-y", f"{vg}/{clone_lv}"], timeout=60)
            if res.returncode != 0:
                raise RuntimeError(
                    f"lvremove -y {vg}/{clone_lv} failed: {(res.stderr or res.stdout).strip()}"
                )

    if dry_run:
        logger.log(
            f"[DRY-RUN] Would run: lvcreate --snapshot --setactivationskip n "
            f"--name {clone_lv} {vg}/{master_lv}"
        )
        return

    res = run_capture(
        [
            "lvcreate",
            "--snapshot",
            "--setactivationskip",
            "n",
            "--name",
            clone_lv,
            f"{vg}/{master_lv}",
        ],
        timeout=60,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"lvcreate snapshot {vg}/{clone_lv} failed: {(res.stderr or res.stdout).strip()}"
        )
    udev_settle()


def _collect_lio_backups_for_lv(
    vg: str,
    lv_name: str,
    rtslib_mod: Any,
    configfs_root: Path = Path("/sys/kernel/config/target"),
) -> tuple[list[tuple[Any, list[Any], LioStorageBackup]], list[str]]:
    """
    Find all LIO storage objects referencing `<vg>/<lv_name>`, collect full backup
    specs (including WWN, attributes, LUNs, and NodeACL MappedLUNs), and detect any
    active iSCSI sessions across attached TPGs.
    """
    root = rtslib_mod.RTSRoot()
    target_ids = clone_dev_identities(vg, lv_name)

    matched_sos: list[Any] = []
    for so in list(root.storage_objects):
        udev_path = getattr(so, "udev_path", None)
        if not udev_path:
            continue
        if target_ids & canonical_dev_identities(str(udev_path)):
            matched_sos.append(so)

    if not matched_sos:
        return [], []

    # Build a lookup of all LUNs attached to each storage object by traversing
    # root.targets -> target.tpgs -> tpg.luns (works across all rtslib-fb versions).
    luns_by_so: dict[tuple[str, str], list[tuple[Any, Any, Any]]] = {}
    for target in list(root.targets):
        for tpg in list(target.tpgs):
            for lun in list(tpg.luns):
                lun_so = getattr(lun, "storage_object", None)
                if lun_so is None:
                    continue
                key = (str(getattr(lun_so, "plugin", "")), str(getattr(lun_so, "name", "")))
                luns_by_so.setdefault(key, []).append((target, tpg, lun))

    backups: list[tuple[Any, list[Any], LioStorageBackup]] = []
    active_reasons: list[str] = []

    for so in matched_sos:
        so_dump = so.dump() if hasattr(so, "dump") else {}
        plugin = str(getattr(so, "plugin", so_dump.get("plugin", "block")))
        name = str(getattr(so, "name", so_dump.get("name", "")))
        raw_dev = str(getattr(so, "udev_path", so_dump.get("dev", f"/dev/{vg}/{lv_name}")))
        dev = _normalize_clone_backing_dev(raw_dev, vg, lv_name)
        wwn = getattr(so, "wwn", so_dump.get("wwn"))
        readonly = bool(so_dump.get("readonly", False))
        write_back = bool(so_dump.get("write_back", False))
        attrs = (
            dict(so_dump.get("attributes", {}))
            if isinstance(so_dump.get("attributes"), dict)
            else {}
        )

        attached_entries = luns_by_so.get((plugin, name), [])
        attached_lun_objs: list[Any] = []
        lun_specs: list[LioLunSpec] = []
        for target, tpg, lun in attached_entries:
            attached_lun_objs.append(lun)
            fabric = target.fabric_module.name
            target_wwn = target.wwn
            tpg_tag = int(tpg.tag)
            lun_idx = int(lun.lun)

            node_acls = list(getattr(tpg, "node_acls", []))
            sessions = check_lio_tpg_active_sessions(
                target_wwn=target_wwn,
                tpg_tag=tpg_tag,
                configfs_root=configfs_root,
                node_acls=node_acls,
            )
            if sessions:
                active_reasons.append(f"{target_wwn}/tpg{tpg_tag} ({', '.join(sessions)})")

            mapped: list[LioMappedLunSpec] = []
            for acl in node_acls:
                for ml in list(getattr(acl, "mapped_luns", [])):
                    try:
                        ml_tpg_lun = int(ml.tpg_lun.lun)
                    except AttributeError:
                        ml_tpg_lun = int(ml.tpg_lun)
                    if ml_tpg_lun == lun_idx:
                        mapped.append(
                            LioMappedLunSpec(
                                initiator_wwn=str(acl.node_wwn),
                                mapped_lun=int(ml.mapped_lun),
                                write_protect=bool(getattr(ml, "write_protect", False)),
                            )
                        )

            lun_specs.append(
                LioLunSpec(
                    target_wwn=target_wwn,
                    fabric=fabric,
                    tpg_tag=tpg_tag,
                    lun_index=lun_idx,
                    mapped_luns=mapped,
                )
            )

        backups.append(
            (
                so,
                attached_lun_objs,
                LioStorageBackup(
                    plugin=plugin,
                    name=name,
                    dev=dev,
                    wwn=str(wwn) if wwn else None,
                    readonly=readonly,
                    write_back=write_back,
                    attributes=attrs,
                    luns=lun_specs,
                ),
            )
        )

    return backups, active_reasons


class MasterIscsiQuiesce:
    """
    If `vg_raid0/lv_game_master` is exported via an LIO iSCSI backstore (for example,
    an admin target for `admin-pc`), verify zero active iSCSI sessions exist,
    temporarily detach the LUN + backstore across host-mount / VM-update / clone-refresh
    phases (without overwriting saveconfig.json while detached), and re-attach it with
    its exact original WWN, attributes, and ACL MappedLUNs on exit.
    """

    def __init__(
        self,
        cfg: OrchestratorConfig,
        logger: RunLogger,
        rtslib_mod: Any | None = None,
        configfs_root: Path = Path("/sys/kernel/config/target"),
    ) -> None:
        self.cfg = cfg
        self.logger = logger
        self._explicit_rtslib = rtslib_mod
        self._rtslib_mod: Any | None = None
        self.configfs_root = configfs_root
        self._detached: list[LioStorageBackup] = []
        self._lio_save_needed = False
        self.dry_run_would_detach = False
        self.restore_errors: list[str] = []

    @property
    def has_detached(self) -> bool:
        return bool(self._detached)

    def mark_lio_save_needed(self) -> None:
        """Record that LIO configfs was modified (e.g. clone refresh) and needs saveconfig after restore."""
        self._lio_save_needed = True

    def __enter__(self) -> MasterIscsiQuiesce:
        rtslib_mod = self._explicit_rtslib if self._explicit_rtslib is not None else _import_rtslib()
        if rtslib_mod is None or not self.configfs_root.is_dir():
            return self
        self._rtslib_mod = rtslib_mod

        backups, active_reasons = _collect_lio_backups_for_lv(
            self.cfg.vg,
            self.cfg.master_lv,
            rtslib_mod,
            configfs_root=self.configfs_root,
        )
        if not backups:
            return self

        if active_reasons:
            detail = "; ".join(active_reasons)
            raise SafetyAbortError(
                f"Master LV {self.cfg.vg}/{self.cfg.master_lv} has active LIO iSCSI session(s): "
                f"{detail}. Disconnect the iSCSI client before mounting or updating."
            )

        so_names = ", ".join(spec.name for _, _, spec in backups)
        if self.cfg.dry_run:
            self.dry_run_would_detach = True
            self.logger.log(
                f"[DRY-RUN] Master LV {self.cfg.vg}/{self.cfg.master_lv} is idle in LIO "
                f"(backstore: {so_names}); would temporarily detach and re-attach preserving WWN & ACLs."
            )
            return self

        self.logger.log(
            f"[ISCSI] Temporarily detaching idle LIO backstore(s) [{so_names}] "
            f"for {self.cfg.vg}/{self.cfg.master_lv}..."
        )
        try:
            for so, lun_objs, spec in backups:
                for lun in lun_objs:
                    lun.delete()
                so.delete()
                self._detached.append(spec)
        except BaseException:
            self._restore(ignore_quiescent_check=True, raise_on_error=False)
            raise

        udev_settle()
        # Wait briefly for kernel DM open_count to drop to 0 after LIO closes the block device
        for _ in range(20):
            lv_info = get_lv_info(self.cfg.vg, self.cfg.master_lv)
            if lv_info is None or not lv_info.is_open:
                break
            time.sleep(0.25)

        return self

    def _restore(self, ignore_quiescent_check: bool = False, raise_on_error: bool = True) -> None:
        if not self._detached or self._rtslib_mod is None:
            return

        specs = list(self._detached)
        so_names = ", ".join(s.name for s in specs)
        self.restore_errors = []

        if not ignore_quiescent_check:
            vm_state = get_incus_vm_state(self.cfg.vm_name, self.cfg.run_as_user)
            host_mounted = is_mountpoint(self.cfg.mount_dir)
            mounted_kids = find_mounted_children(self.cfg.master_dev_path)
            if vm_state != "STOPPED" or host_mounted or mounted_kids:
                reasons: list[str] = []
                if vm_state != "STOPPED":
                    reasons.append(f"VM '{self.cfg.vm_name}' is {vm_state}")
                if host_mounted:
                    reasons.append(f"{self.cfg.mount_dir} is still mounted")
                if mounted_kids:
                    reasons.append(
                        "mounted children: " + ", ".join(f"{d}->{m}" for d, m in mounted_kids)
                    )
                msg = (
                    f"Skipping LIO re-attach of [{so_names}] for {self.cfg.vg}/{self.cfg.master_lv} "
                    f"because master volume is not quiescent ({'; '.join(reasons)}). "
                    "Once quiesced, restore with `sudo targetctl restore`."
                )
                self.logger.log(f"[WARN] {msg}")
                self.restore_errors.append(msg)
                self._detached.clear()
                if raise_on_error:
                    raise RuntimeError(msg)
                return

            # Wait briefly for any transient post-umount / post-QEMU close before re-opening in LIO
            for _ in range(8):
                lv_info = get_lv_info(self.cfg.vg, self.cfg.master_lv)
                if lv_info is None or not lv_info.is_open:
                    break
                udev_settle()
                time.sleep(0.25)

            lv_info = get_lv_info(self.cfg.vg, self.cfg.master_lv)
            if lv_info is None:
                msg = f"Master LV {self.cfg.vg}/{self.cfg.master_lv} not found; skipping LIO re-attach."
                self.logger.log(f"[ERROR] {msg}")
                self.restore_errors.append(msg)
                self._detached.clear()
                if raise_on_error:
                    raise RuntimeError(msg)
                return
            if lv_info.is_open:
                msg = (
                    f"Skipping LIO re-attach of [{so_names}]: "
                    + format_open_lv_error(
                        self.cfg.vg,
                        self.cfg.master_lv,
                        lv_info.attr,
                        vm_name=self.cfg.vm_name,
                    )
                )
                self.logger.log(f"[WARN] {msg}")
                self.restore_errors.append(msg)
                self._detached.clear()
                if raise_on_error:
                    raise RuntimeError(msg)
                return

        for spec in specs:
            try:
                _restore_lio_storage_object(
                    self._rtslib_mod,
                    spec,
                    self.logger,
                    log_prefix="[ISCSI]",
                )
            except Exception as rest_exc:
                self.restore_errors.append(f"{spec.name}: {rest_exc}")

        self._detached.clear()

        if self.restore_errors:
            msg = "Failed to re-attach master LIO backstore(s): " + "; ".join(self.restore_errors)
            self.logger.log(f"[ERROR] {msg}")
            if raise_on_error:
                raise RuntimeError(msg)
            return

        self.logger.log(
            f"[ISCSI] Re-attached LIO backstore(s) [{so_names}] "
            f"for {self.cfg.vg}/{self.cfg.master_lv} cleanly."
        )
        if self._lio_save_needed:
            try:
                self._rtslib_mod.RTSRoot().save_to_file()
            except Exception as save_exc:
                self.logger.log(f"[WARN] Could not persist LIO saveconfig.json: {save_exc}")

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self._restore(ignore_quiescent_check=False, raise_on_error=(exc_type is None))


def _refresh_clone_via_lio(
    cfg: OrchestratorConfig,
    clone_lv: str,
    logger: RunLogger,
    rtslib_mod: Any,
    configfs_root: Path = Path("/sys/kernel/config/target"),
    defer_lio_save: bool = False,
) -> StepResult | None:
    """
    If LIO (`rtslib_fb`) exposes `clone_lv`, check active sessions, detach LUN+backstore,
    recreate LVM thin snapshot, and restore exact backstore (including WWN) + LUNs.
    Returns None if no LIO storage object references `clone_lv`.
    """
    backups, active_reasons = _collect_lio_backups_for_lv(
        cfg.vg,
        clone_lv,
        rtslib_mod,
        configfs_root=configfs_root,
    )
    if not backups:
        return None

    if active_reasons:
        detail = "; ".join(active_reasons)
        logger.log(
            f"[CLONE] SKIP {cfg.vg}/{clone_lv}: active LIO iSCSI session(s): {detail}"
        )
        return StepResult(clone_lv, "SKIPPED", f"Active iSCSI session: {detail}")

    so_names = ", ".join(b.name for _, _, b in backups)
    if cfg.dry_run:
        logger.log(
            f"[DRY-RUN] Clone {cfg.vg}/{clone_lv} is idle in LIO (backstore: {so_names}); "
            "would detach, recreate thin snapshot, and re-attach preserving WWN."
        )
        return StepResult(clone_lv, "DRY_RUN", f"Idle in LIO ({so_names})")

    logger.log(f"[CLONE] Detaching idle LIO backstore(s) [{so_names}] for {cfg.vg}/{clone_lv}...")
    detached: list[LioStorageBackup] = []
    lvm_err: BaseException | None = None
    restore_errors: list[str] = []

    try:
        for so, lun_objs, spec in backups:
            for lun in lun_objs:
                lun.delete()
            so.delete()
            detached.append(spec)
        udev_settle()

        recreate_thin_snapshot(cfg.vg, cfg.master_lv, clone_lv, logger, dry_run=False)
    except BaseException as exc:
        lvm_err = exc
    finally:
        # Always re-attach LIO backstores if the clone LV exists (new snapshot or untouched old LV)
        if get_lv_info(cfg.vg, clone_lv) is not None:
            for spec in detached:
                try:
                    _restore_lio_storage_object(rtslib_mod, spec, logger)
                except Exception as rest_exc:
                    restore_errors.append(f"{spec.name}: {rest_exc}")
            if not defer_lio_save:
                try:
                    rtslib_mod.RTSRoot().save_to_file()
                except Exception as save_exc:
                    logger.log(f"[WARN] Could not persist LIO saveconfig.json: {save_exc}")

    if lvm_err is not None:
        if isinstance(lvm_err, (KeyboardInterrupt, SystemExit)):
            raise lvm_err
        extra = f" (restore errors: {'; '.join(restore_errors)})" if restore_errors else ""
        return StepResult(clone_lv, "FAILED", f"{lvm_err}{extra}")
    if restore_errors:
        return StepResult(
            clone_lv, "FAILED", f"Snapshot refreshed, but LIO restore failed: {'; '.join(restore_errors)}"
        )

    logger.log(
        f"[CLONE] Refreshed {cfg.vg}/{clone_lv} and re-attached LIO backstore(s) [{so_names}] cleanly."
    )
    return StepResult(clone_lv, "OK", f"Refreshed & re-attached LIO ({so_names})")


def _restore_lio_storage_object(
    rtslib_mod: Any,
    spec: LioStorageBackup,
    logger: RunLogger,
    log_prefix: str = "[CLONE]",
) -> None:
    if spec.plugin == "block":
        so = _call_with_supported_kwargs(
            rtslib_mod.BlockStorageObject,
            name=spec.name,
            dev=spec.dev,
            wwn=spec.wwn,
            readonly=spec.readonly,
        )
    elif spec.plugin == "fileio":
        so = _call_with_supported_kwargs(
            rtslib_mod.FileIOStorageObject,
            name=spec.name,
            dev=spec.dev,
            wwn=spec.wwn,
            write_back=spec.write_back,
        )
    else:
        raise RuntimeError(f"Unsupported LIO backstore plugin '{spec.plugin}' for {spec.name}")

    if spec.wwn and getattr(so, "wwn", None) != spec.wwn:
        try:
            so.wwn = spec.wwn
        except Exception:
            pass

    for attr_name, attr_val in spec.attributes.items():
        try:
            so.set_attribute(attr_name, str(attr_val))
        except Exception:
            pass

    # Re-attach LUNs and ACL MappedLUNs
    root = rtslib_mod.RTSRoot()
    tpg_index: dict[tuple[str, str, int], Any] = {}
    for target in list(root.targets):
        for tpg in list(target.tpgs):
            tpg_index[(target.fabric_module.name, target.wwn, int(tpg.tag))] = tpg

    for lun_spec in spec.luns:
        tpg = tpg_index.get((lun_spec.fabric, lun_spec.target_wwn, lun_spec.tpg_tag))
        if tpg is None:
            raise RuntimeError(
                f"TPG {lun_spec.fabric}/{lun_spec.target_wwn}/tpg{lun_spec.tpg_tag} not found."
            )
        new_lun = rtslib_mod.LUN(tpg, storage_object=so, lun=lun_spec.lun_index)
        logger.log(
            f"{log_prefix} Re-attached LUN {new_lun.lun} -> {lun_spec.target_wwn}/tpg{lun_spec.tpg_tag}"
        )

        # Reconcile NodeACL MappedLUNs: when LIO auto_add_mapped_luns=1 (default) is active
        # on a multi-ACL TPG, `LUN(tpg, ...)` auto-maps the new LUN into EVERY NodeACL on the
        # TPG. Prune any unsolicited mappings for `lun_spec.lun_index` so one PC's writable
        # clone LUN never leaks into another PC's NodeACL, then restore desired mappings.
        wanted_by_wwn: dict[str, dict[int, LioMappedLunSpec]] = {}
        for ml_spec in lun_spec.mapped_luns:
            wanted_by_wwn.setdefault(ml_spec.initiator_wwn, {})[ml_spec.mapped_lun] = ml_spec

        for acl in list(getattr(tpg, "node_acls", [])):
            wwn = str(acl.node_wwn)
            wanted_for_acl = wanted_by_wwn.get(wwn, {})

            for ml in list(getattr(acl, "mapped_luns", [])):
                if _extract_mapped_tpg_lun_index(ml) != lun_spec.lun_index:
                    continue
                if int(ml.mapped_lun) not in wanted_for_acl and hasattr(ml, "delete"):
                    ml.delete()

            for mapped_idx, ml_spec in wanted_for_acl.items():
                existing_ml = None
                for ml in list(getattr(acl, "mapped_luns", [])):
                    if (
                        int(ml.mapped_lun) == mapped_idx
                        and _extract_mapped_tpg_lun_index(ml) == lun_spec.lun_index
                    ):
                        existing_ml = ml
                        break
                if existing_ml is not None:
                    try:
                        existing_ml.write_protect = ml_spec.write_protect
                    except Exception:
                        pass
                else:
                    _call_with_supported_kwargs(
                        rtslib_mod.MappedLUN,
                        acl,
                        mapped_lun=ml_spec.mapped_lun,
                        tpg_lun=lun_spec.lun_index,
                        write_protect=ml_spec.write_protect,
                    )


def parse_tgtadm_targets(output: str) -> list[TgtLunSpec]:
    """Parse `tgtadm --lld iscsi --op show --mode target` output into LUN descriptors."""
    luns: list[TgtLunSpec] = []
    cur_tid: int | None = None
    cur_iqn = ""
    cur_sessions: list[str] = []
    in_nexus = False
    cur_lun: int | None = None
    cur_backing = ""
    cur_scsi_id: str | None = None
    cur_scsi_sn: str | None = None

    def flush_lun() -> None:
        nonlocal cur_lun, cur_backing, cur_scsi_id, cur_scsi_sn
        if cur_tid is not None and cur_lun is not None and cur_backing and cur_backing != "None":
            luns.append(
                TgtLunSpec(
                    tid=cur_tid,
                    target_iqn=cur_iqn,
                    lun=cur_lun,
                    backing_store=cur_backing,
                    scsi_id=cur_scsi_id,
                    scsi_sn=cur_scsi_sn,
                    active_sessions=list(cur_sessions),
                )
            )
        cur_lun = None
        cur_backing = ""
        cur_scsi_id = None
        cur_scsi_sn = None

    for raw_line in output.splitlines():
        line = raw_line.strip()
        m_tgt = re.match(r"^Target\s+(\d+):\s+(\S+)", line)
        if m_tgt:
            flush_lun()
            cur_tid = int(m_tgt.group(1))
            cur_iqn = m_tgt.group(2)
            cur_sessions = []
            in_nexus = False
            continue

        if line.startswith("I_T nexus information:"):
            flush_lun()
            in_nexus = True
            continue
        if line.startswith("LUN information:") or line.startswith("Account information:") or line.startswith("ACL information:"):
            flush_lun()
            in_nexus = False
            continue

        if in_nexus and line.startswith("I_T nexus:"):
            cur_sessions.append(line)
            continue

        m_lun = re.match(r"^LUN:\s+(\d+)", line)
        if m_lun:
            flush_lun()
            cur_lun = int(m_lun.group(1))
            continue

        if cur_lun is not None:
            if line.startswith("Backing store path:"):
                cur_backing = line.split(":", 1)[1].strip()
            elif line.startswith("SCSI ID:"):
                cur_scsi_id = line.split(":", 1)[1].strip()
            elif line.startswith("SCSI SN:"):
                cur_scsi_sn = line.split(":", 1)[1].strip()

    flush_lun()
    return luns


def _refresh_clone_via_tgt(
    cfg: OrchestratorConfig,
    clone_lv: str,
    logger: RunLogger,
) -> StepResult | None:
    """
    If `tgtd` (`tgtadm`) exposes `clone_lv`, check active I_T nexus sessions,
    detach LUN, recreate LVM thin snapshot, and re-add LUN with original SCSI ID/SN.
    Returns None if `tgtadm` is absent or does not reference `clone_lv`.
    """
    if not shutil.which("tgtadm"):
        return None
    res = run_capture(["tgtadm", "--lld", "iscsi", "--op", "show", "--mode", "target"], timeout=30)
    if res.returncode != 0:
        return None

    target_ids = clone_dev_identities(cfg.vg, clone_lv)
    matched = [
        spec
        for spec in parse_tgtadm_targets(res.stdout)
        if target_ids & canonical_dev_identities(spec.backing_store)
    ]
    if not matched:
        return None

    busy = [f"{s.target_iqn} ({len(s.active_sessions)} session(s))" for s in matched if s.active_sessions]
    if busy:
        detail = "; ".join(busy)
        logger.log(f"[CLONE] SKIP {cfg.vg}/{clone_lv}: active tgt iSCSI session(s): {detail}")
        return StepResult(clone_lv, "SKIPPED", f"Active tgt session: {detail}")

    if cfg.dry_run:
        tids = ", ".join(f"tid={s.tid}/lun={s.lun}" for s in matched)
        logger.log(
            f"[DRY-RUN] Clone {cfg.vg}/{clone_lv} is idle in tgt ({tids}); "
            "would detach LUN, recreate thin snapshot, and re-add LUN."
        )
        return StepResult(clone_lv, "DRY_RUN", f"Idle in tgt ({tids})")

    detached: list[TgtLunSpec] = []
    lvm_err: BaseException | None = None
    restore_errors: list[str] = []

    try:
        for spec in matched:
            del_res = run_capture(
                [
                    "tgtadm",
                    "--lld",
                    "iscsi",
                    "--op",
                    "delete",
                    "--mode",
                    "logicalunit",
                    "--tid",
                    str(spec.tid),
                    "--lun",
                    str(spec.lun),
                ],
                timeout=30,
            )
            if del_res.returncode != 0:
                raise RuntimeError(
                    f"tgtadm delete LUN tid={spec.tid} lun={spec.lun} failed: "
                    f"{(del_res.stderr or del_res.stdout).strip()}"
                )
            detached.append(spec)
        udev_settle()
        recreate_thin_snapshot(cfg.vg, cfg.master_lv, clone_lv, logger, dry_run=False)
    except BaseException as exc:
        lvm_err = exc
    finally:
        if get_lv_info(cfg.vg, clone_lv) is not None:
            for spec in detached:
                backing_dev = _normalize_clone_backing_dev(spec.backing_store, cfg.vg, clone_lv)
                add_res = run_capture(
                    [
                        "tgtadm",
                        "--lld",
                        "iscsi",
                        "--op",
                        "new",
                        "--mode",
                        "logicalunit",
                        "--tid",
                        str(spec.tid),
                        "--lun",
                        str(spec.lun),
                        "--backing-store",
                        backing_dev,
                    ],
                    timeout=30,
                )
                if add_res.returncode != 0:
                    restore_errors.append(
                        f"tid={spec.tid}/lun={spec.lun}: {(add_res.stderr or add_res.stdout).strip()}"
                    )
                    continue
                params: list[str] = []
                if spec.scsi_id:
                    params.append(f"scsi_id={spec.scsi_id}")
                if spec.scsi_sn:
                    params.append(f"scsi_sn={spec.scsi_sn}")
                if params:
                    run_capture(
                        [
                            "tgtadm",
                            "--lld",
                            "iscsi",
                            "--op",
                            "update",
                            "--mode",
                            "logicalunit",
                            "--tid",
                            str(spec.tid),
                            "--lun",
                            str(spec.lun),
                            "--params",
                            ",".join(params),
                        ],
                        timeout=30,
                    )

    if lvm_err is not None:
        if isinstance(lvm_err, (KeyboardInterrupt, SystemExit)):
            raise lvm_err
        extra = f" (restore errors: {'; '.join(restore_errors)})" if restore_errors else ""
        return StepResult(clone_lv, "FAILED", f"{lvm_err}{extra}")
    if restore_errors:
        return StepResult(clone_lv, "FAILED", f"tgt restore failed: {'; '.join(restore_errors)}")

    return StepResult(clone_lv, "OK", "Refreshed & re-attached tgt LUN")


def refresh_single_clone(
    cfg: OrchestratorConfig,
    clone_lv: str,
    logger: RunLogger,
    rtslib_mod: Any | None,
    defer_lio_save: bool = False,
) -> StepResult:
    """Refresh one LVM thin clone cleanly across LIO, tgt, or standalone LVM."""
    if rtslib_mod is not None and Path("/sys/kernel/config/target").is_dir():
        lio_res = _refresh_clone_via_lio(
            cfg,
            clone_lv,
            logger,
            rtslib_mod,
            defer_lio_save=defer_lio_save,
        )
        if lio_res is not None:
            return lio_res

    tgt_res = _refresh_clone_via_tgt(cfg, clone_lv, logger)
    if tgt_res is not None:
        return tgt_res

    # Standalone LVM (no iSCSI target currently referencing this clone)
    lv_info = get_lv_info(cfg.vg, clone_lv)
    if lv_info is not None and lv_info.is_open:
        logger.log(
            f"[CLONE] SKIP {cfg.vg}/{clone_lv}: LV is open (attr={lv_info.attr}) by an "
            "unrecognized holder (not LIO/tgt). Will not disrupt active consumer."
        )
        return StepResult(clone_lv, "SKIPPED", f"LV open externally (attr={lv_info.attr})")

    if cfg.dry_run:
        recreate_thin_snapshot(cfg.vg, cfg.master_lv, clone_lv, logger, dry_run=True)
        return StepResult(clone_lv, "DRY_RUN", "Idle standalone LVM thin snapshot")

    try:
        recreate_thin_snapshot(cfg.vg, cfg.master_lv, clone_lv, logger, dry_run=False)
    except Exception as exc:
        return StepResult(clone_lv, "FAILED", str(exc))

    logger.log(f"[CLONE] Refreshed standalone LVM thin snapshot {cfg.vg}/{clone_lv}.")
    return StepResult(clone_lv, "OK", "Refreshed LVM thin snapshot")


def refresh_all_clones(
    cfg: OrchestratorConfig,
    logger: RunLogger,
    defer_lio_save: bool = False,
    allow_dry_run_lio_open: bool = False,
) -> list[StepResult]:
    logger.log(f"=== [Phase 3] Refreshing LVM thin clones: {', '.join(cfg.clones)} ===")
    if allow_dry_run_lio_open:
        verify_master_quiescent(cfg, allow_dry_run_lio_open=True)
    else:
        verify_master_quiescent(cfg)

    rtslib_mod = _import_rtslib()
    results: list[StepResult] = []
    for clone_lv in cfg.clones:
        results.append(
            refresh_single_clone(
                cfg,
                clone_lv,
                logger,
                rtslib_mod,
                defer_lio_save=defer_lio_save,
            )
        )
    return results


# ---------------------------------------------------------------------------
# Main Orchestration Flow & CLI
# ---------------------------------------------------------------------------


def parse_only_phases(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    valid = {"hoyo", "steam", "fco", "clones"}
    chosen = {p.strip().lower() for p in raw.split(",") if p.strip()}
    unknown = chosen - valid
    if unknown:
        raise ValueError(
            f"Unknown phase(s): {', '.join(sorted(unknown))}. Valid: {', '.join(sorted(valid))}."
        )
    return chosen


def parse_bool_flag(
    raw: str | None,
    *,
    default: bool = True,
    name: str = ENV_AUTO_REFRESH_CLONES,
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


def resolve_run_clones(
    only_set: set[str] | None,
    cli_refresh_clones: bool | None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """
    Determine whether Phase 3 (LVM thin-clone refresh) should run.

    Precedence:
      1. Explicit CLI flag (`--skip-clones` / `--no-refresh-clones` -> False,
         `--refresh-clones` -> True).
      2. Explicit `--only` / `--refresh-only` phase selection.
      3. `AUTO_REFRESH_CLONES` environment variable (default True).
    """
    if cli_refresh_clones is False:
        return False
    if cli_refresh_clones is True:
        return True
    if only_set is not None:
        return "clones" in only_set
    source_env = os.environ if env is None else env
    return parse_bool_flag(
        source_env.get(ENV_AUTO_REFRESH_CLONES),
        default=True,
        name=ENV_AUTO_REFRESH_CLONES,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Unified NAS game updater (HoYoPlay + SteamLibrary + FC Online via tiny10) "
            "and iSCSI-safe LVM thin-clone refresher. Automatic clone refresh defaults to "
            f"enabled and can be toggled via {ENV_AUTO_REFRESH_CLONES}=true|false "
            "(e.g. in /etc/default/nas-game-updater) or CLI flags."
        )
    )
    parser.add_argument("--vg", default=DEFAULT_VG, help=f"LVM volume group (default: {DEFAULT_VG})")
    parser.add_argument(
        "--master-lv",
        default=DEFAULT_MASTER_LV,
        help=f"Master thin LV name (default: {DEFAULT_MASTER_LV})",
    )
    parser.add_argument(
        "--thinpool",
        default=DEFAULT_THINPOOL_LV,
        help=f"Thin pool LV name for free-space guard (default: {DEFAULT_THINPOOL_LV})",
    )
    parser.add_argument(
        "--clones",
        default=",".join(DEFAULT_CLONES),
        help=f"Comma-separated thin clone LV names to refresh (default: {','.join(DEFAULT_CLONES)})",
    )
    parser.add_argument(
        "--mount-dir",
        default=DEFAULT_MOUNT_DIR,
        help=f"Temporary Linux host mountpoint for master LV (default: {DEFAULT_MOUNT_DIR})",
    )
    parser.add_argument(
        "--hoyo-subdir",
        default=DEFAULT_HOYO_SUBDIR,
        help=f"HoYo games folder inside master LV (default: {DEFAULT_HOYO_SUBDIR})",
    )
    parser.add_argument(
        "--steam-subdir",
        default=DEFAULT_STEAM_SUBDIR,
        help=f"SteamLibrary folder inside master LV (default: {DEFAULT_STEAM_SUBDIR})",
    )
    parser.add_argument(
        "--vm-name",
        default=DEFAULT_VM_NAME,
        help=f"Incus Windows updater VM name for FCO (default: {DEFAULT_VM_NAME})",
    )
    parser.add_argument(
        "--run-as",
        default=resolve_default_run_as(),
        help="Non-root Linux user for HoYo, SteamCMD, and Incus (default: nasuser)",
    )
    parser.add_argument(
        "--steam-user",
        default=os.environ.get("STEAM_USER") or "auto",
        help="SteamCMD account name or 'auto' to use cached SteamCMD login (default: auto)",
    )
    parser.add_argument(
        "--only",
        help="Run only comma-separated subset of phases: hoyo,steam,fco,clones",
    )
    parser.add_argument("--skip-hoyo", action="store_true", help="Skip HoYoPlay updates")
    parser.add_argument("--skip-steam", action="store_true", help="Skip SteamLibrary updates")
    parser.add_argument("--skip-fco", action="store_true", help="Skip FC Online VM update")
    clone_group = parser.add_mutually_exclusive_group()
    clone_group.add_argument(
        "--refresh-clones",
        dest="refresh_clones",
        action="store_const",
        const=True,
        default=None,
        help=(
            "Refresh LVM thin clones even if AUTO_REFRESH_CLONES=false is configured "
            "(default follows AUTO_REFRESH_CLONES, which defaults to true)"
        ),
    )
    clone_group.add_argument(
        "--skip-clones",
        "--no-refresh-clones",
        dest="refresh_clones",
        action="store_const",
        const=False,
        help=(
            "Skip refreshing LVM thin clones (overrides AUTO_REFRESH_CLONES=true)"
        ),
    )
    parser.add_argument(
        "--refresh-only",
        action="store_true",
        help="Shorthand for --only clones (refresh idle PC clones without running game updaters)",
    )
    parser.add_argument(
        "--no-fstrim",
        action="store_true",
        help="Skip fstrim before unmounting lv_game_master",
    )
    parser.add_argument(
        "--no-refresh-on-error",
        action="store_true",
        help="Skip clone refresh if any game updater reported an error",
    )
    parser.add_argument(
        "--max-pool-data-pct",
        type=float,
        default=DEFAULT_MAX_POOL_DATA_PCT,
        help=f"Abort updates if thin pool Data%% >= threshold (default: {DEFAULT_MAX_POOL_DATA_PCT})",
    )
    parser.add_argument(
        "--max-pool-meta-pct",
        type=float,
        default=DEFAULT_MAX_POOL_META_PCT,
        help=f"Abort updates if thin pool Meta%% >= threshold (default: {DEFAULT_MAX_POOL_META_PCT})",
    )
    parser.add_argument(
        "--lock-file",
        default=DEFAULT_LOCK_FILE,
        help=f"Lock file preventing overlapping runs (default: {DEFAULT_LOCK_FILE})",
    )
    parser.add_argument(
        "--log-dir",
        default=str(SCRIPT_DIR / "logs"),
        help=f"Directory for timestamped run logs (default: {SCRIPT_DIR / 'logs'})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check preconditions, LVM state, VM state, and iSCSI sessions without modifying anything",
    )
    return parser


def orchestrate(cfg: OrchestratorConfig, logger: RunLogger) -> int:
    """Execute the full serialized update + clone refresh workflow."""
    start_ts = time.monotonic()
    logger.log(
        f"Starting NAS game update orchestration "
        f"(vg={cfg.vg}, master={cfg.master_lv}, vm={cfg.vm_name}, "
        f"run_as={cfg.run_as_user}, auto_refresh_clones={cfg.run_clones}, "
        f"dry_run={cfg.dry_run})"
    )

    if not cfg.dry_run and os.geteuid() != 0:
        logger.log(
            "[ERROR] Must run as root (via sudo or systemd service) so LVM, mount, and iSCSI "
            "operations succeed. HoYo, SteamCMD, and Incus drop privileges to "
            f"'{cfg.run_as_user}' automatically."
        )
        return 1

    # Global pre-flight checks
    try:
        check_thinpool_headroom(cfg, logger)
        vm_state = get_incus_vm_state(cfg.vm_name, cfg.run_as_user)
        logger.log(f"[PREFLIGHT] Incus VM '{cfg.vm_name}' state: {vm_state}")
        if vm_state != "STOPPED":
            raise SafetyAbortError(
                f"VM '{cfg.vm_name}' is '{vm_state}' (expected 'STOPPED'). Aborting."
            )
    except SafetyAbortError as exc:
        logger.log(f"[ABORT] {exc}")
        return 1

    update_results: list[StepResult] = []
    clone_results: list[StepResult] = []
    had_fatal_error = False

    any_phase = cfg.run_hoyo or cfg.run_steam or cfg.run_fco or cfg.run_clones
    if not any_phase:
        logger.log("[INFO] All phases are disabled; skipping master quiesce and update work.")
    else:
        try:
            with MasterIscsiQuiesce(cfg, logger) as master_iscsi:
                # Phase 1: Host-mounted updates (HoYo + Steam in one single mount/unmount cycle)
                need_host_mount = cfg.run_hoyo or cfg.run_steam
                if need_host_mount:
                    if cfg.dry_run:
                        if cfg.run_hoyo:
                            logger.log(
                                f"[DRY-RUN] Would mount {cfg.master_dev_path} -> {cfg.mount_dir} and update "
                                f"HoYo games in {cfg.mount_dir / cfg.hoyo_subdir}"
                            )
                            update_results.append(StepResult("HoYo", "DRY_RUN", cfg.hoyo_subdir))
                        if cfg.run_steam:
                            logger.log(
                                f"[DRY-RUN] Would update Steam games in {cfg.mount_dir / cfg.steam_subdir} "
                                f"(steam-user={cfg.steam_user})"
                            )
                            update_results.append(StepResult("Steam", "DRY_RUN", cfg.steam_subdir))
                    else:
                        try:
                            with MasterVolumeMount(cfg, logger) as mnt:
                                if cfg.run_hoyo:
                                    update_results.append(run_hoyo_update(cfg, mnt, logger))
                                if cfg.run_steam:
                                    update_results.append(run_steam_update(cfg, mnt, logger))
                        except Exception as exc:
                            had_fatal_error = True
                            logger.log(f"[ERROR] Phase 1 host mount/update failed: {exc}")
                            update_results.append(StepResult("Phase1-Mount", "FAILED", str(exc)))

                # Phase 2: Windows VM update (FC Online via tiny10)
                if cfg.run_fco:
                    if had_fatal_error:
                        logger.log("[WARN] Skipping Phase 2 (FCO) because Phase 1 mount/teardown failed.")
                        update_results.append(StepResult("FCO", "SKIPPED", "Skipped after Phase 1 mount error"))
                    elif cfg.dry_run:
                        logger.log(
                            f"[DRY-RUN] Would run {cfg.repo_dir / 'fco' / 'update-fco.sh'} for VM '{cfg.vm_name}'"
                        )
                        update_results.append(StepResult("FCO", "DRY_RUN", f"VM {cfg.vm_name}"))
                    else:
                        try:
                            update_results.append(run_fco_update(cfg, logger))
                        except Exception as exc:
                            had_fatal_error = True
                            logger.log(f"[ERROR] Phase 2 (FCO) aborted: {exc}")
                            update_results.append(StepResult("FCO", "FAILED", str(exc)))

                any_update_failed = had_fatal_error or any(r.status == "FAILED" for r in update_results)

                # Phase 3: Refresh the 3 LVM thin clones (only if master is quiescent!)
                if cfg.run_clones:
                    if any_update_failed and not cfg.refresh_on_partial_error:
                        logger.log(
                            "[WARN] Skipping clone refresh because --no-refresh-on-error is set and an update failed."
                        )
                        for c in cfg.clones:
                            clone_results.append(StepResult(c, "SKIPPED", "Skipped due to updater error"))
                    else:
                        try:
                            if master_iscsi.has_detached or master_iscsi.dry_run_would_detach:
                                clone_results = refresh_all_clones(
                                    cfg,
                                    logger,
                                    defer_lio_save=master_iscsi.has_detached,
                                    allow_dry_run_lio_open=master_iscsi.dry_run_would_detach,
                                )
                            else:
                                clone_results = refresh_all_clones(cfg, logger)
                            if any(r.status == "OK" for r in clone_results):
                                master_iscsi.mark_lio_save_needed()
                        except Exception as exc:
                            had_fatal_error = True
                            logger.log(f"[ERROR] Phase 3 clone refresh aborted: {exc}")
                            for c in cfg.clones:
                                clone_results.append(StepResult(c, "FAILED", str(exc)))
                else:
                    logger.log("=== [Phase 3] Skipping LVM thin-clone refresh (disabled by config/CLI) ===")
        except SafetyAbortError as exc:
            logger.log(f"[ABORT] {exc}")
            return 1
        except Exception as exc:
            had_fatal_error = True
            logger.log(f"[ERROR] Master LIO iSCSI quiesce/restore error: {exc}")

    # Post-run thin pool status
    try:
        check_thinpool_headroom(cfg, logger)
    except SafetyAbortError as exc:
        logger.log(f"[WARN] Post-run thin pool warning: {exc}")

    elapsed = int(time.monotonic() - start_ts)
    logger.log("================ RUN SUMMARY ================")
    for r in update_results:
        logger.log(f"  Updater | {r.name:<14} | {r.status:<8} | {r.detail}")
    for r in clone_results:
        logger.log(f"  Clone   | {r.name:<14} | {r.status:<8} | {r.detail}")
    logger.log(f"Finished in {elapsed}s.")
    logger.log("=============================================")

    any_update_failed = had_fatal_error or any(r.status == "FAILED" for r in update_results)
    any_clone_failed = any(r.status == "FAILED" for r in clone_results)
    return 1 if (any_update_failed or any_clone_failed) else 0


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        only_set = parse_only_phases("clones" if args.refresh_only else args.only)
        run_clones = resolve_run_clones(only_set, args.refresh_clones)
    except ValueError as exc:
        parser.error(str(exc))

    clones = tuple(c.strip() for c in args.clones.split(",") if c.strip())
    if not clones:
        parser.error("--clones must specify at least one LV name.")

    def phase_enabled(name: str, skip_flag: bool) -> bool:
        if skip_flag:
            return False
        return True if only_set is None else (name in only_set)

    cfg = OrchestratorConfig(
        vg=args.vg,
        master_lv=args.master_lv,
        thinpool_lv=args.thinpool,
        clones=clones,
        mount_dir=Path(args.mount_dir),
        hoyo_subdir=args.hoyo_subdir,
        steam_subdir=args.steam_subdir,
        vm_name=args.vm_name,
        run_as_user=args.run_as,
        steam_user=args.steam_user,
        lock_file=Path(args.lock_file),
        log_dir=Path(args.log_dir),
        max_pool_data_pct=args.max_pool_data_pct,
        max_pool_meta_pct=args.max_pool_meta_pct,
        run_hoyo=phase_enabled("hoyo", args.skip_hoyo),
        run_steam=phase_enabled("steam", args.skip_steam),
        run_fco=phase_enabled("fco", args.skip_fco),
        run_clones=run_clones,
        run_fstrim=not args.no_fstrim,
        refresh_on_partial_error=not args.no_refresh_on_error,
        dry_run=args.dry_run,
    )

    lock = ExclusiveLock(cfg.lock_file)
    if not lock.acquire():
        print(
            f"[INFO] Another nas-game-updater run holds {lock.active_path}. Skipping overlapping run.",
            flush=True,
        )
        return 0

    logger = RunLogger(cfg.log_dir, retention=cfg.log_retention, owner_user=cfg.run_as_user)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    has_sighup = hasattr(signal, "SIGHUP")
    prev_sighup = signal.getsignal(signal.SIGHUP) if has_sighup else None
    install_sighup = has_sighup and prev_sighup != signal.SIG_IGN

    def _handle_term_signal(signum, _frame):  # pragma: no cover - signal path
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _handle_term_signal)
    if install_sighup:
        signal.signal(signal.SIGHUP, _handle_term_signal)
    try:
        log_path = logger.open()
        if log_path is not None:
            logger.log(f"[LOG] Writing full output to {log_path}")
        return orchestrate(cfg, logger)
    except KeyboardInterrupt:
        logger.log("[WARN] Interrupted by signal.")
        return 130
    except SystemExit as exc:
        logger.log(f"[WARN] Terminated by signal/exit (code={exc.code}).")
        raise
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        if install_sighup and prev_sighup is not None:
            signal.signal(signal.SIGHUP, prev_sighup)
        logger.close()
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
