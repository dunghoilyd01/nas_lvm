#!/usr/bin/env python3
"""
Unified NAS Game Auto-Updater (`update_all_games.py`)
=====================================================
Orchestrates game library updates on `vg_raid0/lv_game_master` safely in strict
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

  Post-Update Clone Refresh (delegated to `refresh_clones.py` + `clone_serving.py`):
    - Verifies tiny10 is STOPPED and lv_game_master is closed/unmounted.
    - Refreshes any IDLE clones (no client connected), while safely skipping any
      clone that currently has a client session connected.
    - Supports split schedules (HoYo, Steam, FCO/VM) with `--refresh-clones-if-changed`,
      `--lock-wait`, and isolated `--log-prefix` retention.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import importlib
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import sys
import tempfile
import time
from typing import Any

# Avoid writing root-owned __pycache__/*.pyc inside the user's repo when invoked via sudo/systemd
if os.geteuid() == 0:
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import clone_serving as cs
import nas_common as nc

mcc: Any = nc.LazyModuleProxy("merge_clone_changes")
rc_mod: Any = nc.LazyModuleProxy("refresh_clones")
wr: Any = nc.LazyModuleProxy("win_redirects")

DEFAULT_VG = nc.DEFAULT_VG
DEFAULT_MASTER_LV = nc.DEFAULT_MASTER_LV
DEFAULT_THINPOOL_LV = nc.DEFAULT_THINPOOL_LV
DEFAULT_CLONES = nc.DEFAULT_CLONES
DEFAULT_MOUNT_DIR = nc.DEFAULT_MOUNT_DIR
DEFAULT_HOYO_SUBDIR = nc.DEFAULT_HOYO_SUBDIR
DEFAULT_STEAM_SUBDIR = nc.DEFAULT_STEAM_SUBDIR
DEFAULT_GARENA_SUBDIR = nc.DEFAULT_GARENA_SUBDIR
DEFAULT_VM_NAME = nc.DEFAULT_VM_NAME
DEFAULT_RUN_AS = nc.DEFAULT_RUN_AS
DEFAULT_LOCK_FILE = nc.DEFAULT_LOCK_FILE
DEFAULT_MAX_POOL_DATA_PCT = nc.DEFAULT_MAX_POOL_DATA_PCT
DEFAULT_MAX_POOL_META_PCT = nc.DEFAULT_MAX_POOL_META_PCT
DEFAULT_LOG_RETENTION = nc.DEFAULT_LOG_RETENTION
ENV_AUTO_REFRESH_CLONES = "AUTO_REFRESH_CLONES"
CHANGED_EXIT_CODE = 20
_LOG_PREFIX_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_KPARTX_DETACH_ATTEMPTS = 6
_KPARTX_DETACH_DELAY_SEC = 2.0


@dataclass
class OrchestratorConfig:
    repo_dir: Path = SCRIPT_DIR
    vg: str = DEFAULT_VG
    master_lv: str = DEFAULT_MASTER_LV
    thinpool_lv: str = DEFAULT_THINPOOL_LV
    clones: tuple[str, ...] = DEFAULT_CLONES
    mount_dir: Path = Path(DEFAULT_MOUNT_DIR)
    hoyo_subdir: str = field(default_factory=nc.resolve_default_hoyo_subdir)
    agl_subdir: str = field(default_factory=nc.resolve_default_agl_subdir)
    steam_subdir: str = field(default_factory=nc.resolve_default_steam_subdir)
    garena_subdir: str = field(default_factory=nc.resolve_default_garena_subdir)
    vm_name: str = DEFAULT_VM_NAME
    run_as_user: str = field(default_factory=nc.resolve_default_run_as)
    steam_user: str = field(
        default_factory=lambda: nc.resolve_env_value("STEAM_USER", "auto")
    )
    lock_file: Path = Path(DEFAULT_LOCK_FILE)
    log_dir: Path = SCRIPT_DIR / "logs"
    log_retention: int = DEFAULT_LOG_RETENTION
    max_pool_data_pct: float = DEFAULT_MAX_POOL_DATA_PCT
    max_pool_meta_pct: float = DEFAULT_MAX_POOL_META_PCT
    run_hoyo: bool = True
    run_agl: bool = False
    run_steam: bool = True
    run_garena: bool = False
    run_fco: bool = True
    run_clones: bool = True
    clones_only_if_changed: bool = False
    run_fstrim: bool = True
    refresh_on_partial_error: bool = True
    dry_run: bool = False
    python_bin: str = field(default_factory=lambda: sys.executable or "/usr/bin/python3")
    maintenance_state_dir: Path | None = None
    storage_backend: str = field(default_factory=nc.resolve_default_storage_backend)
    fco_backend: str = field(default_factory=nc.resolve_default_fco_backend)

    @property
    def master_dev_path(self) -> str:
        return nc.volume_dev_path(self.vg, self.master_lv, backend=self.storage_backend)


# ---------------------------------------------------------------------------
# Phase 1: Dynamic NTFS Mount Context Manager (Direct, MBR, or GPT)
# ---------------------------------------------------------------------------


def probe_blkid_type(dev_path: str) -> str:
    res = nc.run_capture(["blkid", "-o", "value", "-s", "TYPE", dev_path], timeout=15)
    if res.returncode != 0:
        return ""
    return res.stdout.strip().lower()


def get_blockdev_size(dev_path: str) -> int:
    res = nc.run_capture(["blockdev", "--getsize64", dev_path], timeout=15)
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


_KPARTX_DM_UUID_RE = re.compile(r"^part\d+-")


def _dm_map_name(dev_path: str) -> str:
    """Return the device-mapper name backing `dev_path` (for example vg-lv), or '' for non-DM devices."""
    real_name = Path(os.path.realpath(dev_path)).name
    name = nc.read_text_safe(Path("/sys/block") / real_name / "dm" / "name")
    if name:
        return name
    res = nc.run_capture(
        ["dmsetup", "info", "-c", "--noheadings", "-o", "name", dev_path], timeout=15
    )
    if res.returncode == 0:
        return res.stdout.strip()
    return ""


def _kpartx_parent_prefixes(dev_path: str) -> list[str]:
    """Candidate kpartx map prefixes for LVM DM devices or non-DM devices (e.g. ZFS ZVOLs)."""
    parent = _dm_map_name(dev_path)
    if parent:
        return [parent]
    prefixes: list[str] = []
    for candidate in (Path(dev_path).name, Path(os.path.realpath(dev_path)).name):
        cleaned = candidate.strip()
        if cleaned and cleaned not in prefixes:
            prefixes.append(cleaned)
    return prefixes


def _is_kpartx_holder(name: str, kernel_name: str, prefixes: Sequence[str]) -> bool:
    if any(re.match(rf"^{re.escape(prefix)}(?:p)?\d+$", name) for prefix in prefixes):
        return True
    if kernel_name:
        dm_uuid = nc.read_text_safe(Path("/sys/block") / kernel_name / "dm" / "uuid")
        if dm_uuid and _KPARTX_DM_UUID_RE.match(dm_uuid):
            return True
    return False


def _kpartx_map_names(master_dev: str) -> list[str]:
    """Names of kpartx partition maps directly layered on `master_dev`."""
    prefixes = _kpartx_parent_prefixes(master_dev)
    if not prefixes:
        return []
    return [
        name
        for name, kernel_name in nc.find_sysfs_dm_holders(master_dev)
        if _is_kpartx_holder(name, kernel_name, prefixes)
    ]


def detach_kpartx_maps(master_dev: str) -> tuple[bool, str]:
    """Remove kpartx partition maps individually, retrying until no progress remains.

    ``kpartx -d`` stops at the first busy partition map and leaves every later map
    attached. One transiently busy partition therefore aborts teardown and keeps the
    master LV open, which blocks all later mounts. Removing maps one at a time lets
    idle maps detach, and repeated passes resolve parent/child dependency order.
    """
    pending = _kpartx_map_names(master_dev)
    if not pending:
        return True, ""
    last_err = ""
    for _ in range(len(pending) + 1):
        progressed = False
        for name in list(pending):
            res = nc.run_capture(["dmsetup", "remove", name], timeout=30)
            if res.returncode == 0:
                pending.remove(name)
                progressed = True
            else:
                last_err = (res.stderr or res.stdout).strip()
        if not pending:
            nc.udev_settle()
            return True, ""
        if not progressed:
            break
    nc.udev_settle()
    if not _kpartx_map_names(master_dev):
        # Maps vanished between inspection and removal (for example a udev-triggered
        # cleanup); the desired end state is already reached.
        return True, ""
    remaining = ", ".join(pending) if pending else "unknown partition map(s)"
    detail = f" ({last_err})" if last_err else ""
    return False, f"still in use: {remaining}{detail}"


def _are_stale_kpartx_maps(master_dev: str, holders: nc.OpenLvHolders) -> bool:
    """True when the only detected holders are stale kpartx partition maps."""
    if not holders.dm_holders:
        return False
    if (
        holders.mounts
        or holders.loop_devs
        or holders.lio_backstores
        or holders.tgt_luns
        or holders.processes
    ):
        return False
    prefixes = _kpartx_parent_prefixes(master_dev)
    if not prefixes:
        return False
    return all(
        _is_kpartx_holder(name, kernel_name, prefixes)
        for name, kernel_name in holders.dm_holders
    )


def detect_ntfs_driver() -> tuple[str, str]:
    """Return (mount_type, extra_mount_opts) preferring kernel ntfs3 over ntfs-3g."""
    try:
        fs_list = Path("/proc/filesystems").read_text(encoding="utf-8", errors="replace")
    except OSError:
        fs_list = ""

    if not re.search(r"\bntfs3\b", fs_list):
        if shutil.which("modprobe"):
            nc.run_capture(["modprobe", "ntfs3"], timeout=15)
            try:
                fs_list = Path("/proc/filesystems").read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                fs_list = ""

    if re.search(r"\bntfs3\b", fs_list):
        return "ntfs3", "iocharset=utf8,noatime"
    if shutil.which("mount.ntfs-3g") or shutil.which("ntfs-3g"):
        return "ntfs-3g", "noatime,big_writes"
    raise RuntimeError(
        "Neither Linux kernel 'ntfs3' nor 'ntfs-3g' is available to mount NTFS."
    )


def block_device_supports_discard(
    dev_path: str | None,
    sys_class_block: Path = Path("/sys/class/block"),
) -> bool:
    """
    Return False only when Linux sysfs explicitly reports `discard_max_bytes == 0`
    for `dev_path` (e.g. LVM `dm-cache` over spinning HDD RAID, where `fstrim`
    always fails with `the discard operation is not supported`).
    Defaults to True when sysfs cannot be inspected (such as in mocked unit tests).
    """
    if not dev_path:
        return True
    try:
        resolved = Path(os.path.realpath(dev_path))
    except OSError:
        return True
    kname = resolved.name
    if not kname:
        return True
    for candidate in (
        sys_class_block / kname / "queue" / "discard_max_bytes",
        sys_class_block / kname / "../queue/discard_max_bytes",
    ):
        try:
            raw = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if raw.isdigit():
            return int(raw) > 0
    return True


def sync_filesystem_cmd(mount_dir: Path) -> None:
    """
    Flush dirty pages only for the filesystem mounted at `mount_dir` (`sync -f`)
    so unrelated disks/VMs on HDD NAS hosts are not stalled; falls back to global
    `sync` if `sync -f` is unsupported.
    """
    res = nc.run_capture(["sync", "-f", str(mount_dir)], timeout=120)
    if res.returncode != 0:
        nc.run_capture(["sync"], timeout=120)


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

    def __init__(
        self,
        cfg: OrchestratorConfig,
        logger: nc.RunLogger,
        *,
        read_only: bool = False,
        swap_win_links: bool | None = None,
    ) -> None:
        self.cfg = cfg
        self.logger = logger
        self.read_only = read_only
        self.mounted = False
        self.mapper_mode: str = "none"  # "direct" | "kpartx" | "losetup" | "none"
        self.loop_dev: str | None = None
        self.target_dev: str | None = None
        self.skip_fstrim_reason: str | None = None
        if swap_win_links is None:
            self.swap_win_links = (not read_only) and bool(getattr(cfg, "swap_win_links", True))
        else:
            self.swap_win_links = (not read_only) and bool(swap_win_links)
        self._win_links_active = False

    def __enter__(self) -> Path:
        master_dev = self.cfg.master_dev_path

        if nc.is_mountpoint(self.cfg.mount_dir):
            raise nc.SafetyAbortError(
                f"Mountpoint {self.cfg.mount_dir} is already mounted. "
                "Aborting to avoid interfering with an active manual session."
            )

        lv_info = nc.query_lv_info(
            self.cfg.vg, self.cfg.master_lv, backend=self.cfg.storage_backend
        )
        if lv_info is None:
            raise nc.SafetyAbortError(
                f"Master LV {self.cfg.vg}/{self.cfg.master_lv} does not exist."
            )
        if not lv_info.is_active:
            raise nc.SafetyAbortError(
                f"Master LV {self.cfg.vg}/{self.cfg.master_lv} is inactive (attr={lv_info.attr})."
            )
        mounted_kids = nc.find_mounted_children(master_dev)
        if mounted_kids:
            desc = ", ".join(f"{d}->{m}" for d, m in mounted_kids)
            raise nc.SafetyAbortError(
                f"Master LV {master_dev} already has mounted partition(s): {desc}"
            )
        if lv_info.is_open:
            try:
                holders = cs.inspect_lv_holders(
                    self.cfg.vg, self.cfg.master_lv, backend=self.cfg.storage_backend
                )
            except TypeError:
                holders = cs.inspect_lv_holders(self.cfg.vg, self.cfg.master_lv)
            if _are_stale_kpartx_maps(master_dev, holders):
                map_names = ", ".join(name for name, _kernel in holders.dm_holders)
                self.logger.log(
                    f"[MOUNT] Detected stale partition map(s) ({map_names}); "
                    "detaching them before mounting..."
                )
                detached, detach_err = detach_kpartx_maps(master_dev)
                if not detached:
                    raise nc.SafetyAbortError(
                        cs.format_open_lv_error(
                            self.cfg.vg,
                            self.cfg.master_lv,
                            lv_info.attr,
                            vm_name=self.cfg.vm_name,
                            holders=holders,
                        )
                        + f" Automatic detach failed: {detach_err}"
                    )
                lv_info = (
                    nc.query_lv_info(
                        self.cfg.vg, self.cfg.master_lv, backend=self.cfg.storage_backend
                    )
                    or lv_info
                )
                self.logger.log("[MOUNT] Stale partition maps detached cleanly.")
            if lv_info.is_open:
                raise nc.SafetyAbortError(
                    cs.format_open_lv_error(
                        self.cfg.vg,
                        self.cfg.master_lv,
                        lv_info.attr,
                        vm_name=self.cfg.vm_name,
                        holders=holders,
                    )
                )

        try:
            self.target_dev = self._expose_ntfs_device(master_dev)
            self.cfg.mount_dir.mkdir(parents=True, exist_ok=True)
            uid, gid, _home = nc.lookup_user_info(self.cfg.run_as_user)
            fs_driver, extra_opt = detect_ntfs_driver()
            access_mode = "ro" if self.read_only else "rw"
            opts = f"{access_mode},uid={uid},gid={gid},dmask=002,fmask=113"
            if extra_opt:
                opts = f"{opts},{extra_opt}"
            if fs_driver == "ntfs3" and not self.read_only and "prealloc" not in opts.split(","):
                opts = f"{opts},prealloc"

            self.logger.log(
                f"[MOUNT] Mounting {self.target_dev} -> {self.cfg.mount_dir} "
                f"(type={fs_driver}, mode={self.mapper_mode}, uid={uid}, gid={gid})"
            )
            res = nc.run_capture(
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
            if self.swap_win_links:
                wr.swap_in_mounted(
                    self.cfg.mount_dir,
                    base=getattr(self.cfg, "clone_state_dir", None),
                    run_as_user=self.cfg.run_as_user,
                    logger=self.logger,
                )
                self._win_links_active = True
            return self.cfg.mount_dir
        except BaseException:
            self._teardown(do_fstrim=False)
            raise

    def _expose_ntfs_device(self, master_dev: str) -> str:
        direct_type = probe_blkid_type(master_dev)
        if direct_type == "ntfs":
            self.mapper_mode = "direct"
            return master_dev

        # ZFS ZVOL with volmode=full exposes native kernel/udev partition nodes
        # (/dev/zvol/<pool>/<vol>-part1 -> /dev/zdNp1), avoiding kpartx completely.
        if master_dev.startswith("/dev/zvol/") or nc.is_zfs_backend(
            getattr(self.cfg, "storage_backend", None)
        ):
            native_parts: list[str] = []
            try:
                p_dev = Path(master_dev)
                native_parts.extend(
                    sorted(str(p) for p in p_dev.parent.glob(f"{p_dev.name}-part*"))
                )
            except OSError:
                pass
            if not native_parts:
                lsblk_res = nc.run_capture(["lsblk", "-nrpo", "NAME,TYPE", master_dev], timeout=15)
                if lsblk_res.returncode == 0:
                    master_ids = nc.canonical_dev_identities(master_dev)
                    for line in lsblk_res.stdout.splitlines():
                        cols = line.split()
                        if len(cols) >= 2 and cols[1] == "part":
                            if not (master_ids & nc.canonical_dev_identities(cols[0])):
                                native_parts.append(cols[0])
            chosen_native = select_largest_ntfs_partition(native_parts)
            if chosen_native:
                self.mapper_mode = "native"
                return chosen_native

        # Partitioned Windows disk (MBR or GPT): map child partitions cleanly
        if shutil.which("kpartx"):
            res = nc.run_capture(["kpartx", "-avs", master_dev], timeout=30)
            if res.returncode != 0:
                if nc.find_sysfs_dm_holders(master_dev):
                    self.mapper_mode = "kpartx"
                raise RuntimeError(
                    f"kpartx failed on {master_dev}: {(res.stderr or res.stdout).strip()}"
                )
            self.mapper_mode = "kpartx"
            nc.udev_settle()
            parts = parse_kpartx_output(res.stdout)
            if not parts:
                # Fallback: discover mapped partition devices via lsblk
                lsblk_res = nc.run_capture(["lsblk", "-nrpo", "NAME,TYPE", master_dev], timeout=15)
                if lsblk_res.returncode == 0:
                    master_ids = nc.canonical_dev_identities(master_dev)
                    for line in lsblk_res.stdout.splitlines():
                        cols = line.split()
                        if len(cols) >= 2 and cols[1] in ("part", "dm"):
                            if not (master_ids & nc.canonical_dev_identities(cols[0])):
                                parts.append(cols[0])
            chosen = select_largest_ntfs_partition(parts)
            if not chosen:
                raise RuntimeError(
                    f"No NTFS partition found on {master_dev} via kpartx (checked: {parts})."
                )
            return chosen

        if shutil.which("losetup"):
            res = nc.run_capture(
                ["losetup", "--find", "--show", "--partscan", master_dev], timeout=30
            )
            if res.returncode != 0:
                raise RuntimeError(
                    f"losetup --partscan failed on {master_dev}: {(res.stderr or res.stdout).strip()}"
                )
            self.loop_dev = res.stdout.strip()
            self.mapper_mode = "losetup"
            nc.udev_settle()
            parts = []
            lsblk_res = nc.run_capture(["lsblk", "-nrpo", "NAME,TYPE", self.loop_dev], timeout=15)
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
            if not self.read_only:
                if self._win_links_active:
                    try:
                        restore_res = wr.restore_out_mounted(
                            self.cfg.mount_dir,
                            base=getattr(self.cfg, "clone_state_dir", None),
                            logger=self.logger,
                        )
                        if restore_res.get("errors"):
                            errors.append(
                                "Windows link restore failed: " + "; ".join(restore_res["errors"])
                            )
                    except Exception as exc:
                        errors.append(f"Windows link restore error: {exc}")
                    finally:
                        self._win_links_active = False
                if do_fstrim and self.cfg.run_fstrim and shutil.which("fstrim"):
                    if self.skip_fstrim_reason:
                        self.logger.log(
                            f"[MOUNT] Skipping fstrim on {self.cfg.mount_dir} ({self.skip_fstrim_reason})."
                        )
                    elif not block_device_supports_discard(self.target_dev):
                        self.logger.log(
                            f"[MOUNT] Skipping fstrim on {self.cfg.mount_dir} "
                            "(underlying block device reports discard_max_bytes=0)."
                        )
                    else:
                        self.logger.log(f"[MOUNT] Trimming freed blocks on {self.cfg.mount_dir}...")
                        trim_res = nc.run_capture(["fstrim", "-v", str(self.cfg.mount_dir)], timeout=300)
                        if trim_res.returncode == 0:
                            out = trim_res.stdout.strip()
                            if out:
                                self.logger.log(f"[MOUNT] fstrim: {out}")
                        else:
                            self.logger.log(
                                f"[MOUNT] fstrim skipped/unsupported: {(trim_res.stderr or trim_res.stdout).strip()}"
                            )

                sync_filesystem_cmd(self.cfg.mount_dir)

            unmounted = False
            last_umount_err = ""
            for attempt in range(1, 4):
                res = nc.run_capture(["umount", str(self.cfg.mount_dir)], timeout=60)
                if res.returncode == 0 or not nc.is_mountpoint(self.cfg.mount_dir):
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
            nc.udev_settle()
            if self.mapper_mode == "kpartx":
                detached = False
                last_kpartx_err = ""
                for attempt in range(1, _KPARTX_DETACH_ATTEMPTS + 1):
                    res = nc.run_capture(["kpartx", "-dvs", self.cfg.master_dev_path], timeout=30)
                    if res.returncode == 0:
                        detached = True
                        break
                    last_kpartx_err = (res.stderr or res.stdout).strip()
                    self.logger.log(
                        f"[MOUNT] kpartx -dvs attempt {attempt}/{_KPARTX_DETACH_ATTEMPTS} "
                        f"busy ({last_kpartx_err}); retrying..."
                    )
                    if attempt < _KPARTX_DETACH_ATTEMPTS:
                        nc.udev_settle()
                        time.sleep(_KPARTX_DETACH_DELAY_SEC)
                if not detached:
                    self.logger.log(
                        "[MOUNT] kpartx could not detach all partition maps; "
                        "removing individual maps..."
                    )
                    detached, map_err = detach_kpartx_maps(self.cfg.master_dev_path)
                    if not detached:
                        last_kpartx_err = map_err or last_kpartx_err
                if detached:
                    self.mapper_mode = "none"
                    nc.udev_settle()
                else:
                    errors.append(
                        f"kpartx -dvs {self.cfg.master_dev_path} failed: {last_kpartx_err}"
                    )
            elif self.mapper_mode == "losetup" and self.loop_dev:
                detached = False
                last_loop_err = ""
                for attempt in range(1, 4):
                    res = nc.run_capture(["losetup", "-d", self.loop_dev], timeout=30)
                    if res.returncode == 0:
                        detached = True
                        break
                    last_loop_err = (res.stderr or res.stdout).strip()
                    self.logger.log(
                        f"[MOUNT] losetup -d {self.loop_dev} attempt {attempt}/3 busy ({last_loop_err}); retrying..."
                    )
                    nc.udev_settle()
                    time.sleep(1)
                if detached:
                    self.loop_dev = None
                    self.mapper_mode = "none"
                    nc.udev_settle()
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


def run_hoyo_update(cfg: OrchestratorConfig, mount_dir: Path, logger: nc.RunLogger) -> nc.StepResult:
    updater = cfg.repo_dir / "hoyo_sophon" / "hoyo_nas_updater.py"
    if not updater.is_file():
        return nc.StepResult("HoYo", "FAILED", f"Missing updater script: {updater}")

    hoyo_dir = resolve_case_insensitive_subdir(mount_dir, cfg.hoyo_subdir)
    if not hoyo_dir.is_dir():
        return nc.StepResult("HoYo", "FAILED", f"HoYo directory not found: {hoyo_dir}")

    logger.log(f"=== [Phase 1a] Updating HoYo games in {hoyo_dir} ===")
    cmd, env = nc.build_user_command(
        [
            cfg.python_bin,
            str(updater),
            "--changed-exit-code",
            str(CHANGED_EXIT_CODE),
            "--cli",
            str(hoyo_dir),
        ],
        run_as_user=cfg.run_as_user,
        extra_env={"PYTHONUNBUFFERED": "1"},
    )
    rc = nc.run_streaming(cmd, logger, prefix="[HoYo]", env=env)
    if rc == CHANGED_EXIT_CODE:
        return nc.StepResult("HoYo", "UPDATED", str(hoyo_dir))
    if rc == 0:
        return nc.StepResult("HoYo", "OK", str(hoyo_dir))
    return nc.StepResult("HoYo", "FAILED", f"Exit code {rc} ({hoyo_dir})")


def run_agl_update(cfg: OrchestratorConfig, mount_dir: Path, logger: nc.RunLogger) -> nc.StepResult:
    updater = cfg.repo_dir / "agl_nas" / "agl_nas_updater.py"
    if not updater.is_file():
        return nc.StepResult("AGL", "FAILED", f"Missing updater script: {updater}")

    agl_root = resolve_case_insensitive_subdir(mount_dir, cfg.agl_subdir)
    if not agl_root.is_dir():
        return nc.StepResult("AGL", "SKIPPED", f"AGL folder not found: {agl_root}")

    logger.log(f"=== [Phase 1e] Updating AGL games in {agl_root} ===")
    cmd, env = nc.build_user_command(
        [
            cfg.python_bin,
            str(updater),
            "--changed-exit-code",
            str(CHANGED_EXIT_CODE),
            "--cli",
            str(agl_root),
        ],
        run_as_user=cfg.run_as_user,
        extra_env={"PYTHONUNBUFFERED": "1"},
    )
    rc = nc.run_streaming(cmd, logger, prefix="[AGL]", env=env)
    if rc == CHANGED_EXIT_CODE:
        return nc.StepResult("AGL", "UPDATED", str(agl_root))
    if rc == 0:
        return nc.StepResult("AGL", "OK", str(agl_root))
    return nc.StepResult("AGL", "FAILED", f"Exit code {rc} ({agl_root})")


def run_steam_update(cfg: OrchestratorConfig, mount_dir: Path, logger: nc.RunLogger) -> nc.StepResult:
    updater = cfg.repo_dir / "steamcmd" / "update_steam_library.py"
    if not updater.is_file():
        return nc.StepResult("Steam", "FAILED", f"Missing updater script: {updater}")

    steam_dir = resolve_case_insensitive_subdir(mount_dir, cfg.steam_subdir)
    if not steam_dir.is_dir():
        return nc.StepResult("Steam", "FAILED", f"SteamLibrary directory not found: {steam_dir}")

    logger.log(
        f"=== [Phase 1b] Updating Steam games in {steam_dir} "
        f"(steam-user={cfg.steam_user}) ==="
    )
    extra_env = {"PYTHONUNBUFFERED": "1"}
    staging = nc.resolve_env_value("STEAM_DOWNLOAD_STAGING", "")
    if staging:
        extra_env["STEAM_DOWNLOAD_STAGING"] = staging
    cmd, env = nc.build_user_command(
        [
            cfg.python_bin,
            str(updater),
            str(steam_dir),
            "--changed-exit-code",
            str(CHANGED_EXIT_CODE),
            "--steam-user",
            cfg.steam_user,
        ],
        run_as_user=cfg.run_as_user,
        extra_env=extra_env,
    )
    rc = nc.run_streaming(cmd, logger, prefix="[Steam]", env=env)
    if rc == CHANGED_EXIT_CODE:
        return nc.StepResult("Steam", "UPDATED", str(steam_dir))
    if rc == 0:
        return nc.StepResult("Steam", "OK", str(steam_dir))
    return nc.StepResult("Steam", "FAILED", f"Exit code {rc} ({steam_dir})")


def _resolve_case_insensitive_relpath(mount_dir: Path, rel_subdir: str) -> Path:
    """Resolve a multi-segment relative path case-insensitively under `mount_dir`."""
    cur = mount_dir
    for part in rel_subdir.replace("\\", "/").split("/"):
        if not part or part == ".":
            continue
        cur = resolve_case_insensitive_subdir(cur, part)
    return cur


def _has_existing_garena_install(target_dir: Path) -> bool:
    if not target_dir.is_dir():
        return False
    if (target_dir / ".gpipe").is_dir():
        return True
    for marker in ("fczf.exe", "launch_fco.exe", "fclauncher.exe", "launcher_update.bat"):
        if (target_dir / marker).exists() or (target_dir / marker).is_symlink():
            return True
        if (target_dir / "mojitodata" / marker).exists():
            return True
    return False


def _persist_garena_state_from_temp(
    temp_state_path: Path,
    state_dir: Path | None,
    logger: nc.RunLogger,
) -> None:
    """Copy a subprocess-written state JSON into `<state_dir>/garena_state.json` as root."""
    if not temp_state_path.is_file():
        return
    try:
        from fco import gpipe_client as gp

        data = gp.read_state_file(temp_state_path)
        if not data:
            return
        base = state_dir or Path(str(mcc.DEFAULT_STATE_DIR))
        gp.write_state_file(base / gp.GARENA_STATE_FILENAME, data)
    except Exception as exc:
        logger.log(f"[WARN] Could not persist Garena status state: {exc}")


def run_garena_update(
    cfg: OrchestratorConfig,
    mount_dir: Path,
    logger: nc.RunLogger,
    *,
    allow_install: bool = False,
) -> nc.StepResult:
    updater = cfg.repo_dir / "fco" / "fco_gpipe_tui.py"
    if not updater.is_file():
        return nc.StepResult("Garena", "FAILED", f"Missing GPipe updater script: {updater}")

    subdir = nc.validate_relative_subdir(cfg.garena_subdir, label="garena_subdir")
    garena_dir = _resolve_case_insensitive_relpath(mount_dir, subdir)
    if not allow_install and not _has_existing_garena_install(garena_dir):
        logger.log(
            f"[Garena] FC Online is not installed yet at {garena_dir}; skipping scheduled update "
            "(install or configure the path in Cockpit -> Garena tab first)."
        )
        return nc.StepResult("Garena", "SKIPPED", f"Not installed at {garena_dir}")

    logger.log(f"=== [Phase 1d] Updating Garena FC Online (GPipe) in {garena_dir} ===")
    tmp_dir = Path(tempfile.mkdtemp(prefix="nas-garena-state-"))
    tmp_state = tmp_dir / "garena_state.json"
    try:
        if os.geteuid() == 0 and cfg.run_as_user and cfg.run_as_user != "root":
            try:
                uid, gid, _ = nc.lookup_user_info(cfg.run_as_user)
                os.chown(tmp_dir, uid, gid)
            except (KeyError, OSError):
                pass
        cmd, env = nc.build_user_command(
            [
                cfg.python_bin,
                str(updater),
                "--dir",
                str(garena_dir),
                "--sync",
                "--progress-markers",
                "--changed-exit-code",
                str(CHANGED_EXIT_CODE),
                "--state-file",
                str(tmp_state),
                "--subdir",
                subdir,
            ],
            run_as_user=cfg.run_as_user,
            extra_env={"PYTHONUNBUFFERED": "1"},
        )
        rc = nc.run_streaming(cmd, logger, prefix="[Garena]", env=env, term_grace_sec=20.0)
        _persist_garena_state_from_temp(
            tmp_state, getattr(cfg, "clone_state_dir", None), logger
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if rc == CHANGED_EXIT_CODE:
        return nc.StepResult("Garena", "UPDATED", str(garena_dir))
    if rc == 0:
        return nc.StepResult("Garena", "OK", str(garena_dir))
    return nc.StepResult("Garena", "FAILED", f"Exit code {rc} ({garena_dir})")


def _prepare_fco_status_file(status_path: Path, run_as_user: str, logger: nc.RunLogger) -> None:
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
                _uid, gid, _home = nc.lookup_user_info(run_as_user)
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


def _prepare_fco_wine_runtime_dir(
    run_as_user: str,
    logger: nc.RunLogger,
    runtime_dir: Path = Path("/run/nas-game-updater"),
) -> Path | None:
    try:
        if runtime_dir.is_symlink():
            logger.log(f"[WARN] Refusing symlinked runtime directory: {runtime_dir}")
            return None
        runtime_dir.mkdir(parents=True, exist_ok=True)
        if os.geteuid() == 0:
            uid, gid = 0, 0
            if run_as_user and run_as_user != "root":
                try:
                    uid, gid, _home = nc.lookup_user_info(run_as_user)
                except KeyError:
                    uid, gid = 0, 0
            dir_flags = (
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            fd = os.open(str(runtime_dir), dir_flags)
            try:
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    os.fchown(fd, uid, gid)
                    os.fchmod(fd, 0o755)
            finally:
                os.close(fd)
        return runtime_dir
    except OSError as exc:
        logger.log(f"[WARN] Could not prepare {runtime_dir}: {exc}")
        return None


def run_fco_wine_update(
    cfg: OrchestratorConfig, mount_dir: Path, logger: nc.RunLogger
) -> nc.StepResult:
    updater = cfg.repo_dir / "wine" / "fco_update_wine.py"
    if not updater.is_file():
        return nc.StepResult("FCO", "FAILED", f"Missing Wine updater script: {updater}")

    logger.log(f"=== [Phase 1c] Updating FC Online via Wine in {mount_dir} ===")
    extra_args: list[str] = [
        cfg.python_bin,
        str(updater),
        "--mode",
        "update",
        "--game-mount",
        str(mount_dir),
        "--changed-exit-code",
        str(CHANGED_EXIT_CODE),
        "--archive-log-dir",
        str(cfg.repo_dir / "wine"),
    ]
    rt_dir = _prepare_fco_wine_runtime_dir(cfg.run_as_user, logger)
    if rt_dir is not None:
        extra_args.extend(
            [
                "--live-frame",
                str(rt_dir / "fco_live.jpg"),
                "--session-file",
                str(rt_dir / "fco_wine_session.json"),
                "--status-log",
                str(rt_dir / "fco_wine_status.log"),
            ]
        )

    cmd, env = nc.build_user_command(
        extra_args,
        run_as_user=cfg.run_as_user,
        extra_env={"PYTHONUNBUFFERED": "1"},
    )
    rc = nc.run_streaming(cmd, logger, prefix="[FCO]", env=env, term_grace_sec=20.0)
    if rc == CHANGED_EXIT_CODE:
        return nc.StepResult("FCO", "UPDATED", "Wine updater applied patch")
    if rc == 0:
        return nc.StepResult("FCO", "OK", "Wine updater (no update)")
    return nc.StepResult("FCO", "FAILED", f"Wine updater exit code {rc}")


def run_fco_update(cfg: OrchestratorConfig, logger: nc.RunLogger) -> nc.StepResult:
    updater = cfg.repo_dir / "fco" / "update-fco.sh"
    if not updater.is_file():
        return nc.StepResult("FCO", "FAILED", f"Missing updater script: {updater}")

    vm_state = nc.get_incus_vm_state(cfg.vm_name, cfg.run_as_user)
    if vm_state in nc.VM_ABSENT_STATES:
        msg = f"VM '{cfg.vm_name}' is {vm_state}; skipping Windows VM phase."
        logger.log(f"[FCO] {msg}")
        return nc.StepResult("FCO", "SKIPPED", msg)

    cs.verify_master_quiescent(cfg)
    logger.log(f"=== [Phase 2] Updating FC Online via Incus VM '{cfg.vm_name}' ===")

    # Pre-create COM1 log as root:<run_as_gid> (0640) before dropping privileges to
    # run_as_user so neither QEMU (O_CREAT in sticky /tmp) nor update-fco.sh (read) hits EACCES.
    _prepare_fco_status_file(Path("/tmp/fco_vm_status.log"), cfg.run_as_user, logger)

    cmd, env = nc.build_user_command(
        ["bash", str(updater)],
        run_as_user=cfg.run_as_user,
        extra_env={
            "VM_NAME": cfg.vm_name,
            "MOUNT_DIR": str(cfg.mount_dir),
            "MASTER_LV_PATH": cfg.master_dev_path,
            "NAS_FCO_SKIP_ZFS_ARC_SHRINK": "1",
            "CHANGED_EXIT_CODE": str(CHANGED_EXIT_CODE),
        },
    )
    rc = nc.run_streaming(cmd, logger, prefix="[FCO]", env=env)
    nc.udev_settle()
    if rc == CHANGED_EXIT_CODE:
        return nc.StepResult("FCO", "UPDATED", f"VM {cfg.vm_name} applied FC Online update")
    if rc == 0:
        return nc.StepResult("FCO", "OK", f"VM {cfg.vm_name} finished cleanly (no update)")
    return nc.StepResult("FCO", "FAILED", f"Exit code {rc} (VM {cfg.vm_name})")


# ---------------------------------------------------------------------------
# Main Orchestration Flow & CLI
# ---------------------------------------------------------------------------


def parse_only_phases(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    valid = {"hoyo", "agl", "steam", "garena", "fco", "clones"}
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
    return nc.parse_bool_flag(raw, default=default, name=name)


def resolve_run_clones(
    only_set: set[str] | None,
    cli_refresh_clones: bool | None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """
    Determine whether post-update idle-clone refresh should run.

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
    return nc.parse_bool_flag(
        source_env.get(ENV_AUTO_REFRESH_CLONES),
        default=True,
        name=ENV_AUTO_REFRESH_CLONES,
    )


def build_arg_parser():
    import argparse

    parser = argparse.ArgumentParser(
        description=(
            "Unified NAS game updater (HoYoPlay + SteamLibrary + FC Online via tiny10) "
            "on lv_game_master, delegating idle thin-clone refreshes to refresh_clones.py "
            "(connected clones are skipped). For standalone clone serving/refreshing, see "
            "clone_serving.py and refresh_clones.py."
        )
    )
    parser.add_argument(
        "--storage-backend",
        choices=list(nc.SUPPORTED_STORAGE_BACKENDS),
        default=nc.resolve_default_storage_backend(),
        help=f"Storage backend: lvm or zfs (default: NAS_STORAGE_BACKEND or {nc.DEFAULT_STORAGE_BACKEND})",
    )
    parser.add_argument(
        "--vg",
        default=nc.resolve_default_vg(),
        help=f"LVM volume group or ZFS pool/dataset prefix (default: NAS_VG / NAS_ZFS_POOL or {DEFAULT_VG})",
    )
    parser.add_argument(
        "--master-lv",
        default=nc.resolve_default_master_lv(),
        help=f"Master thin LV name (default: NAS_MASTER_LV or {DEFAULT_MASTER_LV})",
    )
    parser.add_argument(
        "--thinpool",
        default=nc.resolve_default_thinpool_lv(),
        help=f"Thin pool LV name for free-space guard (default: NAS_THINPOOL_LV or {DEFAULT_THINPOOL_LV})",
    )
    parser.add_argument(
        "--clones",
        default=nc.resolve_default_clones_csv(),
        help=f"Comma-separated thin clone LV names to refresh if idle (default: NAS_CLONES or {','.join(DEFAULT_CLONES)})",
    )
    parser.add_argument(
        "--mount-dir",
        default=nc.resolve_default_mount_dir(),
        help=f"Temporary Linux host mountpoint for master LV (default: NAS_MOUNT_DIR or {DEFAULT_MOUNT_DIR})",
    )
    parser.add_argument(
        "--hoyo-subdir",
        default=nc.resolve_default_hoyo_subdir(),
        help=f"HoYo games folder inside master LV (default: NAS_HOYO_SUBDIR or {DEFAULT_HOYO_SUBDIR})",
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
        help=f"SteamLibrary folder inside master LV (default: NAS_STEAM_SUBDIR or {DEFAULT_STEAM_SUBDIR})",
    )
    parser.add_argument(
        "--garena-subdir",
        default=nc.resolve_default_garena_subdir(),
        help=f"Garena FC Online folder inside master LV (default: NAS_GARENA_SUBDIR or {DEFAULT_GARENA_SUBDIR})",
    )
    parser.add_argument(
        "--vm-name",
        default=nc.resolve_default_vm_name(),
        help=f"Incus Windows updater VM name for FCO (default: NAS_VM_NAME or {DEFAULT_VM_NAME})",
    )
    parser.add_argument(
        "--fco-backend",
        choices=list(nc.SUPPORTED_FCO_BACKENDS),
        default=nc.resolve_default_fco_backend(),
        help="FC Online updater backend: 'vm' (Incus tiny10) or 'wine' (headless Wine/Proton)",
    )
    parser.add_argument(
        "--run-as",
        default=nc.resolve_default_run_as(),
        help="Non-root Linux user for HoYo, SteamCMD, and Incus (default: from .env NAS_RUN_AS_USER / auto-detected)",
    )
    parser.add_argument(
        "--steam-user",
        default=nc.resolve_env_value("STEAM_USER", "auto"),
        help="SteamCMD account name or 'auto' to use cached login (default: from .env STEAM_USER or 'auto')",
    )
    parser.add_argument(
        "--only",
        help="Run only comma-separated subset of phases: hoyo,agl,steam,garena,fco,clones",
    )
    parser.add_argument("--skip-hoyo", action="store_true", help="Skip HoYoPlay updates")
    parser.add_argument("--skip-agl", action="store_true", help="Skip Anime Games Launcher updates")
    parser.add_argument("--skip-steam", action="store_true", help="Skip SteamLibrary updates")
    parser.add_argument("--skip-garena", action="store_true", help="Skip Garena GPipe FC Online updates")
    parser.add_argument("--skip-fco", action="store_true", help="Skip legacy FC Online VM/Wine update")
    clone_group = parser.add_mutually_exclusive_group()
    clone_group.add_argument(
        "--refresh-clones",
        dest="refresh_clones",
        action="store_const",
        const=True,
        default=None,
        help=(
            "Refresh idle LVM thin clones even if AUTO_REFRESH_CLONES=false is configured "
            "(default follows AUTO_REFRESH_CLONES, which defaults to true)"
        ),
    )
    clone_group.add_argument(
        "--skip-clones",
        "--no-refresh-clones",
        dest="refresh_clones",
        action="store_const",
        const=False,
        help="Skip refreshing LVM thin clones (overrides AUTO_REFRESH_CLONES=true)",
    )
    parser.add_argument(
        "--refresh-only",
        action="store_true",
        help="Shorthand for --only clones (also available standalone via refresh_clones.py)",
    )
    parser.add_argument(
        "--refresh-clones-if-changed",
        action="store_true",
        help="Skip post-update clone refresh if no HoYo or Steam game files were updated",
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
        "--lock-wait",
        type=float,
        default=0.0,
        help="Wait up to N seconds for the updater lock if busy (< 0 waits indefinitely; default: 0)",
    )
    parser.add_argument(
        "--log-dir",
        default=str(SCRIPT_DIR / "logs"),
        help=f"Directory for timestamped run logs (default: {SCRIPT_DIR / 'logs'})",
    )
    parser.add_argument(
        "--log-prefix",
        default="update",
        help="Filename prefix for run logs and per-prefix retention (default: update)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check preconditions, LVM state, VM state, and iSCSI sessions without modifying anything",
    )
    return parser


def detect_systemd_unit() -> str:
    """Return the systemd service unit that launched this process, if known.

    Split schedules run through ``nas-game-updater-{vm,steam,hoyo}.service`` (or
    the transient manual unit), so the progress file must advertise the actual
    unit. Cockpit forwards that value to ``cancel-job --unit`` and rejects a
    mismatch with the unit systemd reports as active.
    """
    env_unit = os.environ.get("NAS_GAME_UPDATER_UNIT", "").strip()
    if env_unit.endswith(".service"):
        return env_unit
    try:
        cgroup = Path("/proc/self/cgroup").read_text(encoding="utf-8")
    except OSError:
        return ""
    for line in cgroup.splitlines():
        path = line.rsplit(":", 1)[-1].strip()
        name = path.rstrip("/").rsplit("/", 1)[-1]
        if name.endswith(".service"):
            return name
    return ""


def orchestrate(cfg: OrchestratorConfig, logger: nc.RunLogger) -> int:
    """Execute the serialized game update workflow and delegate idle-clone refresh."""
    start_ts = time.monotonic()
    is_refresh_only = bool(
        cfg.run_clones
        and not (cfg.run_hoyo or cfg.run_agl or cfg.run_steam or cfg.run_garena or cfg.run_fco)
    )
    tracker = getattr(logger, "_progress_tracker", None)
    owns_tracker = tracker is None and not cfg.dry_run
    if owns_tracker:
        tracker = nc.ProgressTracker(
            nc.progress_file_for_lock(cfg.lock_file),
            action="force-refresh" if is_refresh_only else "force-update",
            target_type="clones" if is_refresh_only else "all",
            target_id="clones" if is_refresh_only else "all",
            target_name="Refresh Idle Clones" if is_refresh_only else "Auto Update",
            unit=detect_systemd_unit(),
        )
        logger.set_progress_tracker(tracker)
        tracker.start("Starting clone refresh..." if is_refresh_only else "Starting NAS game update...")

    finished_progress = False
    try:
        rc = _orchestrate_inner(cfg, logger, start_ts)
        if owns_tracker and tracker is not None:
            tracker.finish(
                "completed" if rc == 0 else "failed",
                message="Completed" if rc == 0 else "Update completed with errors",
                error=None if rc == 0 else "One or more update steps failed",
            )
            finished_progress = True
        return rc
    except (SystemExit, KeyboardInterrupt):
        if owns_tracker and tracker is not None and not finished_progress:
            tracker.finish("cancelled", message="Cancelled by user")
            finished_progress = True
        raise
    except Exception as exc:
        if owns_tracker and tracker is not None and not finished_progress:
            tracker.finish("failed", error=str(exc))
            finished_progress = True
        raise
    finally:
        if owns_tracker:
            logger.set_progress_tracker(None)


def _orchestrate_inner(cfg: OrchestratorConfig, logger: nc.RunLogger, start_ts: float) -> int:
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
        if not cfg.dry_run and (
            cfg.run_hoyo or cfg.run_agl or cfg.run_steam or cfg.run_garena or cfg.run_fco
        ):
            import maintenance_mount as mm

            if mm.is_managed(
                mm.MASTER_TARGET,
                cfg.vg,
                cfg.maintenance_state_dir,
                master_lv=cfg.master_lv,
            ):
                raise nc.SafetyAbortError(
                    f"Master volume {cfg.vg}/{cfg.master_lv} is maintenance-mounted on the host. "
                    "Unmount the maintenance mount before running game updates."
                )
        nc.check_thinpool_headroom(cfg, logger)
        vm_state = nc.get_incus_vm_state(cfg.vm_name, cfg.run_as_user)
        logger.log(f"[PREFLIGHT] Incus VM '{cfg.vm_name}' state: {vm_state}")
        if not nc.is_vm_quiescent_state(vm_state):
            raise nc.SafetyAbortError(
                f"VM '{cfg.vm_name}' is '{vm_state}' (expected 'STOPPED' or not present). Aborting."
            )
    except nc.SafetyAbortError as exc:
        logger.log(f"[ABORT] {exc}")
        return 1

    update_results: list[nc.StepResult] = []
    clone_results: list[nc.StepResult] = []
    had_fatal_error = False

    any_phase = (
        cfg.run_hoyo or cfg.run_agl or cfg.run_steam or cfg.run_garena or cfg.run_fco or cfg.run_clones
    )
    if not any_phase:
        logger.log("[INFO] All phases are disabled; skipping master quiesce and update work.")
    else:
        try:
            with cs.MasterIscsiQuiesce(cfg, logger) as master_iscsi:
                is_zfs = nc.is_zfs_backend(getattr(cfg, "storage_backend", None))
                pre_snap_taken = False
                if is_zfs and (
                    cfg.run_hoyo or cfg.run_agl or cfg.run_steam or cfg.run_garena or cfg.run_fco
                ):
                    import zfs_backend as zb

                    master_ds = zb.zvol_dataset_name(cfg.vg, cfg.master_lv)
                    zb.create_pre_mutation_snapshot(
                        master_ds, tag="pre-update", logger=logger, dry_run=cfg.dry_run
                    )
                    pre_snap_taken = True

                run_fco_in_mount = cfg.run_fco and cfg.fco_backend == "wine"
                run_fco_in_vm = cfg.run_fco and cfg.fco_backend != "wine"

                # Phase 1: Host-mounted updates (HoYo + AGL + Steam + Garena GPipe + optional Wine FCO in one mount cycle)
                need_host_mount = (
                    cfg.run_hoyo or cfg.run_agl or cfg.run_steam or cfg.run_garena or run_fco_in_mount
                )
                if need_host_mount:
                    if cfg.dry_run:
                        if cfg.run_hoyo:
                            logger.log(
                                f"[DRY-RUN] Would mount {cfg.master_dev_path} -> {cfg.mount_dir} and update "
                                f"HoYo games in {cfg.mount_dir / cfg.hoyo_subdir}"
                            )
                            update_results.append(nc.StepResult("HoYo", "DRY_RUN", cfg.hoyo_subdir))
                        if cfg.run_agl:
                            logger.log(
                                f"[DRY-RUN] Would update Anime Games Launcher games in "
                                f"{cfg.mount_dir / cfg.agl_subdir}"
                            )
                            update_results.append(nc.StepResult("AGL", "DRY_RUN", cfg.agl_subdir))
                        if cfg.run_steam:
                            logger.log(
                                f"[DRY-RUN] Would update Steam games in {cfg.mount_dir / cfg.steam_subdir} "
                                f"(steam-user={cfg.steam_user})"
                            )
                            update_results.append(nc.StepResult("Steam", "DRY_RUN", cfg.steam_subdir))
                        if cfg.run_garena:
                            logger.log(
                                f"[DRY-RUN] Would update Garena FC Online (GPipe) in {cfg.mount_dir / cfg.garena_subdir}"
                            )
                            update_results.append(nc.StepResult("Garena", "DRY_RUN", cfg.garena_subdir))
                        if run_fco_in_mount:
                            logger.log(
                                f"[DRY-RUN] Would update FC Online via Wine ({cfg.repo_dir / 'wine' / 'fco_update_wine.py'}) in {cfg.mount_dir}"
                            )
                            update_results.append(nc.StepResult("FCO", "DRY_RUN", "Wine"))
                    else:
                        try:
                            mount_mgr = MasterVolumeMount(cfg, logger)
                            with mount_mgr as mnt:
                                if cfg.run_hoyo:
                                    hoyo_res = run_hoyo_update(cfg, mnt, logger)
                                    update_results.append(hoyo_res)
                                    if hoyo_res.status == "UPDATED":
                                        try:
                                            mcc.bump_master_for_paths(
                                                getattr(cfg, "clone_state_dir", None),
                                                updated_by="updater:hoyo",
                                                path_prefixes=(cfg.hoyo_subdir,),
                                            )
                                        except Exception as exc:
                                            logger.log(f"[WARN] Could not bump master gen for HoYo: {exc}")
                                if cfg.run_agl:
                                    agl_res = run_agl_update(cfg, mnt, logger)
                                    update_results.append(agl_res)
                                    if agl_res.status == "UPDATED":
                                        try:
                                            mcc.bump_master_for_paths(
                                                getattr(cfg, "clone_state_dir", None),
                                                updated_by="updater:agl",
                                                path_prefixes=(cfg.agl_subdir,),
                                            )
                                        except Exception as exc:
                                            logger.log(f"[WARN] Could not bump master gen for AGL: {exc}")
                                if cfg.run_steam:
                                    steam_res = run_steam_update(cfg, mnt, logger)
                                    update_results.append(steam_res)
                                    if steam_res.status == "UPDATED":
                                        try:
                                            mcc.bump_master_for_paths(
                                                getattr(cfg, "clone_state_dir", None),
                                                updated_by="updater:steam",
                                                path_prefixes=(cfg.steam_subdir,),
                                            )
                                        except Exception as exc:
                                            logger.log(f"[WARN] Could not bump master gen for Steam: {exc}")
                                if cfg.run_garena:
                                    garena_res = run_garena_update(cfg, mnt, logger)
                                    update_results.append(garena_res)
                                    if garena_res.status == "UPDATED":
                                        try:
                                            mcc.bump_master_for_paths(
                                                getattr(cfg, "clone_state_dir", None),
                                                updated_by="updater:garena",
                                                path_prefixes=(cfg.garena_subdir,),
                                            )
                                        except Exception as exc:
                                            logger.log(f"[WARN] Could not bump master gen for Garena: {exc}")
                                if run_fco_in_mount:
                                    fco_wine_res = run_fco_wine_update(cfg, mnt, logger)
                                    update_results.append(fco_wine_res)
                                    if fco_wine_res.status == "UPDATED":
                                        try:
                                            mcc.bump_master_generation(
                                                getattr(cfg, "clone_state_dir", None),
                                                updated_by="updater:fco",
                                                scope_ids=("fco:core",),
                                                path_prefixes=("fco",),
                                            )
                                        except Exception as exc:
                                            logger.log(f"[WARN] Could not bump master gen for FCO: {exc}")
                                if (
                                    update_results
                                    and any(r.status == "UPDATED" for r in update_results)
                                ):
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
                                        logger.log(f"[AI][WARN] New game detection during update failed: {exc}")
                                if (
                                    update_results
                                    and not any(
                                        r.status in {"UPDATED", "FAILED"}
                                        for r in update_results
                                    )
                                    and hasattr(mount_mgr, "skip_fstrim_reason")
                                ):
                                    mount_mgr.skip_fstrim_reason = "no game files changed"
                        except Exception as exc:
                            had_fatal_error = True
                            logger.log(f"[ERROR] Phase 1 host mount/update failed: {exc}")
                            update_results.append(nc.StepResult("Phase1-Mount", "FAILED", str(exc)))

                # Phase 2: Windows VM update (FC Online via tiny10)
                if run_fco_in_vm:
                    if had_fatal_error:
                        logger.log("[WARN] Skipping Phase 2 (FCO) because Phase 1 mount/teardown failed.")
                        update_results.append(
                            nc.StepResult("FCO", "SKIPPED", "Skipped after Phase 1 mount error")
                        )
                    elif cfg.dry_run:
                        logger.log(
                            f"[DRY-RUN] Would run {cfg.repo_dir / 'fco' / 'update-fco.sh'} for VM '{cfg.vm_name}'"
                        )
                        update_results.append(nc.StepResult("FCO", "DRY_RUN", f"VM {cfg.vm_name}"))
                    else:
                        arc_shrunk = False
                        try:
                            try:
                                import ai_advisor as aia

                                aia.unload_llm_before_vm_start(
                                    base=getattr(cfg, "clone_state_dir", None),
                                    logger=logger,
                                )
                            except Exception as exc:
                                logger.log(f"[AI] WARN: Pre-VM Ollama unload failed: {exc}")
                            if is_zfs:
                                try:
                                    import zfs_backend as zb

                                    arc_res = zb.shrink_arc_before_vm_start(logger=logger)
                                    arc_shrunk = bool(arc_res.get("shrunk"))
                                except Exception as exc:
                                    logger.log(f"[ZFS] WARN: Pre-VM ARC shrink failed: {exc}")
                            wr.recover_swapped_links_if_needed(
                                cfg, logger, base=getattr(cfg, "clone_state_dir", None)
                            )
                            fco_res = run_fco_update(cfg, logger)
                            update_results.append(fco_res)
                            if fco_res.status == "UPDATED":
                                try:
                                    mcc.bump_master_generation(
                                        getattr(cfg, "clone_state_dir", None),
                                        updated_by="updater:fco",
                                        scope_ids=("fco:core",),
                                        path_prefixes=("fco",),
                                    )
                                except Exception as exc:
                                    logger.log(f"[WARN] Could not bump master gen for FCO: {exc}")
                        except Exception as exc:
                            had_fatal_error = True
                            logger.log(f"[ERROR] Phase 2 (FCO) aborted: {exc}")
                            update_results.append(nc.StepResult("FCO", "FAILED", str(exc)))
                        finally:
                            if is_zfs and arc_shrunk:
                                try:
                                    import zfs_backend as zb

                                    zb.restore_arc_after_vm_stop(logger=logger)
                                except Exception as exc:
                                    logger.log(f"[ZFS] WARN: Post-VM ARC restore failed: {exc}")

                # On ZFS, capture a clean immutable @gen_<N> snapshot after updates even if
                # clone refresh is disabled or skipped (so watcher refreshes pick it up).
                if (
                    is_zfs
                    and not cfg.dry_run
                    and not had_fatal_error
                    and any(r.status == "UPDATED" for r in update_results)
                ):
                    try:
                        import zfs_backend as zb

                        m_gen = int(
                            mcc.get_master_state(getattr(cfg, "clone_state_dir", None)).get("master_gen", 0)
                        )
                        zb.ensure_master_generation_snapshot(
                            zb.zvol_dataset_name(cfg.vg, cfg.master_lv),
                            generation=m_gen,
                            logger=logger,
                            dry_run=False,
                        )
                    except Exception as exc:
                        logger.log(f"[ZFS][WARN] Could not create post-update @gen snapshot: {exc}")

                any_update_failed = had_fatal_error or any(r.status == "FAILED" for r in update_results)

                # Post-update clone refresh: refresh idle clones only (connected clones skipped)
                if cfg.run_clones and not cfg.clones:
                    logger.log("=== [Phase 3] Skipping idle-clone refresh: no clones configured ===")
                elif cfg.run_clones:
                    if cfg.clones_only_if_changed and not any(
                        r.status in {"UPDATED", "DRY_RUN"} for r in update_results
                    ):
                        logger.log(
                            "=== [Phase 3] Skipping idle-clone refresh: no game files changed ==="
                        )
                    elif any_update_failed and not cfg.refresh_on_partial_error:
                        logger.log(
                            "[WARN] Skipping clone refresh because --no-refresh-on-error is set and an update failed."
                        )
                        for c in cfg.clones:
                            clone_results.append(
                                nc.StepResult(c, "SKIPPED", "Skipped due to updater error")
                            )
                    else:
                        try:
                            if master_iscsi.has_detached or master_iscsi.dry_run_would_detach:
                                clone_results = rc_mod.refresh_all_clones(
                                    cfg,
                                    logger,
                                    defer_lio_save=master_iscsi.has_detached,
                                    allow_dry_run_lio_open=master_iscsi.dry_run_would_detach,
                                )
                            else:
                                clone_results = rc_mod.refresh_all_clones(cfg, logger)
                            if any(r.status == "OK" for r in clone_results):
                                master_iscsi.mark_lio_save_needed()
                        except Exception as exc:
                            had_fatal_error = True
                            logger.log(f"[ERROR] Phase 3 clone refresh aborted: {exc}")
                            for c in cfg.clones:
                                clone_results.append(nc.StepResult(c, "FAILED", str(exc)))
                else:
                    logger.log("=== [Phase 3] Skipping LVM thin-clone refresh (disabled by config/CLI) ===")
        except nc.SafetyAbortError as exc:
            logger.log(f"[ABORT] {exc}")
            return 1
        except Exception as exc:
            had_fatal_error = True
            logger.log(f"[ERROR] Master LIO iSCSI quiesce/restore error: {exc}")

    # Post-run thin pool status
    try:
        nc.check_thinpool_headroom(cfg, logger)
    except nc.SafetyAbortError as exc:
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

    if not _LOG_PREFIX_RE.fullmatch(args.log_prefix):
        parser.error(
            f"--log-prefix must match ^[a-z0-9][a-z0-9-]*$ (got {args.log_prefix!r})."
        )

    clones = tuple(c.strip() for c in args.clones.split(",") if c.strip())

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
        agl_subdir=getattr(args, "agl_subdir", nc.resolve_default_agl_subdir()),
        steam_subdir=args.steam_subdir,
        garena_subdir=args.garena_subdir,
        vm_name=args.vm_name,
        run_as_user=args.run_as,
        steam_user=args.steam_user,
        lock_file=Path(args.lock_file),
        log_dir=Path(args.log_dir),
        max_pool_data_pct=args.max_pool_data_pct,
        max_pool_meta_pct=args.max_pool_meta_pct,
        run_hoyo=phase_enabled("hoyo", args.skip_hoyo),
        run_agl=phase_enabled("agl", getattr(args, "skip_agl", False)),
        run_steam=phase_enabled("steam", args.skip_steam),
        run_garena=phase_enabled("garena", args.skip_garena),
        run_fco=phase_enabled("fco", args.skip_fco),
        run_clones=run_clones,
        clones_only_if_changed=args.refresh_clones_if_changed,
        run_fstrim=not args.no_fstrim,
        refresh_on_partial_error=not args.no_refresh_on_error,
        dry_run=args.dry_run,
        storage_backend=args.storage_backend,
        fco_backend=args.fco_backend,
    )

    lock = nc.ExclusiveLock(cfg.lock_file)
    if args.lock_wait != 0:
        acquired = lock.acquire()
        if not acquired:
            target_lock = lock.active_path or cfg.lock_file
            if args.lock_wait < 0:
                print(f"[INFO] Waiting for lock {target_lock} ...", flush=True)
            else:
                print(
                    f"[INFO] Waiting up to {args.lock_wait:g}s for lock {target_lock} ...",
                    flush=True,
                )
            acquired = lock.acquire(timeout=args.lock_wait)
    else:
        acquired = lock.acquire()

    if not acquired:
        print(
            f"[INFO] Another nas-game-updater run holds {lock.active_path}. Skipping overlapping run.",
            flush=True,
        )
        return 0

    logger = nc.RunLogger(
        cfg.log_dir,
        retention=cfg.log_retention,
        owner_user=cfg.run_as_user,
        file_prefix=args.log_prefix,
    )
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
