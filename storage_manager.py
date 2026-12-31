#!/usr/bin/env python3
"""
Disk, Partition, MD RAID, LVM RAID, LVM Cache & Mount-Point Management (`storage_manager.py`)
=============================================================================================
Backend storage primitives used by the Cockpit Disk Management UI (`nas_cockpit_api.py`):

  - Block device, partition, MD RAID (`mdadm`), filesystem, and LVM (PV / VG / LV /
    RAID / Cache) discovery via `lsblk`, `/proc/mdstat`, `mdadm`, `pvs`, `vgs`, `lvs`,
    and `/proc/mounts`.
  - Strict safety checks preventing destructive operations on the OS/root/boot/swap
    disks, mounted filesystems, active device-mapper holders, or open LVs.
  - GPT / MBR partitioning, partition table deletion (including detaching RAID
    members), and formatting (`ext4`, `ntfs` quick-format with Microsoft Basic Data
    GUID, including inside LVM thin LVs via `kpartx`).
  - Software `mdadm` (`mdraid`) RAID creation, management (spare/fail/remove/grow/scrub),
    nested RAID (`md0` + `md1` -> `md2` or LVM VG), and safe removal.
  - LVM PV / VG creation & extension, LVM RAID (`linear`, `striped`, `raid0`,
    `raid0_meta`, `raid1`, `raid5`, `raid6`, `raid10`) thick LVs & RAID-backed
    Thin Pools, and Thin LVs.
  - LVM SSD/NVMe caching (`dm-cache` and `dm-writecache`) attach, live hit/dirty
    metrics, and safe flush/uncache.
  - Host mount-point inspection, persistent ext4 mounting (`/etc/fstab` by UUID),
    and `.env` path configuration updates (`NAS_MOUNT_DIR`, `STEAM_DOWNLOAD_STAGING`,
    `NAS_MAINTENANCE_MOUNT_ROOT`, `NAS_VG`, `NAS_MASTER_LV`, `NAS_THINPOOL_LV`).

Every mutating operation supports `dry_run=True` to return the exact shell
commands that would be executed without modifying the host.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import importlib
import importlib.util
import json
import math
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

if os.geteuid() == 0:
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import nas_common as nc

uag: Any = nc.LazyModuleProxy("update_all_games")

# GPT partition type GUIDs
GPT_GUID_MS_BASIC_DATA = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7"
GPT_GUID_LINUX_FS = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"
GPT_GUID_LINUX_LVM = "E6D6D379-F507-44C2-A23C-238F2A3DF928"

PROTECTED_PARTTYPE_GUIDS: dict[str, str] = {
    "C12A7328-F81F-11D2-BA4B-00A0C93EC93B": "EFI System Partition",
    "21686148-6449-6E6F-744E-656564454649": "BIOS boot partition",
    "BC13C2FF-59E6-4262-A352-B275FD6F7172": "Linux extended boot partition",
    "E3C9E316-0B5C-4DB8-817D-F92DF00215AE": "Microsoft Reserved (MSR)",
    "DE94BBA4-06D1-4D40-A16A-BFD50179D6AC": "Windows Recovery Environment",
    "0657FD6D-A4AB-43C4-84E5-0933C84B4F4F": "Linux swap partition",
}
PROTECTED_MBR_PARTTYPES: dict[str, str] = {
    "0x82": "Linux swap partition",
    "82": "Linux swap partition",
    "0xef": "EFI System Partition",
    "ef": "EFI System Partition",
    "0x27": "Windows Recovery Environment",
    "27": "Windows Recovery Environment",
}
_MIN_FREE_GAP_BYTES = 16 * 1024 * 1024

PROTECTED_SYSTEM_MOUNTS = frozenset(
    {
        "/",
        "/boot",
        "/boot/efi",
        "/boot/grub",
        "/usr",
        "/var",
        "/etc",
        "/home",
        "/root",
        "/opt",
        "/tmp",
        "/run",
        "/proc",
        "/sys",
        "/dev",
        "[SWAP]",
    }
)

FORBIDDEN_CUSTOM_MOUNT_PATHS = frozenset(
    {
        "/",
        "/bin",
        "/boot",
        "/boot/efi",
        "/dev",
        "/etc",
        "/home",
        "/lib",
        "/lib32",
        "/lib64",
        "/libx32",
        "/opt",
        "/proc",
        "/root",
        "/run",
        "/sbin",
        "/srv",
        "/sys",
        "/tmp",
        "/usr",
        "/var",
        "/mnt",
        "/media",
    }
)

FAST_CASE_SENSITIVE_FS_TYPES = frozenset(
    {"ext4", "ext3", "xfs", "btrfs", "f2fs", "zfs"}
)
CASE_INSENSITIVE_OR_WINDOWS_FS_TYPES = frozenset(
    {"ntfs", "ntfs3", "fuseblk", "vfat", "fat32", "exfat", "msdos"}
)

SUPPORTED_RAID_TYPES: dict[str, dict[str, Any]] = {
    "linear": {"min_pvs": 1, "label": "Linear (no striping/redundancy)"},
    "striped": {"min_pvs": 2, "label": "Striped (LVM striped, >= 2 PVs)"},
    "raid0": {"min_pvs": 2, "label": "RAID 0 (dm-raid0 striping, >= 2 PVs)"},
    "raid0_meta": {
        "min_pvs": 2,
        "label": "RAID 0 with metadata (reshapable, >= 2 PVs)",
    },
    "raid1": {"min_pvs": 2, "label": "RAID 1 (mirroring, >= 2 PVs)"},
    "raid5": {"min_pvs": 3, "label": "RAID 5 (single parity, >= 3 PVs)"},
    "raid6": {"min_pvs": 5, "label": "RAID 6 (dual parity, >= 5 PVs)"},
    "raid10": {"min_pvs": 4, "label": "RAID 10 (striped mirrors, >= 4 PVs)"},
}

SUPPORTED_MD_RAID_LEVELS: dict[str, dict[str, Any]] = {
    "raid0": {"min_devices": 2, "label": "RAID 0 (mdadm striping, >= 2 devices)"},
    "raid1": {"min_devices": 2, "label": "RAID 1 (mdadm mirroring, >= 2 devices)"},
    "raid5": {"min_devices": 3, "label": "RAID 5 (mdadm single parity, >= 3 devices)"},
    "raid6": {"min_devices": 4, "label": "RAID 6 (mdadm dual parity, >= 4 devices)"},
    "raid10": {"min_devices": 4, "label": "RAID 10 (mdadm striped mirrors, >= 4 devices)"},
}

DEFAULT_MDADM_CONF = Path("/etc/mdadm/mdadm.conf")
_MD_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
_MD_KNAME_RE = re.compile(r"^md\d+$")

_LVM_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,126}$")
_RESERVED_LVM_TOKENS = (
    "_tdata",
    "_tmeta",
    "_cdata",
    "_cmeta",
    "_cvol",
    "_corig",
    "_rimage_",
    "_rmeta_",
    "_mlog",
    "_mimage_",
)
_SIZE_BYTES_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*([bBkKmMgGtTpPeE])?(?:i?[bB])?\s*$"
)
_EXTENT_PCT_RE = re.compile(r"^\s*(\d{1,3})%(FREE|VG|PVS|ORIGIN)\s*$", re.IGNORECASE)
_LABEL_SAFE_RE = re.compile(r"^[A-Za-z0-9._ -]{1,32}$")
_SKIP_DISK_PREFIXES = ("loop", "ram", "zram", "sr", "fd", "mtdblock", "nbd")
_ZVOL_KNAME_RE = re.compile(r"^zd\d+$")


class StorageError(RuntimeError):
    """Structured storage validation or execution error."""

    def __init__(
        self,
        code: str,
        message: str,
        detail: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


# ---------------------------------------------------------------------------
# Validation Helpers
# ---------------------------------------------------------------------------


def format_cmd(cmd: Sequence[str]) -> str:
    return " ".join(shlex.quote(str(part)) for part in cmd)


def validate_lvm_name(raw: str, label: str = "LVM name") -> str:
    cleaned = (raw or "").strip()
    if not cleaned or not _LVM_NAME_RE.match(cleaned):
        raise StorageError(
            "VALIDATION_ERROR",
            f"Invalid {label}: {raw!r}.",
            "Use 1-127 characters matching [A-Za-z0-9._+-], starting with a letter or digit.",
        )
    if cleaned in {".", ".."} or cleaned.startswith(("snapshot", "pvmove")):
        raise StorageError(
            "VALIDATION_ERROR",
            f"Reserved {label}: {cleaned!r}.",
        )
    for tok in _RESERVED_LVM_TOKENS:
        if tok in cleaned:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Invalid {label} {cleaned!r}: contains reserved LVM substring {tok!r}.",
            )
    return cleaned


def validate_fs_label(raw: str, default: str = "") -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return default
    if not _LABEL_SAFE_RE.match(cleaned):
        raise StorageError(
            "VALIDATION_ERROR",
            f"Invalid filesystem label {raw!r}.",
            "Use 1-32 characters matching [A-Za-z0-9._ -].",
        )
    return cleaned


def validate_mount_path(raw: str, label: str = "Mount point") -> Path:
    cleaned = (raw or "").strip()
    if not cleaned:
        raise StorageError("VALIDATION_ERROR", f"{label} cannot be empty.")
    if any(ch in cleaned for ch in ("\n", "\r", "\x00", '"', "'", "\t")):
        raise StorageError(
            "VALIDATION_ERROR",
            f"{label} contains unsupported control or quote characters.",
        )
    if not cleaned.startswith("/"):
        raise StorageError(
            "VALIDATION_ERROR",
            f"{label} must be an absolute path starting with '/' (got {raw!r}).",
        )
    parts = Path(cleaned).parts
    if ".." in parts:
        raise StorageError(
            "VALIDATION_ERROR",
            f"{label} must not contain '..' traversal segments (got {raw!r}).",
        )
    norm_str = os.path.normpath(re.sub(r"^/+", "/", cleaned))
    if norm_str in FORBIDDEN_CUSTOM_MOUNT_PATHS:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Refusing to use top-level system path {norm_str!r} as {label}.",
            "Specify a dedicated subdirectory such as /mnt/game_master or /mnt/steam-staging.",
        )
    for sys_prefix in ("/etc/", "/usr/", "/bin/", "/sbin/", "/lib/", "/lib64/", "/boot/", "/proc/", "/sys/", "/dev/"):
        if norm_str.startswith(sys_prefix):
            raise StorageError(
                "VALIDATION_ERROR",
                f"Refusing to place {label} inside system directory {sys_prefix!r}.",
            )
    return Path(norm_str)


def validate_mount_root_path(raw: str, label: str = "Maintenance mount root") -> Path:
    """Validate a parent directory for clone mounts (allows `/mnt` or `/media` unlike leaf mounts)."""
    cleaned = (raw or "").strip()
    if not cleaned:
        raise StorageError("VALIDATION_ERROR", f"{label} cannot be empty.")
    if any(ch in cleaned for ch in ("\n", "\r", "\x00", '"', "'", "\t")):
        raise StorageError(
            "VALIDATION_ERROR",
            f"{label} contains unsupported control or quote characters.",
        )
    if not cleaned.startswith("/"):
        raise StorageError(
            "VALIDATION_ERROR",
            f"{label} must be an absolute path starting with '/' (got {raw!r}).",
        )
    if ".." in Path(cleaned).parts:
        raise StorageError(
            "VALIDATION_ERROR",
            f"{label} must not contain '..' traversal segments (got {raw!r}).",
        )
    norm_str = os.path.normpath(re.sub(r"^/+", "/", cleaned))
    forbidden_roots = FORBIDDEN_CUSTOM_MOUNT_PATHS - {"/mnt", "/media", "/srv"}
    if norm_str in forbidden_roots:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Refusing to use system path {norm_str!r} as {label}.",
        )
    for sys_prefix in ("/etc/", "/usr/", "/bin/", "/sbin/", "/lib/", "/lib64/", "/boot/", "/proc/", "/sys/", "/dev/"):
        if norm_str.startswith(sys_prefix):
            raise StorageError(
                "VALIDATION_ERROR",
                f"Refusing to place {label} inside system directory {sys_prefix!r}.",
            )
    return Path(norm_str)


def validate_relative_subdir(raw: str, label: str = "Subdirectory") -> str:
    cleaned = (raw or "").strip().strip("/")
    if not cleaned:
        raise StorageError("VALIDATION_ERROR", f"{label} cannot be empty.")
    if any(ch in cleaned for ch in ("\n", "\r", "\x00", '"', "'", "\\", ":")):
        raise StorageError("VALIDATION_ERROR", f"Invalid characters in {label}: {raw!r}.")
    parts = Path(cleaned).parts
    if any(p in {".", ".."} for p in parts):
        raise StorageError("VALIDATION_ERROR", f"{label} cannot contain '.' or '..': {raw!r}.")
    return "/".join(parts)


def validate_dev_path(raw: str, label: str = "Block device") -> str:
    cleaned = (raw or "").strip()
    if not cleaned.startswith("/dev/") or len(cleaned) <= 5:
        raise StorageError(
            "VALIDATION_ERROR",
            f"{label} must be a '/dev/...' path (got {raw!r}).",
        )
    if any(ch in cleaned for ch in ("\n", "\r", "\x00", " ", "\t", '"', "'")) or ".." in Path(cleaned).parts:
        raise StorageError("VALIDATION_ERROR", f"Invalid {label} path: {raw!r}.")
    return cleaned


def build_lvcreate_size_args(raw: str, *, virtual: bool = False, label: str = "Size") -> list[str]:
    """
    Validate an LVM size string (e.g. '500G', '1.5T', '1024M', or '100%FREE')
    and return the corresponding `lvcreate` flags (`['-L', '500G']`, `['-V', '2T']`, or `['-l', '100%FREE']`).
    """
    cleaned = (raw or "").strip()
    if not cleaned:
        raise StorageError("VALIDATION_ERROR", f"{label} is required (e.g. 100G, 2T, or 100%FREE).")

    m_pct = _EXTENT_PCT_RE.match(cleaned)
    if m_pct:
        if virtual:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Virtual thin LV {label} requires an explicit size like '500G' or '2T' (not {raw!r}).",
            )
        pct = int(m_pct.group(1))
        scope = m_pct.group(2).upper()
        if pct <= 0 or pct > 100:
            raise StorageError("VALIDATION_ERROR", f"Percentage in {label} must be 1..100% (got {raw!r}).")
        return ["-l", f"{pct}%{scope}"]

    m_sz = _SIZE_BYTES_RE.match(cleaned)
    if not m_sz:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Invalid {label} {raw!r}.",
            "Use units like 512M, 100G, 2T (or 100%FREE / 100%PVS for non-virtual LVs).",
        )
    val = float(m_sz.group(1))
    if val <= 0:
        raise StorageError("VALIDATION_ERROR", f"{label} must be > 0 (got {raw!r}).")
    unit = (m_sz.group(2) or "G").upper()
    num_str = m_sz.group(1)
    flag = "-V" if virtual else "-L"
    return [flag, f"{num_str}{unit}"]


def _parse_int_safe(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return int(raw)
    if isinstance(raw, (int, float)):
        return int(raw)
    cleaned = str(raw).strip().rstrip("bB")
    if not cleaned:
        return None
    try:
        return int(float(cleaned))
    except ValueError:
        return None


def _parse_float_safe(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    cleaned = str(raw).strip()
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _parse_bool_lsblk(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    return str(raw or "").strip().lower() in {"1", "true", "yes"}


def _run_checked(
    cmd: list[str],
    *,
    timeout: int = 120,
    error_code: str = "STORAGE_COMMAND_FAILED",
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        if stdin_text is not None:
            res = subprocess.run(
                cmd,
                input=stdin_text,
                capture_output=True,
                text=True,
                env=nc.build_base_env(),
                timeout=timeout,
                check=False,
            )
        else:
            res = nc.run_capture(cmd, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StorageError(error_code, f"Command failed: {format_cmd(cmd)}", str(exc)) from exc
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()
        raise StorageError(error_code, f"{cmd[0]} failed: {detail}", format_cmd(cmd))
    return res


def _require_tool(binary: str, package_hint: str = "") -> None:
    if shutil.which(binary):
        return
    hint = f" Install package '{package_hint}'." if package_hint else ""
    raise StorageError(
        "TOOL_MISSING",
        f"Required host command '{binary}' is not installed.{hint}",
    )


# ---------------------------------------------------------------------------
# Host Capabilities, Block Devices, LVM & Mount Inspection
# ---------------------------------------------------------------------------


def detect_host_tools() -> dict[str, bool]:
    tools = (
        "lsblk",
        "blkid",
        "sfdisk",
        "sgdisk",
        "wipefs",
        "partprobe",
        "partx",
        "kpartx",
        "mdadm",
        "pvs",
        "vgs",
        "lvs",
        "pvcreate",
        "pvremove",
        "vgcreate",
        "vgchange",
        "vgremove",
        "vgreduce",
        "lvcreate",
        "lvextend",
        "lvconvert",
        "lvremove",
        "lvchange",
        "mkfs.ext4",
        "mkfs.ntfs",
        "thin_check",
        "cache_check",
        "targetcli",
        "umount",
        "smartctl",
        "zpool",
        "zfs",
    )
    out = {name: bool(shutil.which(name)) for name in tools}
    try:
        out["rtslib_fb"] = importlib.util.find_spec("rtslib_fb") is not None
    except Exception:
        out["rtslib_fb"] = False
    return out


def _extract_node_mounts(node: Mapping[str, Any]) -> list[str]:
    mounts: list[str] = []
    raw_many = node.get("mountpoints")
    if isinstance(raw_many, list):
        for item in raw_many:
            val = str(item or "").strip()
            if val and val not in mounts:
                mounts.append(val)
    raw_single = str(node.get("mountpoint") or "").strip()
    if raw_single and raw_single not in mounts:
        mounts.append(raw_single)
    return mounts


def _is_incus_pool_mount(mnt: str) -> bool:
    cleaned = (mnt or "").strip()
    if not cleaned:
        return False
    norm = os.path.normpath(cleaned)
    for base in ("/var/lib/incus/storage-pools", "/var/snap/lxd/common/lxd/storage-pools"):
        prefix = base + "/"
        if norm.startswith(prefix) and len(norm) > len(prefix):
            return True
    return False


def _is_protected_mount(mnt: str) -> bool:
    if not mnt:
        return False
    if _is_incus_pool_mount(mnt):
        return False
    if mnt in PROTECTED_SYSTEM_MOUNTS or mnt.startswith("[SWAP"):
        return True
    for sys_prefix in ("/boot/", "/usr/", "/var/", "/etc/", "/snap/"):
        if mnt.startswith(sys_prefix):
            return True
    return False


def _classify_media(node: Mapping[str, Any]) -> str:
    name = Path(str(node.get("name") or "")).name.lower()
    tran = str(node.get("tran") or "").strip().lower()
    if tran == "nvme" or name.startswith("nvme"):
        return "nvme"
    if not _parse_bool_lsblk(node.get("rota")):
        return "ssd"
    return "hdd"


def _query_lvm_json(cmd: list[str], section_key: str) -> list[dict[str, Any]]:
    if not shutil.which(cmd[0]):
        return []
    res = nc.run_capture(cmd, timeout=30)
    if res.returncode != 0 or not res.stdout.strip():
        return []
    try:
        payload = json.loads(res.stdout)
    except json.JSONDecodeError:
        return []
    reports = payload.get("report")
    if not isinstance(reports, list):
        return []
    items: list[dict[str, Any]] = []
    for rep in reports:
        if isinstance(rep, Mapping):
            rows = rep.get(section_key)
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, Mapping):
                        items.append(dict(row))
    return items


def query_pvs() -> list[dict[str, Any]]:
    rows = _query_lvm_json(
        [
            "pvs",
            "--reportformat",
            "json",
            "--units",
            "b",
            "--nosuffix",
            "-o",
            "pv_name,vg_name,pv_size,pv_free,pv_used,pv_attr,dev_size",
        ],
        "pv",
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        pv_name = str(r.get("pv_name") or "").strip()
        if not pv_name:
            continue
        out.append(
            {
                "pv_name": pv_name,
                "vg_name": str(r.get("vg_name") or "").strip(),
                "pv_size_bytes": _parse_int_safe(r.get("pv_size")) or 0,
                "pv_free_bytes": _parse_int_safe(r.get("pv_free")) or 0,
                "pv_used_bytes": _parse_int_safe(r.get("pv_used")) or 0,
                "dev_size_bytes": _parse_int_safe(r.get("dev_size")) or 0,
                "pv_attr": str(r.get("pv_attr") or "").strip(),
            }
        )
    return out


def query_vgs() -> list[dict[str, Any]]:
    rows = _query_lvm_json(
        [
            "vgs",
            "--reportformat",
            "json",
            "--units",
            "b",
            "--nosuffix",
            "-o",
            "vg_name,vg_size,vg_free,pv_count,lv_count,snap_count,vg_attr,vg_extent_size",
        ],
        "vg",
    )
    out: list[dict[str, Any]] = []
    for r in rows:
        vg_name = str(r.get("vg_name") or "").strip()
        if not vg_name:
            continue
        size_b = _parse_int_safe(r.get("vg_size")) or 0
        free_b = _parse_int_safe(r.get("vg_free")) or 0
        out.append(
            {
                "vg_name": vg_name,
                "vg_size_bytes": size_b,
                "vg_free_bytes": free_b,
                "vg_used_bytes": max(0, size_b - free_b),
                "pv_count": _parse_int_safe(r.get("pv_count")) or 0,
                "lv_count": _parse_int_safe(r.get("lv_count")) or 0,
                "snap_count": _parse_int_safe(r.get("snap_count")) or 0,
                "vg_attr": str(r.get("vg_attr") or "").strip(),
                "extent_size_bytes": _parse_int_safe(r.get("vg_extent_size")) or 0,
            }
        )
    return out


SUPPORTED_CACHE_CHUNK_SIZES = ("32k", "64k", "128k", "256k", "512k", "1m", "2m")
_CACHE_CHUNK_BYTES_MAP: dict[str, int] = {
    "32k": 32 * 1024,
    "64k": 64 * 1024,
    "128k": 128 * 1024,
    "256k": 256 * 1024,
    "512k": 512 * 1024,
    "1m": 1024 * 1024,
    "2m": 2 * 1024 * 1024,
}
_CACHE_AUTO_CHUNK_ORDER = ("64k", "128k", "256k", "512k", "1m", "2m")
_CACHE_SAFE_MAX_CHUNKS = 850_000  # Margin below LVM's 1,000,000 max_chunks default
DEFAULT_CACHE_MIGRATION_THRESHOLD = 2048
MIN_CACHE_MIGRATION_THRESHOLD = 64
MAX_CACHE_MIGRATION_THRESHOLD = 1_048_576
_DEV_EXTENT_SUFFIX_RE = re.compile(r"\(\d+\)$")


def _parse_cache_settings(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for token in (raw or "").split(","):
        part = token.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k_clean = k.strip()
        v_clean = v.strip()
        if k_clean:
            out[k_clean] = v_clean
    return out


def _extract_pv_paths_from_devices(dev_entries: Sequence[str]) -> list[str]:
    paths: list[str] = []
    for entry in dev_entries:
        for tok in str(entry or "").split(","):
            cleaned = _DEV_EXTENT_SUFFIX_RE.sub("", tok.strip())
            if cleaned.startswith("/dev/") and cleaned not in paths:
                paths.append(cleaned)
    return paths


def recommend_lvm_cache_chunk_size(cache_bytes: int | None) -> str:
    """
    Pick the smallest dm-cache chunk size (64k..2m) that stays safely below
    LVM's 1,000,000 max-chunks limit so `--cachevol` never fails on large SSDs.
    """
    if cache_bytes is None or cache_bytes <= 0:
        return "256k"
    for label in _CACHE_AUTO_CHUNK_ORDER:
        if (cache_bytes // _CACHE_CHUNK_BYTES_MAP[label]) <= _CACHE_SAFE_MAX_CHUNKS:
            return label
    return "2m"


def normalize_cache_chunk_size(raw: str | None, *, cache_bytes: int | None = None) -> str:
    cleaned = (raw or "").strip().lower()
    if not cleaned or cleaned == "auto":
        return recommend_lvm_cache_chunk_size(cache_bytes)
    if cleaned.endswith("ib"):
        cleaned = cleaned[:-2]
    elif cleaned.endswith("b") and len(cleaned) > 1:
        cleaned = cleaned[:-1]
    if cleaned not in _CACHE_CHUNK_BYTES_MAP:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Invalid dm-cache chunk size {raw!r}.",
            f"Choose 'auto' or one of: {', '.join(SUPPORTED_CACHE_CHUNK_SIZES)}.",
        )
    return cleaned


def normalize_migration_threshold(raw: str | int | None) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise StorageError("VALIDATION_ERROR", f"Invalid migration_threshold {raw!r}.")
    cleaned = str(raw).strip().lower()
    if not cleaned:
        return None
    if cleaned == "default":
        return "default"
    try:
        val = int(cleaned)
    except ValueError as exc:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Invalid migration_threshold {raw!r} (expected integer {MIN_CACHE_MIGRATION_THRESHOLD}..{MAX_CACHE_MIGRATION_THRESHOLD} or 'default').",
        ) from exc
    if val < MIN_CACHE_MIGRATION_THRESHOLD or val > MAX_CACHE_MIGRATION_THRESHOLD:
        raise StorageError(
            "VALIDATION_ERROR",
            f"migration_threshold {val} out of range ({MIN_CACHE_MIGRATION_THRESHOLD}..{MAX_CACHE_MIGRATION_THRESHOLD} sectors).",
        )
    return str(val)


def _extract_cache_metrics(row: Mapping[str, Any]) -> dict[str, Any] | None:
    total_blocks = _parse_int_safe(row.get("cache_total_blocks"))
    used_blocks = _parse_int_safe(row.get("cache_used_blocks"))
    dirty_blocks = _parse_int_safe(row.get("cache_dirty_blocks"))
    read_hits = _parse_int_safe(row.get("cache_read_hits"))
    read_misses = _parse_int_safe(row.get("cache_read_misses"))
    write_hits = _parse_int_safe(row.get("cache_write_hits"))
    write_misses = _parse_int_safe(row.get("cache_write_misses"))
    cache_mode = str(row.get("cache_mode") or "").strip()
    cache_policy = str(row.get("cache_policy") or "").strip()
    cache_settings = str(row.get("cache_settings") or "").strip()
    chunk_size_bytes = _parse_int_safe(row.get("chunk_size"))
    if chunk_size_bytes is not None and chunk_size_bytes <= 0:
        chunk_size_bytes = None
    segtype = str(row.get("segtype") or "").strip()

    if segtype not in {"cache", "writecache"} and not cache_mode and total_blocks is None:
        return None

    used_pct: float | None = None
    if total_blocks and total_blocks > 0 and used_blocks is not None:
        used_pct = round(min(100.0, (used_blocks / total_blocks) * 100.0), 2)

    read_hit_pct: float | None = None
    if read_hits is not None and read_misses is not None and (read_hits + read_misses) > 0:
        read_hit_pct = round((read_hits / (read_hits + read_misses)) * 100.0, 2)

    write_hit_pct: float | None = None
    if write_hits is not None and write_misses is not None and (write_hits + write_misses) > 0:
        write_hit_pct = round((write_hits / (write_hits + write_misses)) * 100.0, 2)

    settings_map = _parse_cache_settings(cache_settings)
    mig_thresh = _parse_int_safe(settings_map.get("migration_threshold"))

    return {
        "type": "writecache" if segtype == "writecache" else "cache",
        "mode": cache_mode or ("writeback" if segtype == "writecache" else "writethrough"),
        "policy": cache_policy or ("smq" if segtype != "writecache" else None),
        "settings": cache_settings,
        "settings_map": settings_map,
        "migration_threshold": mig_thresh,
        "chunk_size_bytes": chunk_size_bytes,
        "total_blocks": total_blocks,
        "used_blocks": used_blocks,
        "used_percent": used_pct,
        "dirty_blocks": dirty_blocks,
        "read_hits": read_hits,
        "read_misses": read_misses,
        "read_hit_percent": read_hit_pct,
        "write_hits": write_hits,
        "write_misses": write_misses,
        "write_hit_percent": write_hit_pct,
        "data_devices": [],
        "meta_devices": [],
        "is_cachevol": True,
        "metadata_on_hdd": False,
        "data_on_hdd": False,
        "hdd_devices": [],
    }


def query_lvs() -> list[dict[str, Any]]:
    rows = _query_lvm_json(
        [
            "lvs",
            "-a",
            "--reportformat",
            "json",
            "--units",
            "b",
            "--nosuffix",
            "-o",
            (
                "lv_name,vg_name,lv_size,lv_attr,segtype,pool_lv,origin,"
                "data_percent,metadata_percent,copy_percent,raid_sync_action,"
                "raid_mismatch_count,lv_health_status,stripes,stripe_size,chunk_size,"
                "cache_mode,cache_policy,cache_settings,cache_total_blocks,cache_used_blocks,cache_dirty_blocks,"
                "cache_read_hits,cache_read_misses,cache_write_hits,cache_write_misses,devices"
            ),
        ],
        "lv",
    )

    # Deduplicate multi-segment rows by (vg, raw_lv_name) while merging segment types & devices
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        raw_name = str(r.get("lv_name") or "").strip()
        vg_name = str(r.get("vg_name") or "").strip()
        if not raw_name or not vg_name:
            continue
        key = (vg_name, raw_name)
        seg = str(r.get("segtype") or "").strip()
        devs = str(r.get("devices") or "").strip()
        if key not in by_key:
            merged = dict(r)
            merged["_segtypes"] = [seg] if seg else []
            merged["_devices_list"] = [devs] if devs else []
            by_key[key] = merged
        else:
            existing = by_key[key]
            if seg and seg not in existing["_segtypes"]:
                existing["_segtypes"].append(seg)
            if devs and devs not in existing["_devices_list"]:
                existing["_devices_list"].append(devs)
            if not existing.get("cache_mode") and r.get("cache_mode"):
                for ck in (
                    "cache_mode",
                    "cache_policy",
                    "cache_settings",
                    "chunk_size",
                    "cache_total_blocks",
                    "cache_used_blocks",
                    "cache_dirty_blocks",
                    "cache_read_hits",
                    "cache_read_misses",
                    "cache_write_hits",
                    "cache_write_misses",
                ):
                    existing[ck] = r.get(ck)

    # Map hidden subvolumes `[foo_tdata]` / `[foo_tdata_corig]` / `[foo_corig]` so parent
    # thin pools and cached LVs display their underlying RAID level, health, and cache metrics.
    internal_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for (vg_name, raw_name), item in by_key.items():
        if raw_name.startswith("[") and raw_name.endswith("]"):
            internal_by_key[(vg_name, raw_name[1:-1])] = item

    visible: list[dict[str, Any]] = []
    for (vg_name, raw_name), item in by_key.items():
        if raw_name.startswith("[") and raw_name.endswith("]"):
            continue
        attr = str(item.get("lv_attr") or "").strip()
        segtypes: list[str] = list(item.get("_segtypes") or [])
        primary_seg = segtypes[0] if segtypes else ""
        pool_lv = str(item.get("pool_lv") or "").strip().strip("[]")
        origin = str(item.get("origin") or "").strip().strip("[]")

        is_thinpool = primary_seg == "thin-pool" or (bool(attr) and attr[0] == "t")
        is_thin = primary_seg == "thin" or (bool(attr) and attr[0] == "V")
        is_active = len(attr) >= 5 and attr[4] == "a"
        is_open = len(attr) >= 6 and attr[5] == "o"

        cache_info = _extract_cache_metrics(item)
        raid_segtype = primary_seg if primary_seg.startswith("raid") or primary_seg == "striped" else ""
        raid_health = str(item.get("lv_health_status") or "").strip()
        raid_sync_pct = _parse_float_safe(item.get("copy_percent"))
        raid_sync_action = str(item.get("raid_sync_action") or "").strip()
        raid_mismatches = _parse_int_safe(item.get("raid_mismatch_count"))
        stripes = _parse_int_safe(item.get("stripes"))

        # Roll up thin-pool `_tdata` and cached `_corig` subvolumes
        raid_root = raw_name if raid_segtype else ""
        for sub_name in (f"{raw_name}_tdata", f"{raw_name}_corig", f"{raw_name}_tdata_corig"):
            sub = internal_by_key.get((vg_name, sub_name))
            if sub is None:
                continue
            if cache_info is None:
                cache_info = _extract_cache_metrics(sub)
            sub_segs = sub.get("_segtypes") or []
            sub_seg = sub_segs[0] if sub_segs else str(sub.get("segtype") or "").strip()
            if not raid_segtype and (sub_seg.startswith("raid") or sub_seg == "striped"):
                raid_segtype = sub_seg
                raid_root = sub_name
                raid_health = str(sub.get("lv_health_status") or "").strip() or raid_health
                sub_sync_pct = _parse_float_safe(sub.get("copy_percent"))
                if sub_sync_pct is not None:
                    raid_sync_pct = sub_sync_pct
                raid_sync_action = str(sub.get("raid_sync_action") or "").strip() or raid_sync_action
                raid_mismatches = (
                    _parse_int_safe(sub.get("raid_mismatch_count"))
                    if raid_mismatches is None
                    else raid_mismatches
                )
                stripes = _parse_int_safe(sub.get("stripes")) or stripes

        # Collect per-leg RAID image sub-LVs (e.g. `foo_rimage_0`, `foo_tdata_rimage_1`)
        raid_members: list[dict[str, Any]] = []
        if raid_segtype and raid_root:
            rimage_prefix = f"{raid_root}_rimage_"
            for (ivg, iname), iitem in sorted(internal_by_key.items()):
                if ivg != vg_name or not iname.startswith(rimage_prefix):
                    continue
                iattr = str(iitem.get("lv_attr") or "").strip()
                ihealth = str(iitem.get("lv_health_status") or "").strip()
                idevs = list(iitem.get("_devices_list") or [])
                is_partial = (len(iattr) >= 9 and iattr[8] == "p") or ("partial" in ihealth.lower())
                is_missing = any("unknown" in d.lower() or "missing" in d.lower() for d in idevs)
                raid_members.append(
                    {
                        "sub_lv": iname,
                        "devices": idevs,
                        "lv_attr": iattr,
                        "health": ihealth or ("partial" if is_partial else "ok"),
                        "is_faulty": bool(
                            is_partial
                            or is_missing
                            or (ihealth and ihealth.lower() not in {"ok", "healthy"})
                        ),
                    }
                )

        cache_pool_lv = ""
        if cache_info is not None:
            if is_thinpool:
                tdata_sub = internal_by_key.get((vg_name, f"{raw_name}_tdata"))
                if tdata_sub is not None:
                    cache_pool_lv = str(tdata_sub.get("pool_lv") or "").strip().strip("[]")
            if not cache_pool_lv:
                cache_pool_lv = pool_lv if primary_seg in {"cache", "writecache"} else ""
            cache_info["cache_lv"] = cache_pool_lv
            if cache_pool_lv:
                cdata_sub = internal_by_key.get((vg_name, f"{cache_pool_lv}_cdata"))
                cmeta_sub = internal_by_key.get((vg_name, f"{cache_pool_lv}_cmeta"))
                cvol_sub = internal_by_key.get((vg_name, cache_pool_lv))
                if cdata_sub is not None or cmeta_sub is not None:
                    cache_info["is_cachevol"] = False
                    cache_info["data_devices"] = _extract_pv_paths_from_devices(
                        (cdata_sub or {}).get("_devices_list") or []
                    )
                    cache_info["meta_devices"] = _extract_pv_paths_from_devices(
                        (cmeta_sub or {}).get("_devices_list") or []
                    )
                elif cvol_sub is not None:
                    cvol_devs = _extract_pv_paths_from_devices(cvol_sub.get("_devices_list") or [])
                    cache_info["is_cachevol"] = True
                    cache_info["data_devices"] = list(cvol_devs)
                    cache_info["meta_devices"] = list(cvol_devs)

        role = "thin-pool" if is_thinpool else ("thin" if is_thin else "thick")
        visible.append(
            {
                "lv_name": raw_name,
                "vg_name": vg_name,
                "dev_path": f"/dev/{vg_name}/{raw_name}",
                "lv_size_bytes": _parse_int_safe(item.get("lv_size")) or 0,
                "lv_attr": attr,
                "role": role,
                "segtype": primary_seg,
                "raid_type": raid_segtype or None,
                "stripes": stripes,
                "raid_health": raid_health or ("ok" if raid_segtype else None),
                "raid_sync_percent": raid_sync_pct,
                "raid_sync_action": raid_sync_action or None,
                "raid_mismatches": raid_mismatches,
                "raid_members": raid_members,
                "pool_lv": pool_lv if is_thin else "",
                "origin": origin if not origin.endswith("_corig") else "",
                "is_active": is_active,
                "is_open": is_open,
                "data_percent": _parse_float_safe(item.get("data_percent")),
                "metadata_percent": _parse_float_safe(item.get("metadata_percent")),
                "cached": cache_info is not None,
                "cache": cache_info,
                "pool_cached": False,
                "pool_cache": None,
                "fstype": "",
                "mountpoints": [],
                "devices": ", ".join(item.get("_devices_list") or []),
            }
        )

    pool_cache_map: dict[tuple[str, str], dict[str, Any]] = {
        (lv["vg_name"], lv["lv_name"]): dict(lv["cache"])
        for lv in visible
        if lv.get("role") == "thin-pool" and lv.get("cached") and isinstance(lv.get("cache"), Mapping)
    }
    for lv in visible:
        if lv.get("role") == "thin" and lv.get("pool_lv"):
            pcache = pool_cache_map.get((lv["vg_name"], lv["pool_lv"]))
            if pcache is not None:
                lv["pool_cached"] = True
                lv["pool_cache"] = dict(pcache)

    return visible


def _protected_parttype_reason(parttype: str) -> str:
    raw = (parttype or "").strip()
    if not raw:
        return ""
    up = raw.upper()
    if up in PROTECTED_PARTTYPE_GUIDS:
        return f"Protected partition type ({PROTECTED_PARTTYPE_GUIDS[up]})"
    lo = raw.lower()
    if lo in PROTECTED_MBR_PARTTYPES:
        return f"Protected partition type ({PROTECTED_MBR_PARTTYPES[lo]})"
    return ""


def _extract_part_number(name: str, raw_partn: Any) -> int | None:
    parsed = _parse_int_safe(raw_partn)
    if parsed is not None and parsed > 0:
        return parsed
    m = re.search(r"(\d+)$", (name or "").strip())
    return int(m.group(1)) if m else None


def inspect_disk_segments(disk: Mapping[str, Any]) -> dict[str, Any]:
    """
    Compute ordered partition and usable unallocated free-space segments for `disk`.

    Uses `sfdisk -J` when available and valid; otherwise falls back cleanly to `lsblk`
    partition sizes and disk capacity so mocked or uninitialized disks behave smoothly.
    """
    dname = str(disk.get("name") or "").strip()
    total_bytes = max(0, int(disk.get("size_bytes") or 0))
    pttype = str(disk.get("pttype") or "").strip().lower()
    ro = bool(disk.get("readonly"))
    partitions = [dict(p) for p in (disk.get("partitions") or []) if isinstance(p, Mapping)]

    # Whole disks occupied by mdraid members, whole-disk PVs, or raw filesystems
    # have no partition table and must NEVER advertise unallocated free space for adding partitions.
    whole_disk_occupied = (
        len(partitions) == 0
        and not pttype
        and (
            bool(disk.get("in_use"))
            or bool(disk.get("protected"))
            or bool(disk.get("is_pv"))
            or bool(disk.get("fstype"))
            or bool(disk.get("md_array"))
            or bool(disk.get("holders"))
        )
    )
    if whole_disk_occupied:
        return {
            "pttype": "",
            "sector_size": 512,
            "total_bytes": total_bytes,
            "allocated_bytes": 0,
            "unallocated_bytes": 0,
            "largest_free_bytes": 0,
            "can_add_partition": False,
            "segments": [],
        }

    part_by_canon: dict[str, Mapping[str, Any]] = {}
    for part in partitions:
        for alias in nc.canonical_dev_identities(str(part.get("name") or "")):
            part_by_canon[alias] = part

    def _build_part_seg(
        start_b: int,
        size_b: int,
        *,
        name: str,
        partn: int | None,
        part_meta: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        meta = part_meta or {}
        return {
            "kind": "part",
            "name": name,
            "partn": partn,
            "start_bytes": start_b,
            "size_bytes": size_b,
            "end_bytes": start_b + size_b,
            "fstype": str(meta.get("fstype") or ""),
            "label": str(meta.get("label") or ""),
            "partlabel": str(meta.get("partlabel") or ""),
            "parttype": str(meta.get("parttype") or ""),
            "is_pv": bool(meta.get("is_pv")),
            "vg_name": str(meta.get("vg_name") or ""),
            "mounts": list(meta.get("mounts") or []),
            "protected": bool(meta.get("protected")),
            "in_use": bool(meta.get("in_use")),
            "on_os_disk": bool(meta.get("on_os_disk")),
        }

    segments: list[dict[str, Any]] = []
    sector_size = 512
    used_sfdisk = False

    if dname and total_bytes > 0 and shutil.which("sfdisk"):
        res = nc.run_capture(["sfdisk", "-J", dname], timeout=15)
        if res.returncode == 0 and res.stdout.strip():
            try:
                payload = json.loads(res.stdout)
            except json.JSONDecodeError:
                payload = None
            pt = payload.get("partitiontable") if isinstance(payload, Mapping) else None
            if isinstance(pt, Mapping):
                used_sfdisk = True
                pt_label = str(pt.get("label") or "").strip().lower()
                if pt_label:
                    pttype = pt_label
                sector_size = _parse_int_safe(pt.get("sectorsize")) or 512
                firstlba = _parse_int_safe(pt.get("firstlba"))
                lastlba = _parse_int_safe(pt.get("lastlba"))
                usable_start = (
                    max(0, firstlba * sector_size)
                    if firstlba is not None
                    else min(total_bytes, 2048 * sector_size)
                )
                usable_end = (
                    min(total_bytes, (lastlba + 1) * sector_size)
                    if (lastlba is not None and (firstlba is None or lastlba >= firstlba))
                    else total_bytes
                )

                raw_parts = pt.get("partitions")
                part_segs: list[dict[str, Any]] = []
                if isinstance(raw_parts, list):
                    for idx, sp in enumerate(raw_parts, start=1):
                        if not isinstance(sp, Mapping):
                            continue
                        start_sec = _parse_int_safe(sp.get("start"))
                        size_sec = _parse_int_safe(sp.get("size"))
                        if start_sec is None or size_sec is None or size_sec <= 0:
                            continue
                        sp_type = str(sp.get("type") or "").strip().lower()
                        if pttype == "dos" and sp_type in {"5", "05", "f", "0f", "85"}:
                            continue
                        node = str(sp.get("node") or "").strip()
                        matched_meta: Mapping[str, Any] | None = None
                        if node:
                            for alias in nc.canonical_dev_identities(node):
                                if alias in part_by_canon:
                                    matched_meta = part_by_canon[alias]
                                    break
                        pnum = _extract_part_number(node, matched_meta.get("partn") if matched_meta else idx)
                        part_segs.append(
                            _build_part_seg(
                                start_sec * sector_size,
                                size_sec * sector_size,
                                name=node or str((matched_meta or {}).get("name") or ""),
                                partn=pnum,
                                part_meta=matched_meta,
                            )
                        )
                part_segs.sort(key=lambda item: (item["start_bytes"], item["end_bytes"]))
                cursor = usable_start
                for pe in part_segs:
                    if pe["start_bytes"] - cursor >= _MIN_FREE_GAP_BYTES:
                        segments.append(
                            {
                                "kind": "free",
                                "start_bytes": cursor,
                                "size_bytes": pe["start_bytes"] - cursor,
                                "end_bytes": pe["start_bytes"],
                                "usable": True,
                            }
                        )
                    segments.append(pe)
                    cursor = max(cursor, pe["end_bytes"])
                if usable_end - cursor >= _MIN_FREE_GAP_BYTES:
                    segments.append(
                        {
                            "kind": "free",
                            "start_bytes": cursor,
                            "size_bytes": usable_end - cursor,
                            "end_bytes": usable_end,
                            "usable": True,
                        }
                    )

    if not used_sfdisk and total_bytes > 0:
        ordered_parts = sorted(
            partitions,
            key=lambda p: (
                _extract_part_number(str(p.get("name") or ""), p.get("partn")) or 9999,
                str(p.get("name") or ""),
            ),
        )
        if ordered_parts:
            # Without real partition offsets we must not fabricate free gaps on a
            # partitioned disk; keep the size summary only and refuse new partitions.
            for idx, p in enumerate(ordered_parts, start=1):
                sz = max(0, int(p.get("size_bytes") or 0))
                pname = str(p.get("name") or "").strip()
                pnum = _extract_part_number(pname, p.get("partn")) or idx
                segments.append(
                    _build_part_seg(0, sz, name=pname, partn=pnum, part_meta=p)
                )
        elif total_bytes >= _MIN_FREE_GAP_BYTES:
            segments.append(
                {
                    "kind": "free",
                    "start_bytes": 0,
                    "size_bytes": total_bytes,
                    "end_bytes": total_bytes,
                    "usable": True,
                }
            )

    allocated_bytes = sum(int(s["size_bytes"]) for s in segments if s.get("kind") == "part")
    free_segs = [s for s in segments if s.get("kind") == "free" and s.get("usable", True)]
    unallocated_bytes = sum(int(s["size_bytes"]) for s in free_segs)
    largest_free_bytes = max((int(s["size_bytes"]) for s in free_segs), default=0)

    can_add = bool(not ro and largest_free_bytes >= _MIN_FREE_GAP_BYTES)
    if pttype == "dos" and len(partitions) >= 4:
        # Without an existing extended partition container, MBR supports at most 4 primary partitions.
        has_logical = any(
            (_extract_part_number(str(p.get("name") or ""), p.get("partn")) or 0) >= 5
            for p in partitions
        )
        if not has_logical:
            can_add = False

    return {
        "pttype": pttype,
        "sector_size": sector_size,
        "total_bytes": total_bytes,
        "allocated_bytes": allocated_bytes,
        "unallocated_bytes": unallocated_bytes,
        "largest_free_bytes": largest_free_bytes,
        "can_add_partition": can_add,
        "segments": segments,
    }


def _query_lsblk_raw() -> list[dict[str, Any]]:
    if not shutil.which("lsblk"):
        return []
    res = nc.run_capture(
        [
            "lsblk",
            "-J",
            "-b",
            "-p",
            "-o",
            (
                "NAME,KNAME,PKNAME,TYPE,SIZE,MODEL,SERIAL,TRAN,ROTA,RM,RO,"
                "FSTYPE,LABEL,UUID,PARTTYPE,PARTLABEL,PARTN,PTTYPE,MOUNTPOINT,MOUNTPOINTS"
            ),
        ],
        timeout=30,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []
    try:
        parsed = json.loads(res.stdout)
    except json.JSONDecodeError:
        return []
    raw_devs = parsed.get("blockdevices")
    if not isinstance(raw_devs, list):
        return []
    return [dict(item) for item in raw_devs if isinstance(item, Mapping)]


def query_block_devices(
    pvs: Sequence[Mapping[str, Any]] | None = None,
    *,
    lsblk_nodes: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    raw_devs = list(lsblk_nodes) if lsblk_nodes is not None else _query_lsblk_raw()
    if not raw_devs:
        return []

    pv_list = list(pvs) if pvs is not None else query_pvs()
    pv_by_canon: dict[str, Mapping[str, Any]] = {}
    for pv in pv_list:
        pv_name = str(pv.get("pv_name") or "").strip()
        if pv_name:
            for alias in nc.canonical_dev_identities(pv_name):
                pv_by_canon[alias] = pv

    def _match_pv(dev_name: str) -> Mapping[str, Any] | None:
        for alias in nc.canonical_dev_identities(dev_name):
            if alias in pv_by_canon:
                return pv_by_canon[alias]
        return None

    def _inspect_subtree(node: Mapping[str, Any]) -> dict[str, Any]:
        mounts = _extract_node_mounts(node)
        sys_mounts = [m for m in mounts if _is_protected_mount(m)]
        node_type = str(node.get("type") or "").strip().lower()
        dev_name = str(node.get("name") or "").strip()
        node_fstype = str(node.get("fstype") or "").strip().lower()
        zfs_member = node_fstype in {"zfs_member", "zfs"}
        matched_pv = _match_pv(dev_name) if dev_name else None
        vgs: list[str] = []
        if matched_pv and matched_pv.get("vg_name"):
            vgs.append(str(matched_pv["vg_name"]))
        has_holders = node_type not in {"disk", "part"}

        for child in node.get("children") or []:
            if not isinstance(child, Mapping):
                continue
            sub = _inspect_subtree(child)
            zfs_member = zfs_member or bool(sub["zfs_member"])
            for m in sub["mounts"]:
                if m not in mounts:
                    mounts.append(m)
            for sm in sub["system_mounts"]:
                if sm not in sys_mounts:
                    sys_mounts.append(sm)
            for vg in sub["vgs"]:
                if vg not in vgs:
                    vgs.append(vg)
            if sub["has_holders"] or str(child.get("type") or "").lower() not in {"part"}:
                has_holders = True

        return {
            "mounts": mounts,
            "system_mounts": sys_mounts,
            "vgs": vgs,
            "pv": matched_pv,
            "has_holders": has_holders,
            "zfs_member": zfs_member,
        }

    disks: list[dict[str, Any]] = []
    for raw_disk in raw_devs:
        if not isinstance(raw_disk, Mapping):
            continue
        dtype = str(raw_disk.get("type") or "").strip().lower()
        dname = str(raw_disk.get("name") or "").strip()
        base = Path(dname).name.lower()
        if dtype != "disk" or not dname or base.startswith(_SKIP_DISK_PREFIXES) or _ZVOL_KNAME_RE.match(base):
            continue

        media = _classify_media(raw_disk)
        ro = _parse_bool_lsblk(raw_disk.get("ro"))
        disk_sub = _inspect_subtree(raw_disk)

        reasons: list[str] = []
        if disk_sub["system_mounts"]:
            reasons.append(f"OS/system mount ({', '.join(disk_sub['system_mounts'])})")
        other_mounts = [
            m for m in disk_sub["mounts"] if m not in disk_sub["system_mounts"]
        ]
        if other_mounts:
            reasons.append(f"Mounted ({', '.join(other_mounts)})")
        if disk_sub["vgs"]:
            reasons.append(f"In LVM VG ({', '.join(disk_sub['vgs'])})")
        elif disk_sub["has_holders"]:
            reasons.append("Has active LVM/RAID/DM holders")
        if disk_sub["zfs_member"]:
            reasons.append("ZFS pool member")
        if ro:
            reasons.append("Read-only device")

        is_system = bool(disk_sub["system_mounts"])
        in_use = bool(reasons)

        partitions: list[dict[str, Any]] = []
        for child in raw_disk.get("children") or []:
            if not isinstance(child, Mapping):
                continue
            ctype = str(child.get("type") or "").strip().lower()
            cname = str(child.get("name") or "").strip()
            if ctype != "part" or not cname:
                continue
            csub = _inspect_subtree(child)
            cpv = csub["pv"]
            cro = _parse_bool_lsblk(child.get("ro")) or ro
            c_reasons: list[str] = []
            if csub["system_mounts"]:
                c_reasons.append(f"System mount ({', '.join(csub['system_mounts'])})")
            c_other_mounts = [
                m for m in csub["mounts"] if m not in csub["system_mounts"]
            ]
            if c_other_mounts:
                c_reasons.append(f"Mounted ({', '.join(c_other_mounts)})")
            if csub["vgs"]:
                c_reasons.append(f"LVM PV in VG '{', '.join(csub['vgs'])}'")
            elif csub["has_holders"]:
                c_reasons.append("Has active DM/RAID holders")
            if csub["zfs_member"]:
                c_reasons.append("ZFS pool member")
            if cro:
                c_reasons.append("Read-only")

            ptype_str = str(child.get("parttype") or "").strip()
            ptype_prot_reason = _protected_parttype_reason(ptype_str)
            part_own_protected = bool(csub["system_mounts"]) or bool(ptype_prot_reason)
            if ptype_prot_reason and not csub["system_mounts"]:
                c_reasons.append(ptype_prot_reason)

            holders_names = [
                str(gc.get("name") or "").strip()
                for gc in (child.get("children") or [])
                if isinstance(gc, Mapping) and gc.get("name")
            ]

            part_num = _extract_part_number(cname, child.get("partn"))
            partitions.append(
                {
                    "name": cname,
                    "kname": str(child.get("kname") or ""),
                    "partn": part_num,
                    "size_bytes": _parse_int_safe(child.get("size")) or 0,
                    "fstype": str(child.get("fstype") or "").strip(),
                    "label": str(child.get("label") or "").strip(),
                    "partlabel": str(child.get("partlabel") or "").strip(),
                    "parttype": ptype_str,
                    "uuid": str(child.get("uuid") or "").strip(),
                    "mounts": csub["mounts"],
                    "holders": holders_names,
                    "is_pv": cpv is not None,
                    "vg_name": str(cpv.get("vg_name") or "") if cpv else "",
                    "media": media,
                    "protected": part_own_protected,
                    "on_os_disk": is_system,
                    "in_use": bool(c_reasons),
                    "reasons": c_reasons,
                    "can_format": not bool(c_reasons) and not part_own_protected,
                    "can_pvcreate": not bool(c_reasons) and not part_own_protected,
                    "can_delete": not bool(c_reasons) and not part_own_protected,
                }
            )

        disk_pv = disk_sub["pv"]
        disk_holders = [
            str(c.get("name") or "").strip()
            for c in (raw_disk.get("children") or [])
            if isinstance(c, Mapping)
            and str(c.get("type") or "").strip().lower() != "part"
            and c.get("name")
        ]
        disk_entry: dict[str, Any] = {
            "name": dname,
            "kname": str(raw_disk.get("kname") or ""),
            "size_bytes": _parse_int_safe(raw_disk.get("size")) or 0,
            "model": str(raw_disk.get("model") or "").strip(),
            "serial": str(raw_disk.get("serial") or "").strip(),
            "tran": str(raw_disk.get("tran") or "").strip(),
            "pttype": str(raw_disk.get("pttype") or "").strip().lower(),
            "media": media,
            "rotational": media == "hdd",
            "removable": _parse_bool_lsblk(raw_disk.get("rm")),
            "readonly": ro,
            "fstype": str(raw_disk.get("fstype") or "").strip(),
            "label": str(raw_disk.get("label") or "").strip(),
            "uuid": str(raw_disk.get("uuid") or "").strip(),
            "mounts": disk_sub["mounts"],
            "holders": disk_holders,
            "is_pv": disk_pv is not None,
            "vg_name": str(disk_pv.get("vg_name") or "") if disk_pv else "",
            "vgs": disk_sub["vgs"],
            "protected": is_system,
            "in_use": in_use,
            "reasons": reasons,
            "can_partition": not in_use and not is_system,
            "can_pvcreate": not in_use and not is_system and len(partitions) == 0,
            "can_pvcreate_with_wipe": not in_use and not is_system,
            "partitions": partitions,
        }
        seg_info = inspect_disk_segments(disk_entry)
        disk_entry["pttype"] = seg_info["pttype"] or disk_entry["pttype"]
        disk_entry["unallocated_bytes"] = seg_info["unallocated_bytes"]
        disk_entry["largest_free_bytes"] = seg_info["largest_free_bytes"]
        disk_entry["can_add_partition"] = seg_info["can_add_partition"]
        disk_entry["segments"] = seg_info["segments"]
        disks.append(disk_entry)

    return disks


def parse_proc_mdstat(mdstat_path: Path = Path("/proc/mdstat")) -> dict[str, dict[str, Any]]:
    """Parse `/proc/mdstat` into `{kname: {...}}` metadata."""
    txt = nc.read_text_safe(mdstat_path)
    if not txt:
        return {}

    arrays: dict[str, dict[str, Any]] = {}
    current_kname: str | None = None
    header_re = re.compile(r"^(md\S+)\s*:\s*(.+)$")
    member_re = re.compile(r"^([A-Za-z0-9_.-]+)\[(\d+)\](?:\(([A-Z]+)\))?$")
    blocks_re = re.compile(r"\b(\d+)\s+blocks\b")
    super_re = re.compile(r"\bsuper\s+([0-9.]+)\b")
    chunk_re = re.compile(r"\b(\d+)k\s+chunks?\b", re.IGNORECASE)
    slot_re = re.compile(r"\[(\d+)/(\d+)\]\s+\[([U_]+)\]")
    sync_re = re.compile(r"\b(recovery|resync|reshape|check)\s*=\s*([\d.]+)%", re.IGNORECASE)

    for raw_line in txt.splitlines():
        line = raw_line.rstrip("\r")
        stripped = line.strip()
        if not stripped or stripped.startswith(("Personalities", "unused devices")):
            current_kname = None
            continue

        hm = header_re.match(line)
        if hm:
            kname = hm.group(1).strip()
            rest = hm.group(2).strip().split()
            state_parts: list[str] = []
            raid_level = ""
            members: list[dict[str, Any]] = []
            for idx, tok in enumerate(rest):
                if idx == 0 and tok.lower() in {"active", "inactive"}:
                    state_parts.append(tok.lower())
                    continue
                if tok.startswith("(") and tok.endswith(")"):
                    state_parts.append(tok.strip("()").lower())
                    continue
                mm = member_re.match(tok)
                if mm:
                    dev_k = mm.group(1)
                    flags = mm.group(3) or ""
                    dev_path = dev_k if dev_k.startswith("/dev/") else f"/dev/{dev_k}"
                    is_spare = "S" in flags
                    is_faulty = "F" in flags
                    m_state = "faulty" if is_faulty else ("spare" if is_spare else "active")
                    members.append(
                        {
                            "device": dev_path,
                            "slot": int(mm.group(2)),
                            "state": m_state,
                            "is_spare": is_spare,
                            "is_faulty": is_faulty,
                        }
                    )
                    continue
                low = tok.lower()
                if low in {"raid0", "raid1", "raid4", "raid5", "raid6", "raid10", "linear", "multipath"}:
                    raid_level = low
            entry: dict[str, Any] = {
                "kname": kname,
                "name": f"/dev/{kname}",
                "state": ", ".join(state_parts) if state_parts else "active",
                "raid_level": raid_level,
                "members": members,
                "size_bytes": 0,
                "metadata": "",
                "chunk_kb": None,
                "raid_devices": None,
                "active_devices": None,
                "sync_action": "",
                "sync_percent": None,
            }
            arrays[kname] = entry
            current_kname = kname
            continue

        if current_kname and (raw_line.startswith((" ", "\t")) or not header_re.match(line)):
            cur = arrays[current_kname]
            bm = blocks_re.search(line)
            if bm:
                cur["size_bytes"] = int(bm.group(1)) * 1024
            sm = super_re.search(line)
            if sm:
                cur["metadata"] = sm.group(1)
            cm = chunk_re.search(line)
            if cm:
                cur["chunk_kb"] = int(cm.group(1))
            slm = slot_re.search(line)
            if slm:
                cur["raid_devices"] = int(slm.group(1))
                cur["active_devices"] = int(slm.group(2))
                if "_" in slm.group(3) and "degraded" not in cur["state"]:
                    cur["state"] = f"{cur['state']}, degraded"
            sym = sync_re.search(line)
            if sym:
                cur["sync_action"] = sym.group(1).lower()
                try:
                    cur["sync_percent"] = float(sym.group(2))
                except ValueError:
                    pass

    return arrays


def parse_mdadm_detail(output: str) -> dict[str, Any]:
    """Parse `mdadm --detail <dev>` text output cleanly."""
    if not output or not output.strip():
        return {}

    info: dict[str, Any] = {"members": []}
    in_table = False
    member_row_re = re.compile(
        r"^\s*\d+\s+\d+\s+\d+\s+(\d+|-)\s+(.+?)\s+(/dev/\S+)\s*$"
    )
    chunk_val_re = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kKmMgG])?(?:i?[bB])?\s*$")
    pct_val_re = re.compile(r"([\d.]+)%")

    for raw in output.splitlines():
        line = raw.rstrip("\r")
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("Number") and "Major" in stripped and "RaidDevice" in stripped:
            in_table = True
            continue
        if in_table:
            rm = member_row_re.match(line)
            if rm:
                slot_raw = rm.group(1)
                state_str = " ".join(rm.group(2).split()).lower()
                dev_path = rm.group(3).strip()
                is_spare = "spare" in state_str
                is_faulty = "faulty" in state_str
                info["members"].append(
                    {
                        "device": dev_path,
                        "slot": int(slot_raw) if slot_raw.isdigit() else None,
                        "state": state_str,
                        "is_spare": is_spare,
                        "is_faulty": is_faulty,
                    }
                )
            continue

        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        k_norm = key.strip().lower()
        v_str = val.strip()
        if k_norm == "version":
            info["metadata"] = v_str
        elif k_norm == "raid level":
            info["raid_level"] = v_str.lower()
        elif k_norm == "array size":
            first_tok = (v_str.split() or [""])[0]
            if first_tok.isdigit():
                info["size_bytes"] = int(first_tok) * 1024
        elif k_norm == "raid devices":
            if v_str.isdigit():
                info["raid_devices"] = int(v_str)
        elif k_norm == "total devices":
            if v_str.isdigit():
                info["total_devices"] = int(v_str)
        elif k_norm == "active devices":
            if v_str.isdigit():
                info["active_devices"] = int(v_str)
        elif k_norm == "working devices":
            if v_str.isdigit():
                info["working_devices"] = int(v_str)
        elif k_norm == "failed devices":
            if v_str.isdigit():
                info["failed_devices"] = int(v_str)
        elif k_norm == "spare devices":
            if v_str.isdigit():
                info["spare_devices"] = int(v_str)
        elif k_norm == "state":
            info["state"] = " ".join(v_str.split()).lower()
        elif k_norm == "chunk size":
            cm = chunk_val_re.match(v_str)
            if cm:
                num = float(cm.group(1))
                unit = (cm.group(2) or "k").lower()
                kb = int(num * 1024) if unit == "m" else (int(num // 1024) if unit == "b" else int(num))
                if kb > 0:
                    info["chunk_kb"] = kb
        elif k_norm == "uuid":
            info["uuid"] = v_str
        elif k_norm == "name":
            # e.g. 'mulberry:0  (local to host mulberry)' -> strip parenthesized note
            cleaned_name = re.sub(r"\s*\(.*?\)\s*$", "", v_str).strip()
            info["array_name"] = cleaned_name
        elif k_norm in {"rebuild status", "resync status", "check status", "reshape status"}:
            info["sync_action"] = k_norm.split()[0]
            pm = pct_val_re.search(v_str)
            if pm:
                try:
                    info["sync_percent"] = float(pm.group(1))
                except ValueError:
                    pass

    return info


def _collect_md_subtree_info(
    node: Mapping[str, Any],
    *,
    pv_by_canon: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Collect mounts, system mounts, and non-MD child holders under an `lsblk` MD node.

    Unmounted direct child partition nodes with no PV/RAID/ZFS signatures and no
    active descendants (e.g. stale `md0p1` / `md0p9` kernel nodes left behind after
    an interrupted teardown) are tracked separately in ``stale_holders`` so they
    do not make an otherwise idle MD array look busy.
    """
    mounts = _extract_node_mounts(node)
    sys_mounts = [m for m in mounts if _is_protected_mount(m)]
    holders: list[str] = []
    active_holders: list[str] = []
    stale_holders: list[str] = []
    outer_mds: list[str] = []
    pv_lookup = pv_by_canon or {}

    for child in node.get("children") or []:
        if not isinstance(child, Mapping):
            continue
        cname = str(child.get("name") or "").strip()
        ctype = str(child.get("type") or "").strip().lower()
        ckname = str(child.get("kname") or "").strip()
        c_fstype = str(child.get("fstype") or "").strip().lower()
        child_is_md = bool(
            ctype.startswith("raid") or ctype == "md" or _MD_KNAME_RE.match(ckname)
        )
        sub = _collect_md_subtree_info(child, pv_by_canon=pv_lookup)
        for m in sub["mounts"]:
            if m not in mounts:
                mounts.append(m)
        for sm in sub["system_mounts"]:
            if sm not in sys_mounts:
                sys_mounts.append(sm)
        if child_is_md:
            if cname and cname not in outer_mds:
                outer_mds.append(cname)
        if cname and cname not in holders:
            holders.append(cname)

        child_is_pv = bool(
            c_fstype == "lvm2_member"
            or any(
                alias in pv_lookup
                for alias in nc.canonical_dev_identities(cname)
            )
        )
        child_is_active = bool(
            child_is_md
            or child_is_pv
            or sub["mounts"]
            or sub["system_mounts"]
            or sub["active_holders"]
            or sub["outer_mds"]
            or bool(c_fstype)
            or ctype not in {"part"}
        )
        if cname:
            if child_is_active:
                if cname not in active_holders:
                    active_holders.append(cname)
            elif ctype == "part":
                if cname not in stale_holders:
                    stale_holders.append(cname)

    return {
        "mounts": mounts,
        "system_mounts": sys_mounts,
        "holders": holders,
        "active_holders": active_holders,
        "stale_holders": stale_holders,
        "outer_mds": outer_mds,
    }


def query_md_arrays(
    pvs: Sequence[Mapping[str, Any]] | None = None,
    disks: Sequence[Mapping[str, Any]] | None = None,
    *,
    lsblk_nodes: Sequence[Mapping[str, Any]] | None = None,
    proc_mounts: Sequence[Mapping[str, str]] | None = None,
    mdstat_path: Path = Path("/proc/mdstat"),
) -> list[dict[str, Any]]:
    """Discover software MD RAID (`mdadm`) arrays, including nested arrays and upper LVM VGs."""
    raw_nodes = list(lsblk_nodes) if lsblk_nodes is not None else _query_lsblk_raw()
    mdstat_map = parse_proc_mdstat(mdstat_path)
    pv_list = list(pvs) if pvs is not None else query_pvs()
    mounts = list(proc_mounts) if proc_mounts is not None else parse_proc_mounts()

    pv_by_canon: dict[str, Mapping[str, Any]] = {}
    for pv in pv_list:
        for alias in nc.canonical_dev_identities(str(pv.get("pv_name") or "")):
            pv_by_canon[alias] = pv

    # Gather all kname -> fstype/child info from lsblk so mocked lsblk tests on live hosts stay isolated
    lsblk_disk_by_kname: dict[str, Mapping[str, Any]] = {}
    lsblk_md_by_kname: dict[str, dict[str, Any]] = {}

    def _walk(node: Mapping[str, Any], parent_name: str = "") -> None:
        n_name = str(node.get("name") or "").strip()
        n_kname = str(node.get("kname") or "").strip() or (Path(n_name).name if n_name else "")
        n_type = str(node.get("type") or "").strip().lower()
        if n_kname and n_type in {"disk", "part"}:
            lsblk_disk_by_kname[n_kname] = node
        is_md = n_type.startswith("raid") or n_type == "md" or (
            n_type != "part" and bool(n_kname) and _MD_KNAME_RE.match(n_kname)
        )
        if is_md and n_kname:
            sub = _collect_md_subtree_info(node, pv_by_canon=pv_by_canon)
            rec = lsblk_md_by_kname.setdefault(
                n_kname,
                {
                    "kname": n_kname,
                    "name": n_name or f"/dev/{n_kname}",
                    "raid_level": n_type if n_type.startswith("raid") else "",
                    "size_bytes": _parse_int_safe(node.get("size")) or 0,
                    "fstype": str(node.get("fstype") or "").strip(),
                    "label": str(node.get("label") or "").strip(),
                    "uuid": str(node.get("uuid") or "").strip(),
                    "parents": [],
                    "holders": [],
                    "active_holders": [],
                    "stale_holders": [],
                    "outer_mds": [],
                    "mounts": [],
                    "system_mounts": [],
                },
            )
            if not rec["size_bytes"] and _parse_int_safe(node.get("size")):
                rec["size_bytes"] = _parse_int_safe(node.get("size")) or 0
            if not rec["fstype"] and node.get("fstype"):
                rec["fstype"] = str(node.get("fstype") or "").strip()
            if parent_name and parent_name not in rec["parents"]:
                rec["parents"].append(parent_name)
            for h in sub["holders"]:
                if h not in rec["holders"]:
                    rec["holders"].append(h)
            for ah in sub["active_holders"]:
                if ah not in rec["active_holders"]:
                    rec["active_holders"].append(ah)
            for sh in sub["stale_holders"]:
                if sh not in rec["stale_holders"]:
                    rec["stale_holders"].append(sh)
            for om in sub["outer_mds"]:
                if om not in rec["outer_mds"]:
                    rec["outer_mds"].append(om)
            for m in sub["mounts"]:
                if m not in rec["mounts"]:
                    rec["mounts"].append(m)
            for sm in sub["system_mounts"]:
                if sm not in rec["system_mounts"]:
                    rec["system_mounts"].append(sm)

        for child in node.get("children") or []:
            if isinstance(child, Mapping):
                _walk(child, parent_name=n_name)

    for top in raw_nodes:
        if isinstance(top, Mapping):
            _walk(top)

    # Determine which arrays from mdstat belong in this snapshot
    explicit_mdstat = mdstat_path != Path("/proc/mdstat")
    candidate_knames: list[str] = list(lsblk_md_by_kname.keys())
    for kname, m_entry in mdstat_map.items():
        if kname in lsblk_md_by_kname:
            continue
        include = explicit_mdstat or not raw_nodes
        if not include:
            for mem in m_entry.get("members") or []:
                mk = Path(str(mem.get("device") or "")).name
                disk_node = lsblk_disk_by_kname.get(mk)
                if disk_node and str(disk_node.get("fstype") or "").strip() == "linux_raid_member":
                    include = True
                    break
        if include:
            candidate_knames.append(kname)

    media_lookup: dict[str, str] = {}
    for d in disks or ():
        d_media = str(d.get("media") or "hdd")
        for alias in nc.canonical_dev_identities(str(d.get("name") or "")):
            media_lookup[alias] = d_media
        for p in d.get("partitions") or ():
            for alias in nc.canonical_dev_identities(str(p.get("name") or "")):
                media_lookup[alias] = d_media

    md_list: list[dict[str, Any]] = []
    for kname in candidate_knames:
        ls_info = lsblk_md_by_kname.get(kname, {})
        ms_info = mdstat_map.get(kname, {})
        dev_name = str(ls_info.get("name") or ms_info.get("name") or f"/dev/{kname}")
        detail_info: dict[str, Any] = {}
        if shutil.which("mdadm") and (dev_name in {ls_info.get("name"), ms_info.get("name")}):
            res = nc.run_capture(["mdadm", "--detail", dev_name], timeout=15)
            if res.returncode == 0 and res.stdout.strip():
                detail_info = parse_mdadm_detail(res.stdout)

        # Merge members preserving detail > mdstat > lsblk parent list
        members_by_canon: dict[str, dict[str, Any]] = {}
        ordered_members: list[dict[str, Any]] = []

        def _merge_member(raw_m: Mapping[str, Any]) -> None:
            m_dev = str(raw_m.get("device") or "").strip()
            if not m_dev:
                return
            ids = nc.canonical_dev_identities(m_dev)
            existing = next((members_by_canon[a] for a in ids if a in members_by_canon), None)
            if existing is None:
                item = {
                    "device": m_dev,
                    "slot": raw_m.get("slot"),
                    "state": str(raw_m.get("state") or "active"),
                    "is_spare": bool(raw_m.get("is_spare")),
                    "is_faulty": bool(raw_m.get("is_faulty")),
                }
                for a in ids:
                    members_by_canon[a] = item
                ordered_members.append(item)
            else:
                if existing.get("slot") is None and raw_m.get("slot") is not None:
                    existing["slot"] = raw_m.get("slot")
                if raw_m.get("state") and existing.get("state") in {"", "active"}:
                    existing["state"] = str(raw_m["state"])
                existing["is_spare"] = existing["is_spare"] or bool(raw_m.get("is_spare"))
                existing["is_faulty"] = existing["is_faulty"] or bool(raw_m.get("is_faulty"))

        for m in detail_info.get("members") or []:
            _merge_member(m)
        for m in ms_info.get("members") or []:
            _merge_member(m)
        for pdev in ls_info.get("parents") or []:
            _merge_member({"device": pdev, "state": "active"})

        # Check PV membership on /dev/mdX and /dev/md/<name> aliases
        md_ids = nc.canonical_dev_identities(dev_name)
        arr_name = str(detail_info.get("array_name") or "").strip()
        short_alias = arr_name.split(":")[-1].strip() if ":" in arr_name else arr_name
        alias_paths: list[str] = []
        if short_alias and _MD_NAME_RE.match(short_alias) and short_alias != kname:
            alias_dev = f"/dev/md/{short_alias}"
            alias_paths.append(alias_dev)
            md_ids |= nc.canonical_dev_identities(alias_dev)

        matched_pv = next((pv_by_canon[a] for a in md_ids if a in pv_by_canon), None)
        is_pv = matched_pv is not None
        vg_name = str(matched_pv.get("vg_name") or "").strip() if matched_pv else ""

        md_mounts = list(ls_info.get("mounts") or [])
        sys_mounts = list(ls_info.get("system_mounts") or [])
        for pe in mounts:
            pm_dev = str(pe.get("device") or "")
            pm_mp = str(pe.get("mountpoint") or "")
            if pm_dev.startswith("/dev/") and pm_mp and (nc.canonical_dev_identities(pm_dev) & md_ids):
                if pm_mp not in md_mounts:
                    md_mounts.append(pm_mp)
                if _is_protected_mount(pm_mp) and pm_mp not in sys_mounts:
                    sys_mounts.append(pm_mp)

        raid_level = (
            str(detail_info.get("raid_level") or ms_info.get("raid_level") or ls_info.get("raid_level") or "")
            .strip()
            .lower()
        )
        size_bytes = int(detail_info.get("size_bytes") or ls_info.get("size_bytes") or ms_info.get("size_bytes") or 0)
        total_devs = detail_info.get("total_devices")
        if total_devs is None:
            total_devs = len(ordered_members)
        raid_devs = detail_info.get("raid_devices") or ms_info.get("raid_devices") or total_devs
        spare_devs = (
            detail_info.get("spare_devices")
            if detail_info.get("spare_devices") is not None
            else sum(1 for m in ordered_members if m.get("is_spare"))
        )
        failed_devs = (
            detail_info.get("failed_devices")
            if detail_info.get("failed_devices") is not None
            else sum(1 for m in ordered_members if m.get("is_faulty"))
        )
        active_devs = detail_info.get("active_devices")
        if active_devs is None:
            active_devs = ms_info.get("active_devices")
        if active_devs is None:
            active_devs = sum(1 for m in ordered_members if not m.get("is_spare") and not m.get("is_faulty"))

        member_medias = {
            media_lookup[a]
            for m in ordered_members
            for a in nc.canonical_dev_identities(m["device"])
            if a in media_lookup
        }
        if len(member_medias) == 1:
            md_media = next(iter(member_medias))
        elif len(member_medias) > 1:
            md_media = "mixed"
        else:
            md_media = "md"

        # Read sysfs mismatch_cnt and per-member error counts when available
        sys_md_dir = Path(f"/sys/block/{kname}/md")
        mismatch_cnt = _parse_int_safe(nc.read_text_safe(sys_md_dir / "mismatch_cnt").strip())
        for m in ordered_members:
            m_kname = Path(str(m.get("device") or "")).name
            m_err = _parse_int_safe(nc.read_text_safe(sys_md_dir / f"dev-{m_kname}" / "errors").strip())
            m["errors"] = m_err if m_err is not None else 0

        md_entry: dict[str, Any] = {
            "name": dev_name,
            "kname": kname,
            "array_name": short_alias or kname,
            "alias_paths": alias_paths,
            "raid_level": raid_level or "md",
            "state": str(detail_info.get("state") or ms_info.get("state") or "active"),
            "size_bytes": size_bytes,
            "chunk_kb": detail_info.get("chunk_kb") or ms_info.get("chunk_kb"),
            "metadata": str(detail_info.get("metadata") or ms_info.get("metadata") or ""),
            "uuid": str(detail_info.get("uuid") or ls_info.get("uuid") or ""),
            "media": md_media,
            "members": ordered_members,
            "raid_devices": raid_devs,
            "active_devices": active_devs,
            "total_devices": total_devs,
            "spare_devices": spare_devs,
            "failed_devices": failed_devs,
            "mismatch_cnt": mismatch_cnt,
            "sync_action": str(detail_info.get("sync_action") or ms_info.get("sync_action") or ""),
            "sync_percent": detail_info.get("sync_percent")
            if detail_info.get("sync_percent") is not None
            else ms_info.get("sync_percent"),
            "is_pv": is_pv,
            "vg_name": vg_name,
            "fstype": str(ls_info.get("fstype") or ""),
            "label": str(ls_info.get("label") or ""),
            "mounts": md_mounts,
            "system_mounts": sys_mounts,
            "holders": list(ls_info.get("holders") or []),
            "active_holders": list(ls_info.get("active_holders") or []),
            "stale_holders": list(ls_info.get("stale_holders") or []),
            "outer_mds": list(ls_info.get("outer_mds") or []),
            "parent_md_array": "",
            "is_nested_member": False,
            "nested_member_arrays": [],
            "has_nested_members": False,
            "protected": False,
            "in_use": False,
            "reasons": [],
            "can_delete": True,
            "can_use_as_raid_member": True,
            "can_pvcreate": True,
        }
        md_entry.update(classify_md_raid_health(md_entry))
        md_list.append(md_entry)

    # Resolve nested MD array topology across discovered arrays
    md_by_canon: dict[str, dict[str, Any]] = {}
    for md in md_list:
        for alias in nc.canonical_dev_identities(md["name"]):
            md_by_canon[alias] = md
        for ap in md.get("alias_paths") or []:
            for alias in nc.canonical_dev_identities(ap):
                md_by_canon[alias] = md

    for md in md_list:
        nested_kids: list[str] = []
        for mem in md["members"]:
            sub_md = next(
                (md_by_canon[a] for a in nc.canonical_dev_identities(mem["device"]) if a in md_by_canon),
                None,
            )
            if sub_md is not None and sub_md["name"] != md["name"]:
                if sub_md["name"] not in nested_kids:
                    nested_kids.append(sub_md["name"])
                if not sub_md["parent_md_array"]:
                    sub_md["parent_md_array"] = md["name"]
                    sub_md["is_nested_member"] = True
        md["nested_member_arrays"] = nested_kids
        md["has_nested_members"] = bool(nested_kids)
        if not md["media"] or md["media"] == "md":
            sub_medias = {
                md_by_canon[a]["media"]
                for m in md["members"]
                for a in nc.canonical_dev_identities(m["device"])
                if a in md_by_canon and md_by_canon[a].get("media") not in {"", "md"}
            }
            if len(sub_medias) == 1:
                md["media"] = next(iter(sub_medias))
            elif len(sub_medias) > 1:
                md["media"] = "mixed"

        for om in md.get("outer_mds") or []:
            om_md = next((md_by_canon[a] for a in nc.canonical_dev_identities(om) if a in md_by_canon), None)
            target_parent = om_md["name"] if om_md else om
            if not md["parent_md_array"]:
                md["parent_md_array"] = target_parent
                md["is_nested_member"] = True

    # Populate usage reasons, protection, and capabilities after resolving nesting
    for md in md_list:
        reasons: list[str] = []
        if md["system_mounts"]:
            reasons.append(f"OS/system mount ({', '.join(md['system_mounts'])})")
        other_mounts = [m for m in md["mounts"] if m not in md["system_mounts"]]
        if other_mounts:
            reasons.append(f"Mounted ({', '.join(other_mounts)})")
        if md["vg_name"]:
            reasons.append(f"In LVM VG ({md['vg_name']})")
        elif md["is_pv"]:
            reasons.append("Initialized as LVM PV")
        if md["is_nested_member"] and md["parent_md_array"]:
            reasons.append(f"Nested member of {md['parent_md_array']}")
        if str(md.get("fstype") or "").strip().lower() in {"zfs_member", "zfs"}:
            reasons.append("ZFS pool member filesystem")
        active_holders = list(md.get("active_holders") or [])
        non_md_holders = [
            h for h in active_holders
            if not md["vg_name"] and h not in (md.get("outer_mds") or [])
        ]
        if non_md_holders and not reasons:
            reasons.append(f"Has active holders ({', '.join(non_md_holders)})")

        md["protected"] = bool(md["system_mounts"])
        md["reasons"] = reasons
        # Stale, unmounted child partition nodes (e.g. leftover md0p1/md0p9)
        # are intentionally kept in `holders` for display, but only active
        # holders/mounts/PVs/nesting/ZFS membership make the array busy.
        md["in_use"] = (
            bool(reasons)
            or bool(md["is_pv"])
            or bool(md["is_nested_member"])
            or bool(active_holders)
            or bool(md.get("zfs_pool"))
        )
        md["can_delete"] = not md["protected"] and not md["is_nested_member"]
        md["can_use_as_raid_member"] = not md["protected"] and not md["in_use"]
        md["can_pvcreate"] = not md["protected"] and not md["in_use"] and not md["is_pv"]

    return md_list


def parse_proc_mounts(proc_mounts_path: Path = Path("/proc/mounts")) -> list[dict[str, str]]:
    try:
        txt = Path(proc_mounts_path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise StorageError(
            "MOUNT_TABLE_UNAVAILABLE",
            f"Unable to read mount table {proc_mounts_path}: {exc}",
            "Refusing destructive storage operations without mount visibility.",
        ) from exc
    entries: list[dict[str, str]] = []
    for line in txt.splitlines():
        parts = line.split()
        if len(parts) >= 4:
            entries.append(
                {
                    "device": parts[0].replace("\\040", " "),
                    "mountpoint": parts[1].replace("\\040", " "),
                    "fstype": parts[2],
                    "options": parts[3],
                }
            )
    return entries


def _resolve_containing_mount(
    target_path: Path,
    mounts: Sequence[Mapping[str, str]],
) -> Mapping[str, str] | None:
    try:
        resolved = target_path.resolve()
    except OSError:
        resolved = Path(os.path.normpath(str(target_path)))

    best: Mapping[str, str] | None = None
    best_len = -1
    target_str = str(resolved)
    for entry in mounts:
        mp = str(entry.get("mountpoint") or "")
        if not mp:
            continue
        if mp == "/" or target_str == mp or target_str.startswith(mp.rstrip("/") + "/"):
            if len(mp) > best_len:
                best = entry
                best_len = len(mp)
    return best


def _is_mountpoint_in_fstab(mount_path: Path, fstab_path: Path = Path("/etc/fstab")) -> bool:
    if not fstab_path.is_file():
        return False
    norm = os.path.normpath(str(mount_path))
    txt = nc.read_text_safe(fstab_path)
    for line in txt.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        cols = stripped.split()
        if len(cols) >= 2 and os.path.normpath(cols[1].replace("\\040", " ")) == norm:
            return True
    return False


def inspect_mount_path(
    raw_path: str,
    *,
    proc_mounts: Sequence[Mapping[str, str]] | None = None,
    fstab_path: Path = Path("/etc/fstab"),
) -> dict[str, Any]:
    cleaned = (raw_path or "").strip()
    if not cleaned:
        return {
            "path": "",
            "configured": False,
            "exists": False,
            "is_mountpoint": False,
            "containing_mountpoint": None,
            "device": None,
            "fstype": None,
            "total_bytes": None,
            "free_bytes": None,
            "in_fstab": False,
            "is_fast_case_sensitive": False,
        }

    p = Path(os.path.normpath(cleaned))
    mounts = list(proc_mounts) if proc_mounts is not None else parse_proc_mounts()
    exact = next((m for m in mounts if os.path.normpath(m["mountpoint"]) == str(p)), None)
    containing = exact or _resolve_containing_mount(p, mounts)

    probe_dir = p
    while not probe_dir.exists() and probe_dir != probe_dir.parent:
        probe_dir = probe_dir.parent

    total_b: int | None = None
    free_b: int | None = None
    try:
        st = os.statvfs(probe_dir)
        total_b = int(st.f_frsize * st.f_blocks)
        free_b = int(st.f_frsize * st.f_bavail)
    except OSError:
        pass

    fstype = str(containing["fstype"]) if containing else None
    fstype_lower = (fstype or "").lower()
    return {
        "path": str(p),
        "configured": True,
        "exists": p.exists(),
        "is_mountpoint": exact is not None,
        "containing_mountpoint": str(containing["mountpoint"]) if containing else None,
        "device": str(containing["device"]) if containing else None,
        "fstype": fstype,
        "total_bytes": total_b,
        "free_bytes": free_b,
        "in_fstab": _is_mountpoint_in_fstab(p, fstab_path=fstab_path),
        "is_fast_case_sensitive": fstype_lower in FAST_CASE_SENSITIVE_FS_TYPES,
        "is_windows_fs": fstype_lower in CASE_INSENSITIVE_OR_WINDOWS_FS_TYPES,
    }


def _find_vg_mounts(
    vg_name: str,
    lvs: Sequence[Mapping[str, Any]],
    pvs: Sequence[Mapping[str, Any]],
    disks: Sequence[Mapping[str, Any]],
    proc_mounts: Sequence[Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """Inspect active host mounts (both OS/system and non-system) across all LVs and PVs in `vg_name`."""
    mounts = list(proc_mounts) if proc_mounts is not None else parse_proc_mounts()
    vg_lvs = [lv for lv in lvs if lv.get("vg_name") == vg_name]
    vg_pvs = [pv for pv in pvs if pv.get("vg_name") == vg_name]

    system_mounts: list[str] = []
    non_system_mounts: list[tuple[str, str, str]] = []  # (dev, mountpoint, lv_dev_path)
    seen_sys: set[str] = set()
    seen_non_sys: set[tuple[str, str]] = set()

    def _add_sys(mp: str) -> None:
        if mp and mp not in seen_sys:
            seen_sys.add(mp)
            system_mounts.append(mp)

    def _add_non_sys(dev: str, mp: str, lv_dev_path: str) -> None:
        key = (dev, mp)
        if mp and key not in seen_non_sys:
            seen_non_sys.add(key)
            non_system_mounts.append((dev, mp, lv_dev_path))

    # Check protected PV disks/partitions (allow unused partitions on an OS disk)
    protected_identities: set[str] = set()
    for d in disks:
        if d.get("protected"):
            protected_identities |= nc.canonical_dev_identities(d["name"])
        for part in d.get("partitions") or []:
            if part.get("protected"):
                protected_identities |= nc.canonical_dev_identities(part["name"])
    for pv in vg_pvs:
        if nc.canonical_dev_identities(pv["pv_name"]) & protected_identities:
            _add_sys(f"OS/system disk ({pv['pv_name']})")

    # Check mounted children and /proc/mounts for each LV in the VG
    for lv in vg_lvs:
        lv_dev = str(lv.get("dev_path") or f"/dev/{vg_name}/{lv['lv_name']}")
        lv_ids = nc.clone_dev_identities(vg_name, lv["lv_name"])
        for m_dev, m_mp in nc.find_mounted_children(lv_dev):
            if _is_protected_mount(m_mp):
                _add_sys(m_mp)
            else:
                _add_non_sys(m_dev, m_mp, lv_dev)
        for entry in mounts:
            m_dev = str(entry.get("device") or "")
            m_mp = str(entry.get("mountpoint") or "")
            if not m_dev or not m_mp or not m_dev.startswith("/dev/"):
                continue
            if nc.canonical_dev_identities(m_dev) & lv_ids:
                if _is_protected_mount(m_mp):
                    _add_sys(m_mp)
                else:
                    _add_non_sys(m_dev, m_mp, lv_dev)

    return {
        "system_mounts": system_mounts,
        "non_system_mounts": non_system_mounts,
    }


_PSEUDO_FS_TYPES = frozenset(
    {
        "proc",
        "sysfs",
        "devtmpfs",
        "devpts",
        "tmpfs",
        "cgroup",
        "cgroup2",
        "pstore",
        "securityfs",
        "debugfs",
        "tracefs",
        "configfs",
        "fusectl",
        "hugetlbfs",
        "mqueue",
        "binfmt_misc",
        "autofs",
        "efivarfs",
        "bpf",
        "ramfs",
        "rpc_pipefs",
        "nsfs",
        "overlay",
        "squashfs",
    }
)


def collect_host_data_mounts(
    proc_mounts: Sequence[Mapping[str, str]],
    lvs: Sequence[Mapping[str, Any]],
    *,
    fstab_path: Path = Path("/etc/fstab"),
    mount_dir_cfg: str = "",
    staging_cfg: str = "",
) -> list[dict[str, Any]]:
    """Summarize mounted non-system host filesystems (media, torrents, Steam staging, master)."""
    lv_by_canon: dict[str, Mapping[str, Any]] = {}
    for lv in lvs:
        for alias in nc.clone_dev_identities(str(lv.get("vg_name") or ""), str(lv.get("lv_name") or "")):
            lv_by_canon[alias] = lv

    norm_master = os.path.normpath(mount_dir_cfg) if mount_dir_cfg else ""
    norm_staging = os.path.normpath(staging_cfg) if staging_cfg else ""

    out: list[dict[str, Any]] = []
    seen_mps: set[str] = set()
    for entry in proc_mounts:
        dev = str(entry.get("device") or "").strip()
        mp = str(entry.get("mountpoint") or "").strip()
        fs = str(entry.get("fstype") or "").strip()
        fs_lower = fs.lower()
        if not mp or not dev.startswith("/dev/") or fs_lower in _PSEUDO_FS_TYPES:
            continue
        if _is_protected_mount(mp) or any(
            mp.startswith(p) for p in ("/dev/", "/proc/", "/sys/", "/run/", "/tmp/", "/home/", "/root/", "/opt/")
        ):
            continue
        norm_mp = os.path.normpath(mp)
        if norm_mp in seen_mps:
            continue
        seen_mps.add(norm_mp)

        matched_lv: Mapping[str, Any] | None = None
        for alias in nc.canonical_dev_identities(dev):
            if alias in lv_by_canon:
                matched_lv = lv_by_canon[alias]
                break

        total_b: int | None = None
        free_b: int | None = None
        used_b: int | None = None
        try:
            st = os.statvfs(norm_mp)
            total_b = int(st.f_frsize * st.f_blocks)
            free_b = int(st.f_frsize * st.f_bavail)
            used_b = max(0, total_b - int(st.f_frsize * st.f_bfree))
        except OSError:
            pass

        out.append(
            {
                "mountpoint": norm_mp,
                "device": dev,
                "fstype": fs,
                "vg_name": str(matched_lv.get("vg_name") or "") if matched_lv else "",
                "lv_name": str(matched_lv.get("lv_name") or "") if matched_lv else "",
                "total_bytes": total_b,
                "free_bytes": free_b,
                "used_bytes": used_b,
                "in_fstab": _is_mountpoint_in_fstab(Path(norm_mp), fstab_path=fstab_path),
                "is_fast_case_sensitive": fs_lower in FAST_CASE_SENSITIVE_FS_TYPES,
                "is_windows_fs": fs_lower in CASE_INSENSITIVE_OR_WINDOWS_FS_TYPES,
                "is_staging": bool(norm_staging and norm_mp == norm_staging),
                "is_master_mount": bool(norm_master and norm_mp == norm_master),
                "is_incus_pool": _is_incus_pool_mount(norm_mp),
            }
        )
    return out


def collect_storage_inventory(
    *,
    env_file: Path | None = None,
    watcher_config: Path | None = None,
    fstab_path: Path = Path("/etc/fstab"),
    mdstat_path: Path = Path("/proc/mdstat"),
) -> dict[str, Any]:
    """Return full block-device, MD RAID, LVM, cache, RAID, and configured path inventory."""
    tools = detect_host_tools()
    pvs = query_pvs()
    vgs = query_vgs()
    lvs = query_lvs()
    raw_lsblk = _query_lsblk_raw()
    disks = query_block_devices(pvs=pvs, lsblk_nodes=raw_lsblk)
    proc_mounts = parse_proc_mounts()
    md_arrays = query_md_arrays(
        pvs=pvs,
        disks=disks,
        lsblk_nodes=raw_lsblk,
        proc_mounts=proc_mounts,
        mdstat_path=mdstat_path,
    )

    # Enrich LVs with active mountpoints & fstype from /proc/mounts
    for lv in lvs:
        lv_ids = nc.clone_dev_identities(lv["vg_name"], lv["lv_name"])
        lv_mps: list[str] = []
        lv_fs = str(lv.get("fstype") or "")
        for entry in proc_mounts:
            m_dev = str(entry.get("device") or "")
            m_mp = str(entry.get("mountpoint") or "")
            if not m_dev.startswith("/dev/") or not m_mp:
                continue
            if nc.canonical_dev_identities(m_dev) & lv_ids:
                if m_mp not in lv_mps:
                    lv_mps.append(m_mp)
                if not lv_fs and entry.get("fstype"):
                    lv_fs = str(entry["fstype"])
        lv["mountpoints"] = lv_mps
        lv["fstype"] = lv_fs

    # Enrich PVs with media type (nvme/ssd/hdd/md) and model from lsblk & md_arrays
    media_by_canon: dict[str, tuple[str, str, bool]] = {}
    for d in disks:
        d_media = str(d.get("media") or "hdd")
        d_model = str(d.get("model") or "")
        d_prot = bool(d.get("protected"))
        for alias in nc.canonical_dev_identities(d["name"]):
            media_by_canon[alias] = (d_media, d_model, d_prot)
        for part in d.get("partitions") or []:
            p_prot = bool(part.get("protected"))
            for alias in nc.canonical_dev_identities(part["name"]):
                media_by_canon[alias] = (d_media, d_model, p_prot)
    for md in md_arrays:
        md_media = str(md.get("media") or "md")
        md_label = f"MD {str(md.get('raid_level') or 'raid').upper()} ({len(md.get('members') or [])} dev)"
        md_prot = bool(md.get("protected"))
        for alias in nc.canonical_dev_identities(md["name"]):
            media_by_canon[alias] = (md_media, md_label, md_prot)
        for ap in md.get("alias_paths") or []:
            for alias in nc.canonical_dev_identities(ap):
                media_by_canon[alias] = (md_media, md_label, md_prot)

    # Summarize PV media breakdown & OS protection per VG
    pvs_by_vg: dict[str, list[dict[str, Any]]] = {}
    for pv in pvs:
        pv_media = "unknown"
        pv_model = ""
        pv_disk_prot = False
        for alias in nc.canonical_dev_identities(pv["pv_name"]):
            if alias in media_by_canon:
                pv_media, pv_model, pv_disk_prot = media_by_canon[alias]
                break
        pv["media"] = pv_media
        pv["is_fast"] = pv_media in {"nvme", "ssd"}
        pv["model"] = pv_model
        pv["_disk_protected"] = pv_disk_prot
        if pv.get("vg_name"):
            pvs_by_vg.setdefault(pv["vg_name"], []).append(pv)

    # Enrich cached LVs with HDD placement detection (data/metadata on rotational HDD or HDD MD array)
    for lv in lvs:
        if not lv.get("cached") or not isinstance(lv.get("cache"), dict):
            continue
        cinfo = lv["cache"]
        hdd_devs: list[str] = []
        data_on_hdd = False
        meta_on_hdd = False
        for dpath in cinfo.get("data_devices") or []:
            d_media = next(
                (media_by_canon[a][0] for a in nc.canonical_dev_identities(dpath) if a in media_by_canon),
                "",
            )
            if d_media in {"hdd", "mixed"}:
                data_on_hdd = True
                if dpath not in hdd_devs:
                    hdd_devs.append(dpath)
        for mpath in cinfo.get("meta_devices") or []:
            m_media = next(
                (media_by_canon[a][0] for a in nc.canonical_dev_identities(mpath) if a in media_by_canon),
                "",
            )
            if m_media in {"hdd", "mixed"}:
                meta_on_hdd = True
                if mpath not in hdd_devs:
                    hdd_devs.append(mpath)
        cinfo["data_on_hdd"] = data_on_hdd
        cinfo["metadata_on_hdd"] = meta_on_hdd
        cinfo["hdd_devices"] = hdd_devs

    pool_cache_enriched: dict[tuple[str, str], dict[str, Any]] = {
        (lv["vg_name"], lv["lv_name"]): dict(lv["cache"])
        for lv in lvs
        if lv.get("role") == "thin-pool" and lv.get("cached") and isinstance(lv.get("cache"), Mapping)
    }
    for lv in lvs:
        if lv.get("role") == "thin" and lv.get("pool_lv"):
            pcache = pool_cache_enriched.get((lv["vg_name"], lv["pool_lv"]))
            if pcache is not None:
                lv["pool_cache"] = dict(pcache)

    vg_raid_lvs_map: dict[str, list[str]] = {}
    vg_active_map: dict[str, bool] = {}
    for lv in lvs:
        vgn = str(lv.get("vg_name") or "")
        if not vgn:
            continue
        if lv.get("is_active"):
            vg_active_map[vgn] = True
        if lv.get("raid_type"):
            vg_raid_lvs_map.setdefault(vgn, []).append(f"{vgn}/{lv['lv_name']} ({lv['raid_type']})")

    vg_by_name: dict[str, dict[str, Any]] = {}
    for vg in vgs:
        vg_pvs = pvs_by_vg.get(vg["vg_name"], [])
        vg["fast_pv_count"] = sum(1 for item in vg_pvs if item.get("is_fast"))
        vg["hdd_pv_count"] = sum(1 for item in vg_pvs if item.get("media") == "hdd")
        vg["pv_names"] = [item["pv_name"] for item in vg_pvs]
        mount_info = _find_vg_mounts(
            vg["vg_name"], lvs, pvs, disks, proc_mounts=proc_mounts
        )
        vg["system_mounts"] = mount_info["system_mounts"]
        vg["has_system_mounts"] = bool(mount_info["system_mounts"])
        vg["protected"] = bool(mount_info["system_mounts"])
        vg["vg_active"] = bool(vg_active_map.get(vg["vg_name"], False))
        vg_by_name[vg["vg_name"]] = vg

    # Collect OpenZFS inventory (pools, ZVOLs, datasets, snapshots, ARC/L2ARC stats & tuning)
    zfs_inv: dict[str, Any] = {
        "tools": {
            "zpool": bool(tools.get("zpool")),
            "zfs": bool(tools.get("zfs")),
            "zfs_module_loaded": False,
            "zfs_available": bool(tools.get("zpool") and tools.get("zfs")),
        },
        "available": bool(tools.get("zpool") and tools.get("zfs")),
        "module_loaded": False,
        "active_backend": nc.resolve_default_storage_backend(env_file=env_file),
        "pools": [],
        "datasets": [],
        "zvols": [],
        "snapshots": [],
        "arc_stats": {},
        "tuning": {"module_loaded": False, "live": {}, "persisted": {}},
        "presets": [],
        "has_l2arc": False,
        "dynamic_arc": {
            "daytime_mb": nc.resolve_default_zfs_arc_daytime_mb(env_file=env_file),
            "vm_mb": nc.resolve_default_zfs_arc_vm_mb(env_file=env_file),
            "currently_shrunk": False,
            "state": None,
            "l2arc_header_warning": False,
        },
        "config": {
            "pool": nc.resolve_default_zfs_pool(env_file=env_file),
            "parent_dataset": nc.resolve_default_zfs_parent_dataset(env_file=env_file),
            "container": nc.resolve_zfs_dataset_prefix(env_file=env_file),
            "master_dataset": "",
            "max_pool_pct": nc.resolve_default_zfs_max_pool_pct(env_file=env_file),
            "snap_keep": nc.resolve_default_zfs_snap_keep(env_file=env_file),
        },
    }
    if tools.get("zpool") or tools.get("zfs"):
        try:
            import zfs_backend as zb

            zfs_inv = zb.collect_zfs_inventory(env_file=env_file)
        except Exception:
            pass

    zfs_member_lookup: dict[str, tuple[str, str]] = {}
    for zp in zfs_inv.get("pools") or []:
        zp_name = str(zp.get("name") or "")
        for vdev in zp.get("vdevs") or []:
            v_kind = str(vdev.get("kind") or "data")
            for mem in vdev.get("members") or []:
                for raw_d in (mem.get("canonical_device"), mem.get("device")):
                    if raw_d and str(raw_d).startswith("/dev/"):
                        for alias in nc.canonical_dev_identities(str(raw_d)):
                            zfs_member_lookup[alias] = (zp_name, v_kind)

    # Propagate VG OS-protection onto MD arrays backing a protected VG, and enrich disks with MD/LVM/ZFS membership
    md_member_lookup: dict[str, tuple[str, str]] = {}
    for md in md_arrays:
        vg_entry = vg_by_name.get(md["vg_name"]) if md.get("vg_name") else None
        if vg_entry and vg_entry.get("protected"):
            md["protected"] = True
            msg = f"VG {md['vg_name']!r} holds OS/system mounts"
            if msg not in md["reasons"]:
                md["reasons"].append(msg)
            md["can_delete"] = False
            md["can_use_as_raid_member"] = False
            md["can_pvcreate"] = False
        md_zfs_match = next(
            (zfs_member_lookup[a] for a in _md_identities(md) if a in zfs_member_lookup),
            ("", ""),
        )
        md["zfs_pool"] = md_zfs_match[0]
        md["zfs_vdev_role"] = md_zfs_match[1]
        if md["zfs_pool"]:
            md["in_use"] = True
            zmsg = f"In ZFS pool '{md['zfs_pool']}' ({md['zfs_vdev_role']})"
            if zmsg not in md["reasons"]:
                md["reasons"].append(zmsg)
            md["can_delete"] = False
            md["can_use_as_raid_member"] = False
            md["can_pvcreate"] = False
        for mem in md.get("members") or []:
            m_dev = str(mem.get("device") or "")
            m_state = str(mem.get("state") or "active")
            if m_dev:
                for alias in nc.canonical_dev_identities(m_dev):
                    md_member_lookup[alias] = (md["name"], m_state)

    # Enrich LVs with VG protection, open/mount busy state, and ZFS membership
    for lv in lvs:
        vg_name = str(lv.get("vg_name") or "")
        lv_name = str(lv.get("lv_name") or "")
        vg_entry = vg_by_name.get(vg_name) if vg_name else None
        lv_protected = bool(vg_entry and vg_entry.get("protected"))
        lv["protected"] = lv_protected
        lv_reasons: list[str] = []
        if lv_protected:
            lv_reasons.append(f"In protected VG '{vg_name}'")
        if lv.get("is_open"):
            lv_reasons.append("Logical volume is open")
        if lv.get("mountpoints"):
            lv_reasons.append(f"Mounted ({', '.join(str(m) for m in lv.get('mountpoints') or [])})")
        lv_ids = nc.clone_dev_identities(vg_name, lv_name)
        lv_zfs = next(
            (zfs_member_lookup[a] for a in lv_ids if a in zfs_member_lookup),
            ("", ""),
        )
        lv["zfs_pool"] = lv_zfs[0]
        lv["zfs_vdev_role"] = lv_zfs[1]
        if lv_zfs[0]:
            lv_reasons.append(f"In ZFS pool '{lv_zfs[0]}' ({lv_zfs[1]})")
        lv["reasons"] = lv_reasons
        lv["in_use"] = bool(lv_reasons)

    for d in disks:
        d_md_match = next(
            (md_member_lookup[a] for a in nc.canonical_dev_identities(d["name"]) if a in md_member_lookup),
            ("", ""),
        )
        d["md_array"] = d_md_match[0]
        d["md_member_state"] = d_md_match[1]
        d_zfs_match = next(
            (zfs_member_lookup[a] for a in nc.canonical_dev_identities(d["name"]) if a in zfs_member_lookup),
            ("", ""),
        )
        d["zfs_pool"] = d_zfs_match[0]
        d["zfs_vdev_role"] = d_zfs_match[1]
        d_raid_lvs: list[str] = []
        for vgn in d.get("vgs") or []:
            for rdesc in vg_raid_lvs_map.get(vgn, []):
                if rdesc not in d_raid_lvs:
                    d_raid_lvs.append(rdesc)
        d["lvm_raid_lvs"] = d_raid_lvs
        if d["zfs_pool"] or str(d.get("fstype") or "").lower() == "zfs_member":
            d["raid_member_kind"] = "zfs"
            if d["zfs_pool"]:
                d["in_use"] = True
                d["can_partition"] = False
                d["can_pvcreate"] = False
                d["can_pvcreate_with_wipe"] = False
                d["can_add_partition"] = False
                zmsg = f"ZFS pool '{d['zfs_pool']}' ({d['zfs_vdev_role']})"
                if zmsg not in d["reasons"]:
                    d["reasons"].append(zmsg)
        elif d["md_array"] or str(d.get("fstype") or "").lower() == "linux_raid_member":
            d["raid_member_kind"] = "mdraid"
        elif d_raid_lvs:
            d["raid_member_kind"] = "lvm_raid"
        elif d.get("is_pv") or d.get("vgs"):
            d["raid_member_kind"] = "lvm"
        else:
            d["raid_member_kind"] = ""
        d["is_raid_member"] = bool(d["raid_member_kind"])

        has_part_md = False
        has_part_zfs = False
        for part in d.get("partitions") or []:
            p_md_match = next(
                (md_member_lookup[a] for a in nc.canonical_dev_identities(part["name"]) if a in md_member_lookup),
                ("", ""),
            )
            part["md_array"] = p_md_match[0]
            part["md_member_state"] = p_md_match[1]
            p_zfs_match = next(
                (zfs_member_lookup[a] for a in nc.canonical_dev_identities(part["name"]) if a in zfs_member_lookup),
                ("", ""),
            )
            part["zfs_pool"] = p_zfs_match[0]
            part["zfs_vdev_role"] = p_zfs_match[1]
            p_vgn = str(part.get("vg_name") or "")
            part["lvm_raid_lvs"] = list(vg_raid_lvs_map.get(p_vgn, [])) if p_vgn else []
            if part["zfs_pool"] or str(part.get("fstype") or "").lower() == "zfs_member":
                part["raid_member_kind"] = "zfs"
                if part["zfs_pool"]:
                    has_part_zfs = True
                    part["in_use"] = True
                    part["can_format"] = False
                    part["can_pvcreate"] = False
                    part["can_delete"] = False
                    zmsg = f"ZFS pool '{part['zfs_pool']}' ({part['zfs_vdev_role']})"
                    if zmsg not in part["reasons"]:
                        part["reasons"].append(zmsg)
            elif part["md_array"] or str(part.get("fstype") or "").lower() == "linux_raid_member":
                part["raid_member_kind"] = "mdraid"
                has_part_md = True
            elif part["lvm_raid_lvs"]:
                part["raid_member_kind"] = "lvm_raid"
            elif part.get("is_pv"):
                part["raid_member_kind"] = "lvm"
            else:
                part["raid_member_kind"] = ""
            part["is_raid_member"] = bool(part["raid_member_kind"])

        if (d["md_array"] or d["zfs_pool"]) and not d.get("partitions") and not d.get("pttype"):
            d["can_add_partition"] = False
            d["unallocated_bytes"] = 0
            d["largest_free_bytes"] = 0
        if has_part_zfs and not d["zfs_pool"]:
            d["in_use"] = True
            d["can_partition"] = False
        d["can_delete_ptable"] = (
            not bool(d.get("protected"))
            and not bool(d.get("readonly"))
            and not bool(d.get("zfs_pool"))
            and not has_part_zfs
            and bool(
                d.get("pttype")
                or d.get("partitions")
                or d.get("fstype")
                or d.get("is_pv")
                or d.get("vgs")
                or d.get("md_array")
                or has_part_md
                or d.get("holders")
            )
        )

    for pv in pvs:
        pv_vg = str(pv.get("vg_name") or "").strip()
        vg_entry = vg_by_name.get(pv_vg) if pv_vg else None
        pv_prot = bool(pv.pop("_disk_protected", False)) or bool(vg_entry and vg_entry.get("protected"))
        pv["protected"] = pv_prot
        pv_used = int(pv.get("pv_used_bytes") or 0)
        vg_pv_count = int(vg_entry.get("pv_count") or 0) if vg_entry else 0
        if pv_prot:
            pv["can_remove"] = False
            pv["remove_reason"] = "Contains OS/system mounts"
        elif not pv_vg:
            pv["can_remove"] = True
            pv["remove_reason"] = ""
        elif pv_used > 0:
            pv["can_remove"] = False
            pv["remove_reason"] = "PV has allocated extents (delete LVs or Delete VG instead)"
        elif vg_pv_count <= 1:
            pv["can_remove"] = False
            pv["remove_reason"] = "Only PV in VG (use Delete VG instead)"
        else:
            pv["can_remove"] = True
            pv["remove_reason"] = ""

    target_env = nc.get_dotenv_path(env_file)
    dotenv_vals = nc.parse_env_file(target_env) if target_env else {}
    watcher_vals = nc.parse_env_file(watcher_config) if watcher_config and watcher_config.is_file() else {}

    storage_backend_cfg = nc.resolve_default_storage_backend(env_file=env_file)
    zfs_pool_cfg = nc.resolve_default_zfs_pool(env_file=env_file)
    zfs_parent_cfg = nc.resolve_default_zfs_parent_dataset(env_file=env_file)
    zfs_max_pool_pct_cfg = nc.resolve_default_zfs_max_pool_pct(env_file=env_file)
    zfs_snap_keep_cfg = nc.resolve_default_zfs_snap_keep(env_file=env_file)
    zfs_arc_daytime_cfg = nc.resolve_default_zfs_arc_daytime_mb(env_file=env_file)
    zfs_arc_vm_cfg = nc.resolve_default_zfs_arc_vm_mb(env_file=env_file)

    vg_cfg = nc.resolve_env_value("NAS_VG", nc.DEFAULT_VG, env_file=env_file)
    master_lv_cfg = nc.resolve_default_master_lv(env_file=env_file)
    thinpool_lv_cfg = nc.resolve_default_thinpool_lv(env_file=env_file)
    mount_dir_cfg = nc.resolve_default_mount_dir(env_file=env_file)
    vm_name_cfg = nc.resolve_default_vm_name(env_file=env_file)
    hoyo_subdir_cfg = nc.resolve_default_hoyo_subdir(env_file=env_file)
    steam_subdir_cfg = nc.resolve_default_steam_subdir(env_file=env_file)
    staging_cfg = nc.resolve_env_value("STEAM_DOWNLOAD_STAGING", "", env_file=env_file)
    maint_root_cfg = nc.resolve_env_value("NAS_MAINTENANCE_MOUNT_ROOT", "/mnt", env_file=env_file)

    raw_clones = (
        watcher_vals.get("WATCH_CLONES")
        or watcher_vals.get("CLONES")
        or dotenv_vals.get("NAS_CLONES")
        or ""
    ).strip()
    if raw_clones:
        clones_cfg = [c.strip() for c in raw_clones.split(",") if c.strip()]
    else:
        clones_cfg = list(nc.resolve_default_clones(env_file=env_file))

    master_mount_info = inspect_mount_path(
        mount_dir_cfg, proc_mounts=proc_mounts, fstab_path=fstab_path
    )
    staging_mount_info = inspect_mount_path(
        staging_cfg, proc_mounts=proc_mounts, fstab_path=fstab_path
    )
    maint_root_info = inspect_mount_path(
        maint_root_cfg, proc_mounts=proc_mounts, fstab_path=fstab_path
    )

    path_warnings: list[str] = []
    if staging_cfg:
        if staging_mount_info.get("is_windows_fs"):
            path_warnings.append(
                f"STEAM_DOWNLOAD_STAGING ({staging_cfg}) is on a Windows/case-insensitive "
                f"filesystem ({staging_mount_info.get('fstype')}); use ext4/xfs/zfs to avoid SteamCMD NTFS scan stalls."
            )
        free_b = staging_mount_info.get("free_bytes")
        if isinstance(free_b, int) and free_b < 20 * 1024**3:
            path_warnings.append(
                f"STEAM_DOWNLOAD_STAGING ({staging_cfg}) has less than 20 GiB free "
                f"({free_b / (1024**3):.1f} GiB available)."
            )
    if storage_backend_cfg == "zfs":
        if not zfs_pool_cfg:
            path_warnings.append("NAS_STORAGE_BACKEND=zfs is active, but NAS_ZFS_POOL is not configured.")
        elif zfs_inv.get("available"):
            pool_names = {str(p.get("name") or "") for p in (zfs_inv.get("pools") or [])}
            if zfs_pool_cfg not in pool_names:
                path_warnings.append(f"Configured ZFS pool '{zfs_pool_cfg}' was not found among imported pools.")
        if (zfs_inv.get("dynamic_arc") or {}).get("l2arc_header_warning"):
            path_warnings.append(
                f"NAS_ZFS_ARC_VM_MB={zfs_arc_vm_cfg} MiB is below 1024 MiB while L2ARC is attached; "
                "keep VM ARC target >= 1024 MiB so L2ARC index headers stay in RAM."
            )

    host_mounts = collect_host_data_mounts(
        proc_mounts,
        lvs,
        fstab_path=fstab_path,
        mount_dir_cfg=mount_dir_cfg,
        staging_cfg=staging_cfg,
    )

    for lv in lvs:
        if lv.get("raid_type"):
            lh = classify_lvm_raid_health(lv, pvs=pvs)
            lv["raid_status"] = lh["health_status"]
            lv["raid_status_label"] = lh["health_label"]
            lv["raid_reasons"] = lh["health_reasons"]
            lv["raid_faulty_members"] = lh["faulty_members"]

    vg_backing_disks = resolve_vg_backing_disks(
        vgs, pvs, md_arrays, disks, zfs_pools=zfs_inv.get("pools") or ()
    )

    return {
        "tools": tools,
        "supported_raid_types": [
            {"type": k, **v} for k, v in SUPPORTED_RAID_TYPES.items()
        ],
        "supported_md_raid_levels": [
            {"type": k, **v} for k, v in SUPPORTED_MD_RAID_LEVELS.items()
        ],
        "disks": disks,
        "md_arrays": md_arrays,
        "pvs": pvs,
        "vgs": vgs,
        "lvs": lvs,
        "zfs": zfs_inv,
        "vg_backing_disks": vg_backing_disks,
        "host_mounts": host_mounts,
        "paths": {
            "env_file": str(target_env) if target_env else "",
            "env_file_exists": bool(target_env and target_env.is_file()),
            "storage_backend": storage_backend_cfg,
            "zfs_pool": zfs_pool_cfg,
            "zfs_parent_dataset": zfs_parent_cfg,
            "zfs_max_pool_pct": zfs_max_pool_pct_cfg,
            "zfs_snap_keep": zfs_snap_keep_cfg,
            "zfs_arc_daytime_mb": zfs_arc_daytime_cfg,
            "zfs_arc_vm_mb": zfs_arc_vm_cfg,
            "vg": vg_cfg,
            "master_lv": master_lv_cfg,
            "thinpool_lv": thinpool_lv_cfg,
            "clones": clones_cfg,
            "vm_name": vm_name_cfg,
            "mount_dir": mount_dir_cfg,
            "steam_download_staging": staging_cfg,
            "maintenance_mount_root": maint_root_cfg,
            "hoyo_subdir": hoyo_subdir_cfg,
            "steam_subdir": steam_subdir_cfg,
            "mounts": {
                "master": master_mount_info,
                "staging": staging_mount_info,
                "maintenance_root": maint_root_info,
            },
            "warnings": path_warnings,
        },
    }


# ---------------------------------------------------------------------------
# Device Safety Verification
# ---------------------------------------------------------------------------


def _md_identities(md_entry: Mapping[str, Any]) -> set[str]:
    ids = nc.canonical_dev_identities(str(md_entry.get("name") or ""))
    for ap in md_entry.get("alias_paths") or []:
        ids |= nc.canonical_dev_identities(str(ap))
    arr_name = str(md_entry.get("array_name") or "").strip()
    if arr_name and _MD_NAME_RE.match(arr_name):
        ids |= nc.canonical_dev_identities(f"/dev/md/{arr_name}")
    return ids


def verify_device_safe_for_destructive_op(
    dev_path: str,
    *,
    allow_lvm_lv: bool = False,
    allow_md_array: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
    lvs: Sequence[Mapping[str, Any]] | None = None,
    vgs: Sequence[Mapping[str, Any]] | None = None,
    md_arrays: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Confirm `dev_path` is NOT an OS/protected disk/partition/MD-array, has NO active mounts,
    and is not open/held by active consumers before partitioning, wiping, or formatting.

    `vgs` is optional for backwards compatibility; when provided, LVs in a protected VG
    (a VG that backs OS/system mounts) are rejected as well.
    """
    cleaned = validate_dev_path(dev_path)
    target_ids = nc.canonical_dev_identities(cleaned)

    def _try_match_zvol() -> dict[str, Any] | None:
        try:
            import zfs_backend as zb

            zvols = zb.query_zfs_datasets().get("zvols") or []
            for zv in zvols:
                zv_dev = str(zv.get("dev_path") or "")
                if zv_dev and (target_ids & nc.canonical_dev_identities(zv_dev)):
                    ds_name = str(zv.get("name") or "")
                    container = ds_name.rsplit("/", 1)[0] if "/" in ds_name else ""
                    leaf = ds_name.rsplit("/", 1)[-1]
                    mounted_kids = nc.find_mounted_children(zv_dev)
                    if mounted_kids:
                        desc = ", ".join(f"{dev}->{mp}" for dev, mp in mounted_kids)
                        raise StorageError(
                            "DEVICE_BUSY",
                            f"ZFS ZVOL {ds_name} is currently mounted ({desc}).",
                        )
                    if zb.is_zvol_open(container, leaf):
                        raise StorageError(
                            "DEVICE_BUSY",
                            f"ZFS ZVOL {ds_name} is currently open.",
                            "Stop any VM, iSCSI export, or maintenance mount using this ZVOL first.",
                        )
                    return {"kind": "zvol", "device": zv_dev, "info": dict(zv)}
        except StorageError:
            raise
        except Exception:
            pass
        return None

    # Resolve ZFS ZVOLs before physical disks so `/dev/zvol/...` (symlink to `/dev/zdN`)
    # is always handled as `kind="zvol"` with ZVOL open-checks and `-part1`/kpartx support.
    if allow_lvm_lv and (
        cleaned.startswith("/dev/zvol/")
        or bool(_ZVOL_KNAME_RE.match(Path(cleaned).name.lower()))
    ):
        matched_zvol = _try_match_zvol()
        if matched_zvol is not None:
            return matched_zvol

    disk_list = list(disks) if disks is not None else query_block_devices()
    for d in disk_list:
        if target_ids & nc.canonical_dev_identities(d["name"]):
            if d.get("protected"):
                raise StorageError(
                    "PROTECTED_DEVICE",
                    f"Refusing destructive operation on protected OS/system disk {d['name']}.",
                    "; ".join(d.get("reasons") or []),
                )
            if d.get("in_use"):
                raise StorageError(
                    "DEVICE_BUSY",
                    f"Disk {d['name']} is currently in use.",
                    "; ".join(d.get("reasons") or []),
                )
            return {"kind": "disk", "device": d["name"], "info": dict(d)}

        for part in d.get("partitions") or []:
            if target_ids & nc.canonical_dev_identities(part["name"]):
                if part.get("protected"):
                    raise StorageError(
                        "PROTECTED_DEVICE",
                        f"Refusing destructive operation on protected partition {part['name']}.",
                        "; ".join(part.get("reasons") or []),
                    )
                if part.get("in_use"):
                    raise StorageError(
                        "DEVICE_BUSY",
                        f"Partition {part['name']} is currently in use.",
                        "; ".join(part.get("reasons") or []),
                    )
                return {"kind": "part", "device": part["name"], "info": dict(part)}

    if allow_lvm_lv:
        lv_list = list(lvs) if lvs is not None else query_lvs()
        vg_by_name: dict[str, Mapping[str, Any]] = {}
        for vg in vgs or ():
            vg_name = str(vg.get("vg_name") or "").strip()
            if vg_name:
                vg_by_name[vg_name] = vg
        for lv in lv_list:
            vg_name = str(lv.get("vg_name") or "")
            lv_name = str(lv.get("lv_name") or "")
            lv_ids = nc.clone_dev_identities(vg_name, lv_name)
            if target_ids & lv_ids:
                if lv.get("role") == "thin-pool":
                    raise StorageError(
                        "VALIDATION_ERROR",
                        f"Cannot format thin-pool metadata container {vg_name}/{lv_name} directly.",
                        "Create or select a thin LV inside the pool instead.",
                    )
                vg_entry = vg_by_name.get(vg_name)
                vg_protected = bool(lv.get("protected")) or bool(
                    vg_entry and vg_entry.get("protected")
                )
                if vg_protected:
                    vg_reasons = list(vg_entry.get("system_mounts") or []) if vg_entry else []
                    detail = (
                        f"VG {vg_name!r} contains protected OS/system mount(s): {', '.join(vg_reasons)}."
                        if vg_reasons
                        else f"VG {vg_name!r} is marked protected."
                    )
                    raise StorageError(
                        "PROTECTED_DEVICE",
                        f"Refusing destructive operation on logical volume {vg_name}/{lv_name} in protected VG {vg_name!r}.",
                        detail,
                    )
                if lv.get("is_active") is False:
                    raise StorageError(
                        "DEVICE_BUSY",
                        f"Logical volume {vg_name}/{lv_name} is not active (attr={lv.get('lv_attr')}).",
                        f"Activate it first (lvchange -ay {vg_name}/{lv_name}) and make sure it is not open or mounted.",
                    )
                lv_dev_path = str(lv.get("dev_path") or f"/dev/{vg_name}/{lv_name}")
                mountpoints = [
                    str(mp) for mp in (lv.get("mountpoints") or []) if str(mp).strip()
                ]
                if mountpoints:
                    raise StorageError(
                        "DEVICE_BUSY",
                        f"Logical volume {vg_name}/{lv_name} is currently mounted ({', '.join(mountpoints)}).",
                    )
                mounted_kids = nc.find_mounted_children(lv_dev_path)
                if mounted_kids:
                    desc = ", ".join(f"{dev}->{mp}" for dev, mp in mounted_kids)
                    raise StorageError(
                        "DEVICE_BUSY",
                        f"Logical volume {vg_name}/{lv_name} is currently mounted ({desc}).",
                    )
                if lv.get("is_open"):
                    raise StorageError(
                        "DEVICE_BUSY",
                        f"Logical volume {vg_name}/{lv_name} is currently open (attr={lv.get('lv_attr')}).",
                        "Stop any VM, iSCSI export, or maintenance mount using this volume first.",
                    )
                return {"kind": "lv", "device": lv_dev_path, "info": dict(lv)}

        # Also support OpenZFS ZVOLs (/dev/zvol/<pool>/<vol>) via alias/symlink lookup
        if cleaned.startswith("/dev/zvol/") or shutil.which("zfs"):
            matched_zvol = _try_match_zvol()
            if matched_zvol is not None:
                return matched_zvol

    if allow_md_array:
        md_list = (
            list(md_arrays)
            if md_arrays is not None
            else query_md_arrays(disks=disk_list)
        )
        for md in md_list:
            if target_ids & _md_identities(md):
                if md.get("protected"):
                    raise StorageError(
                        "PROTECTED_DEVICE",
                        f"Refusing destructive operation on protected MD RAID array {md['name']}.",
                        "; ".join(md.get("reasons") or []),
                    )
                if md.get("in_use"):
                    raise StorageError(
                        "DEVICE_BUSY",
                        f"MD RAID array {md['name']} is currently in use.",
                        "; ".join(md.get("reasons") or []),
                    )
                return {"kind": "md", "device": md["name"], "info": dict(md)}

    raise StorageError(
        "DEVICE_NOT_FOUND",
        f"Block device {cleaned} was not found among eligible physical disks/partitions"
        + (", MD arrays" if allow_md_array else "")
        + (" or LVM logical volumes." if allow_lvm_lv else "."),
    )


def _validate_no_overlapping_devices(
    devices: Sequence[str],
    disks: Sequence[Mapping[str, Any]],
    md_arrays: Sequence[Mapping[str, Any]],
) -> None:
    """Reject duplicate, parent/child (disk + partition), or nested MD ancestor/descendant selections."""
    disk_by_canon: dict[str, Mapping[str, Any]] = {}
    for d in disks:
        for alias in nc.canonical_dev_identities(str(d.get("name") or "")):
            disk_by_canon[alias] = d

    md_by_canon: dict[str, Mapping[str, Any]] = {}
    for md in md_arrays:
        for alias in _md_identities(md):
            md_by_canon[alias] = md

    def _footprint(dev: str, seen_mds: set[str] | None = None) -> set[str]:
        ids = set(nc.canonical_dev_identities(dev))
        d_entry = next((disk_by_canon[a] for a in ids if a in disk_by_canon), None)
        if d_entry is not None:
            out = set(ids)
            for p in d_entry.get("partitions") or []:
                out |= nc.canonical_dev_identities(str(p.get("name") or ""))
            return out
        md_entry = next((md_by_canon[a] for a in ids if a in md_by_canon), None)
        if md_entry is not None:
            visited = set(seen_mds or set())
            md_name = str(md_entry.get("name") or dev)
            if md_name in visited:
                return set(ids) | _md_identities(md_entry)
            visited.add(md_name)
            out = set(ids) | _md_identities(md_entry)
            for mem in md_entry.get("members") or []:
                m_dev = str(mem.get("device") or "")
                if m_dev:
                    out |= _footprint(m_dev, visited)
            return out
        return ids

    prior: list[tuple[str, set[str]]] = []
    for raw in devices:
        fp = _footprint(raw)
        for prev_dev, prev_fp in prior:
            if fp & prev_fp:
                raise StorageError(
                    "VALIDATION_ERROR",
                    f"Conflicting or overlapping devices selected: {prev_dev} and {raw}.",
                    "Do not combine a whole disk with its partitions, duplicate devices, or an MD array with its own members.",
                )
        prior.append((raw, fp))


# ---------------------------------------------------------------------------
# Partitioning & Formatting (GPT / MBR + NTFS / ext4 / LVM)
# ---------------------------------------------------------------------------


def _partition_node_for_number(disk_dev: str, partn: int) -> str:
    """Predict `/dev/sdX<N>` vs `/dev/nvme0n1p<N>` / `/dev/mmcblk0p<N>` partition node."""
    base = Path(disk_dev).name
    sep = "p" if base and base[-1].isdigit() else ""
    return f"{disk_dev}{sep}{partn}"


def _first_partition_for_disk(disk_dev: str) -> str:
    """Predict `/dev/sdX1` vs `/dev/nvme0n1p1` / `/dev/mmcblk0p1` partition node."""
    return _partition_node_for_number(disk_dev, 1)


def _notify_kernel_partition_table(disk_dev: str) -> None:
    """Ask kernel to re-read partition table, tolerating EBUSY when sibling partitions are mounted."""
    if shutil.which("partx"):
        res = nc.run_capture(["partx", "-u", disk_dev], timeout=30)
        if res.returncode == 0:
            nc.udev_settle()
            return
    if shutil.which("partprobe"):
        nc.run_capture(["partprobe", disk_dev], timeout=30)
    nc.udev_settle()


def _parse_size_to_bytes(raw: str) -> int | None:
    """Parse human storage size (`500G`, `1.5TiB`, `512M`) using binary 1024 units."""
    m = _SIZE_BYTES_RE.match((raw or "").strip())
    if not m:
        return None
    val = float(m.group(1))
    unit = (m.group(2) or "B").upper()
    mult_map = {
        "B": 1,
        "K": 1024,
        "M": 1024**2,
        "G": 1024**3,
        "T": 1024**4,
        "P": 1024**5,
        "E": 1024**6,
    }
    return int(val * mult_map[unit])


def _discover_first_partition_node(disk_dev: str) -> str:
    res = nc.run_capture(["lsblk", "-nrpo", "NAME,TYPE", disk_dev], timeout=15)
    if res.returncode == 0:
        disk_ids = nc.canonical_dev_identities(disk_dev)
        for line in res.stdout.splitlines():
            cols = line.split()
            if len(cols) >= 2 and cols[1] == "part":
                if not (disk_ids & nc.canonical_dev_identities(cols[0])):
                    return cols[0]
    return _first_partition_for_disk(disk_dev)


def _normalize_ntfs_cluster_size(raw: int | str | None) -> int | None:
    if raw is None or str(raw).strip() == "" or str(raw).strip().lower() == "auto":
        return None
    if isinstance(raw, int):
        val = raw
    else:
        parsed = _parse_size_to_bytes(str(raw))
        val = parsed if parsed is not None else -1
    allowed = (4096, 8192, 16384, 32768, 65536)
    if val not in allowed:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Unsupported NTFS cluster size {raw!r}.",
            "Choose Auto or one of: 4K (4096), 8K, 16K, 32K, 64K (65536 — recommended for ZFS volblocksize=64k).",
        )
    return val


def partition_and_format_device(
    device: str,
    *,
    scheme: str = "gpt-ntfs",
    label: str = "",
    ntfs_cluster_size: int | str | None = None,
    init_game_dirs: bool = False,
    run_as_user: str = "",
    dry_run: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
    lvs: Sequence[Mapping[str, Any]] | None = None,
    md_arrays: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Create a partition scheme and/or format `device` safely.

    Works on physical disks, partitions, MD arrays, LVM LVs, and OpenZFS ZVOLs
    (`/dev/zvol/<pool>/<vol>`). Optional `ntfs_cluster_size` (e.g. `65536` / `64K`)
    aligns NTFS clusters with ZFS `volblocksize=64k`.
    """
    valid_schemes = (
        "gpt-ntfs",
        "gpt-ext4",
        "gpt-lvm",
        "gpt-empty",
        "mbr-ntfs",
        "mbr-ext4",
        "raw-ntfs",
        "raw-ext4",
    )
    norm_scheme = (scheme or "").strip().lower()
    if norm_scheme not in valid_schemes:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Unsupported partition/format scheme {scheme!r}. Valid: {', '.join(valid_schemes)}.",
        )
    cluster_bytes = _normalize_ntfs_cluster_size(ntfs_cluster_size)

    target = verify_device_safe_for_destructive_op(
        device,
        allow_lvm_lv=True,
        allow_md_array=True,
        disks=disks,
        lvs=lvs,
        md_arrays=md_arrays,
    )
    kind = target["kind"]  # "disk" | "part" | "lv" | "md" | "zvol"
    dev_path = target["device"]
    fs_label = validate_fs_label(label)

    is_table_scheme = norm_scheme.startswith(("gpt-", "mbr-"))
    has_partition = norm_scheme in {"gpt-ntfs", "gpt-ext4", "gpt-lvm", "mbr-ntfs", "mbr-ext4"}

    if is_table_scheme and kind == "part":
        raise StorageError(
            "VALIDATION_ERROR",
            f"Cannot write a nested partition table onto partition {dev_path}; use 'raw-ntfs' or 'raw-ext4', or select the whole disk.",
        )

    needs_ntfs = norm_scheme in {"gpt-ntfs", "mbr-ntfs", "raw-ntfs"}
    needs_ext4 = norm_scheme in {"gpt-ext4", "mbr-ext4", "raw-ext4"}
    needs_lvm = norm_scheme == "gpt-lvm"

    if not dry_run:
        if is_table_scheme:
            _require_tool("sfdisk", "fdisk")
            if has_partition and kind == "lv":
                _require_tool("kpartx", "kpartx")
        if needs_ntfs:
            _require_tool("mkfs.ntfs", "ntfs-3g")
        if needs_ext4:
            _require_tool("mkfs.ext4", "e2fsprogs")
        if needs_lvm:
            _require_tool("pvcreate", "lvm2")

    commands: list[str] = []
    child_parts = [
        str(p.get("name") or "")
        for p in (target["info"].get("partitions") or [])
        if kind == "disk" and p.get("name")
    ]
    # Let sfdisk pick the aligned first usable LBA automatically (2048 on standard
    # 512B/4Kn disks, or optimal_io_size-aligned e.g. 65536 on 64K ZFS ZVOLs).
    sfdisk_script = ""
    if norm_scheme == "gpt-ntfs":
        sfdisk_script = f"label: gpt\ntype={GPT_GUID_MS_BASIC_DATA}\n"
    elif norm_scheme == "gpt-ext4":
        sfdisk_script = f"label: gpt\ntype={GPT_GUID_LINUX_FS}\n"
    elif norm_scheme == "gpt-lvm":
        sfdisk_script = f"label: gpt\ntype={GPT_GUID_LINUX_LVM}\n"
    elif norm_scheme == "gpt-empty":
        sfdisk_script = "label: gpt\n"
    elif norm_scheme == "mbr-ntfs":
        sfdisk_script = "label: dos\ntype=7\n"
    elif norm_scheme == "mbr-ext4":
        sfdisk_script = "label: dos\ntype=83\n"

    if shutil.which("wipefs") or dry_run:
        if is_table_scheme and child_parts:
            for cp in child_parts:
                commands.append(format_cmd(["wipefs", "-a", cp]))
        commands.append(format_cmd(["wipefs", "-a", dev_path]))

    if is_table_scheme:
        escaped_script = sfdisk_script.replace("\n", "\\n")
        commands.append(
            f"printf '{escaped_script}' | {format_cmd(['sfdisk', '--wipe', 'always', dev_path])}"
        )
        if has_partition:
            if kind == "lv":
                vg_name = target["info"]["vg_name"]
                lv_name = target["info"]["lv_name"]
                part_dev_preview = f"{nc.lv_mapper_path(vg_name, lv_name)}p1"
                commands.append(format_cmd(["kpartx", "-avs", dev_path]))
            elif kind == "zvol":
                zvol_volmode = str(target["info"].get("volmode") or "").lower()
                if zvol_volmode == "dev":
                    part_dev_preview = f"{dev_path}-part1 (via kpartx)"
                    commands.append(format_cmd(["kpartx", "-avs", dev_path]))
                else:
                    part_dev_preview = f"{dev_path}-part1"
                    if shutil.which("partprobe") or dry_run:
                        commands.append(format_cmd(["partprobe", dev_path]))
            else:
                part_dev_preview = _first_partition_for_disk(dev_path)
                if shutil.which("partprobe") or dry_run:
                    commands.append(format_cmd(["partprobe", dev_path]))
        else:
            part_dev_preview = dev_path
            if kind in {"disk", "zvol"} and (shutil.which("partprobe") or dry_run):
                commands.append(format_cmd(["partprobe", dev_path]))
    else:
        part_dev_preview = dev_path

    if needs_ntfs:
        mkfs_cmd = ["mkfs.ntfs", "-Q", "-F"]
        if cluster_bytes:
            mkfs_cmd.extend(["-c", str(cluster_bytes)])
        if fs_label:
            mkfs_cmd.extend(["-L", fs_label])
        mkfs_cmd.append(part_dev_preview)
        commands.append(format_cmd(mkfs_cmd))
        if init_game_dirs:
            commands.append(
                f"# Mount {part_dev_preview} temporarily and create SteamLibrary/ and hoyo/"
            )
    elif needs_ext4:
        mkfs_cmd = ["mkfs.ext4", "-F"]
        if fs_label:
            mkfs_cmd.extend(["-L", fs_label])
        mkfs_cmd.append(part_dev_preview)
        commands.append(format_cmd(mkfs_cmd))
    elif needs_lvm:
        commands.append(format_cmd(["pvcreate", "-y", part_dev_preview]))

    if has_partition and kind == "lv":
        commands.append(format_cmd(["kpartx", "-dvs", dev_path]))
    elif has_partition and kind == "zvol" and str(target["info"].get("volmode") or "").lower() == "dev":
        commands.append(format_cmd(["kpartx", "-dvs", dev_path]))

    if dry_run:
        return {
            "dry_run": True,
            "device": dev_path,
            "kind": kind,
            "scheme": norm_scheme,
            "formatted_device": part_dev_preview,
            "ntfs_cluster_size": cluster_bytes,
            "commands": commands,
            "detail": f"Dry-run preview for {norm_scheme} on {dev_path}.",
        }

    # Execute destructive sequence safely
    if shutil.which("wipefs"):
        if is_table_scheme and child_parts:
            for cp in child_parts:
                nc.run_capture(["wipefs", "-a", cp], timeout=30)
        _run_checked(["wipefs", "-a", dev_path], error_code="WIPEFS_FAILED")

    kpartx_mapped = False
    formatted_dev = dev_path
    try:
        if is_table_scheme:
            _run_checked(
                ["sfdisk", "--wipe", "always", dev_path],
                stdin_text=sfdisk_script,
                error_code="PARTITION_FAILED",
            )
            nc.udev_settle()
            if has_partition:
                if kind == "lv":
                    kp_res = _run_checked(["kpartx", "-avs", dev_path], error_code="KPARTX_FAILED")
                    kpartx_mapped = True
                    nc.udev_settle()
                    mapped_parts = uag.parse_kpartx_output(kp_res.stdout)
                    if not mapped_parts:
                        vg_name = target["info"]["vg_name"]
                        lv_name = target["info"]["lv_name"]
                        candidate = f"{nc.lv_mapper_path(vg_name, lv_name)}p1"
                        if Path(candidate).exists():
                            mapped_parts = [candidate]
                    if not mapped_parts:
                        raise StorageError(
                            "KPARTX_FAILED",
                            f"kpartx did not expose a partition mapping for {dev_path}.",
                        )
                    formatted_dev = mapped_parts[0]
                elif kind == "zvol":
                    if shutil.which("partprobe"):
                        nc.run_capture(["partprobe", dev_path], timeout=30)
                    nc.udev_settle()
                    native_part = f"{dev_path}-part1"
                    for _ in range(12):
                        if Path(native_part).exists():
                            break
                        time.sleep(0.25)
                    if Path(native_part).exists():
                        formatted_dev = native_part
                    else:
                        # volmode=dev or udev didn't emit -part1: map via kpartx cleanly
                        _require_tool("kpartx", "kpartx")
                        kp_res = _run_checked(["kpartx", "-avs", dev_path], error_code="KPARTX_FAILED")
                        kpartx_mapped = True
                        nc.udev_settle()
                        mapped_parts = uag.parse_kpartx_output(kp_res.stdout)
                        if not mapped_parts:
                            raise StorageError(
                                "KPARTX_FAILED",
                                f"Neither native '{native_part}' nor kpartx exposed a partition for {dev_path}.",
                            )
                        formatted_dev = mapped_parts[0]
                else:
                    if shutil.which("partprobe"):
                        nc.run_capture(["partprobe", dev_path], timeout=30)
                    nc.udev_settle()
                    formatted_dev = _discover_first_partition_node(dev_path)
            elif kind in {"disk", "zvol"}:
                if shutil.which("partprobe"):
                    nc.run_capture(["partprobe", dev_path], timeout=30)
                nc.udev_settle()

        if needs_ntfs:
            mkfs_cmd = ["mkfs.ntfs", "-Q", "-F"]
            if cluster_bytes:
                mkfs_cmd.extend(["-c", str(cluster_bytes)])
            if fs_label:
                mkfs_cmd.extend(["-L", fs_label])
            mkfs_cmd.append(formatted_dev)
            _run_checked(mkfs_cmd, timeout=300, error_code="MKFS_FAILED")
            nc.udev_settle()
            if init_game_dirs:
                _seed_ntfs_game_directories(formatted_dev, run_as_user=run_as_user)
        elif needs_ext4:
            mkfs_cmd = ["mkfs.ext4", "-F"]
            if fs_label:
                mkfs_cmd.extend(["-L", fs_label])
            mkfs_cmd.append(formatted_dev)
            _run_checked(mkfs_cmd, timeout=300, error_code="MKFS_FAILED")
            nc.udev_settle()
        elif needs_lvm:
            _run_checked(["pvcreate", "-y", formatted_dev], error_code="PVCREATE_FAILED")
            nc.udev_settle()
    finally:
        if kpartx_mapped:
            nc.udev_settle()
            kp_det = nc.run_capture(["kpartx", "-dvs", dev_path], timeout=30)
            if kp_det.returncode != 0:
                uag.detach_kpartx_maps(dev_path)
            nc.udev_settle()

    return {
        "dry_run": False,
        "device": dev_path,
        "kind": kind,
        "scheme": norm_scheme,
        "formatted_device": formatted_dev,
        "ntfs_cluster_size": cluster_bytes,
        "commands": commands,
        "detail": f"Configured {dev_path} with {norm_scheme} ({formatted_dev}).",
    }


def _resolve_partition_role_spec(
    role: str, table_type: str, partlabel: str = ""
) -> tuple[str, str]:
    norm_role = (role or "").strip().lower()
    if norm_role == "lvm_pv":
        norm_role = "lvm"
    if norm_role not in {"lvm", "ext4", "ntfs", "empty"}:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Unsupported partition role {role!r} (expected 'lvm', 'ext4', 'ntfs', or 'empty').",
        )
    if table_type == "gpt":
        type_map = {
            "lvm": GPT_GUID_LINUX_LVM,
            "ext4": GPT_GUID_LINUX_FS,
            "ntfs": GPT_GUID_MS_BASIC_DATA,
            "empty": GPT_GUID_LINUX_FS,
        }
        line_suffix = f"type={type_map[norm_role]}"
        clean_pl = validate_fs_label(partlabel) if partlabel else ""
        if clean_pl:
            line_suffix += f', name="{clean_pl}"'
        return norm_role, line_suffix
    mbr_map = {"lvm": "8e", "ext4": "83", "ntfs": "7", "empty": "83"}
    return norm_role, f"type={mbr_map[norm_role]}"


def apply_disk_partition_plan(
    device: str,
    *,
    table_type: str = "gpt",
    partitions: Sequence[Mapping[str, Any]] = (),
    dry_run: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Create a custom multi-partition layout on a blank/unused whole physical disk (`sfdisk`)
    and initialize each partition according to its role (`lvm`, `ext4`, `ntfs`, or `empty`).
    """
    eff_table = (table_type or "gpt").strip().lower()
    if eff_table == "mbr":
        eff_table = "dos"
    if eff_table not in {"gpt", "dos"}:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Unsupported partition table type {table_type!r} (expected 'gpt' or 'mbr').",
        )

    target = verify_device_safe_for_destructive_op(
        device, allow_lvm_lv=False, disks=disks
    )
    if target["kind"] != "disk":
        raise StorageError(
            "VALIDATION_ERROR",
            f"Multi-partition layout requires a whole physical disk (got partition {target['device']}).",
        )
    dev_path = target["device"]
    disk_info = target["info"]
    total_bytes = int(disk_info.get("size_bytes") or 0)

    specs = [dict(p) for p in partitions if isinstance(p, Mapping)]
    if not specs:
        raise StorageError(
            "VALIDATION_ERROR",
            "Specify at least one partition entry in the disk partition plan.",
        )
    max_parts = 4 if eff_table == "dos" else 16
    if len(specs) > max_parts:
        raise StorageError(
            "VALIDATION_ERROR",
            f"{eff_table.upper()} plan supports at most {max_parts} partitions (requested {len(specs)}).",
        )

    normalized_specs: list[dict[str, Any]] = []
    fixed_bytes_total = 0
    for idx, spec in enumerate(specs, start=1):
        raw_role = str(spec.get("role") or "lvm")
        raw_partlabel = str(spec.get("partlabel") or "")
        norm_role, type_clause = _resolve_partition_role_spec(raw_role, eff_table, raw_partlabel)
        fs_label = validate_fs_label(str(spec.get("label") or ""))
        raw_size = str(spec.get("size") or "").strip()
        is_fill = not raw_size or raw_size.lower() in {"remaining", "max", "100%", "100%free"}
        if is_fill and idx < len(specs):
            raise StorageError(
                "VALIDATION_ERROR",
                f"Partition #{idx} uses remaining free space; only the final partition may omit an explicit size.",
            )
        size_bytes: int | None = None
        if not is_fill:
            parsed_b = _parse_size_to_bytes(raw_size)
            if parsed_b is None or parsed_b < _MIN_FREE_GAP_BYTES:
                raise StorageError(
                    "VALIDATION_ERROR",
                    f"Partition #{idx} size {raw_size!r} is invalid or smaller than 16 MiB.",
                )
            size_bytes = parsed_b
            fixed_bytes_total += parsed_b
        normalized_specs.append(
            {
                "partn": idx,
                "node": _partition_node_for_number(dev_path, idx),
                "role": norm_role,
                "type_clause": type_clause,
                "label": fs_label,
                "size_bytes": size_bytes,
                "is_fill": is_fill,
            }
        )

    if total_bytes > 0 and fixed_bytes_total > max(0, total_bytes - 2 * 1024 * 1024):
        raise StorageError(
            "VALIDATION_ERROR",
            f"Requested fixed partition sizes ({fixed_bytes_total / (1024**3):.2f} GiB) exceed disk capacity ({total_bytes / (1024**3):.2f} GiB).",
        )

    needs_ext4 = any(s["role"] == "ext4" for s in normalized_specs)
    needs_ntfs = any(s["role"] == "ntfs" for s in normalized_specs)
    needs_lvm = any(s["role"] == "lvm" for s in normalized_specs)

    if not dry_run:
        _require_tool("sfdisk", "fdisk")
        if needs_ext4:
            _require_tool("mkfs.ext4", "e2fsprogs")
        if needs_ntfs:
            _require_tool("mkfs.ntfs", "ntfs-3g")
        if needs_lvm:
            _require_tool("pvcreate", "lvm2")

    sfdisk_lines = [f"label: {eff_table}"]
    for s in normalized_specs:
        fields: list[str] = []
        if not s["is_fill"] and s["size_bytes"]:
            size_mib = max(16, int(s["size_bytes"] // (1024 * 1024)))
            fields.append(f"size={size_mib}MiB")
        fields.append(s["type_clause"])
        sfdisk_lines.append(", ".join(fields))
    sfdisk_script = "\n".join(sfdisk_lines) + "\n"

    commands: list[str] = []
    child_parts = [
        str(p.get("name") or "")
        for p in (disk_info.get("partitions") or [])
        if p.get("name")
    ]
    if shutil.which("wipefs") or dry_run:
        for cp in child_parts:
            commands.append(format_cmd(["wipefs", "-a", cp]))
        commands.append(format_cmd(["wipefs", "-a", dev_path]))
    escaped_script = sfdisk_script.replace("\n", "\\n")
    commands.append(
        f"printf '{escaped_script}' | {format_cmd(['sfdisk', '--wipe', 'always', dev_path])}"
    )
    notify_tool = "partx" if (shutil.which("partx") or not shutil.which("partprobe")) else "partprobe"
    commands.append(
        format_cmd(["partx", "-u", dev_path] if notify_tool == "partx" else ["partprobe", dev_path])
    )
    for s in normalized_specs:
        pnode = s["node"]
        if s["role"] == "lvm":
            commands.append(format_cmd(["pvcreate", "-y", pnode]))
        elif s["role"] == "ext4":
            cmd = ["mkfs.ext4", "-F"]
            if s["label"]:
                cmd.extend(["-L", s["label"]])
            cmd.append(pnode)
            commands.append(format_cmd(cmd))
        elif s["role"] == "ntfs":
            cmd = ["mkfs.ntfs", "-Q", "-F"]
            if s["label"]:
                cmd.extend(["-L", s["label"]])
            cmd.append(pnode)
            commands.append(format_cmd(cmd))

    if dry_run:
        return {
            "dry_run": True,
            "device": dev_path,
            "table_type": eff_table,
            "created_partitions": [
                {"node": s["node"], "role": s["role"], "size_bytes": s["size_bytes"], "is_fill": s["is_fill"], "label": s["label"]}
                for s in normalized_specs
            ],
            "commands": commands,
            "detail": f"Dry-run preview to partition {dev_path} ({eff_table.upper()}) into {len(normalized_specs)} partition(s).",
        }

    if shutil.which("wipefs"):
        for cp in child_parts:
            nc.run_capture(["wipefs", "-a", cp], timeout=30)
        _run_checked(["wipefs", "-a", dev_path], error_code="WIPEFS_FAILED")

    _run_checked(
        ["sfdisk", "--wipe", "always", dev_path],
        stdin_text=sfdisk_script,
        error_code="PARTITION_FAILED",
    )
    _notify_kernel_partition_table(dev_path)

    for s in normalized_specs:
        pnode = s["node"]
        if not Path(pnode).exists():
            raise StorageError(
                "PARTITION_NOT_VISIBLE",
                f"Expected new partition node {pnode} did not appear after partitioning {dev_path}.",
            )
        if shutil.which("wipefs"):
            nc.run_capture(["wipefs", "-a", pnode], timeout=30)
        if s["role"] == "lvm":
            _run_checked(["pvcreate", "-y", pnode], error_code="PVCREATE_FAILED")
        elif s["role"] == "ext4":
            cmd = ["mkfs.ext4", "-F"]
            if s["label"]:
                cmd.extend(["-L", s["label"]])
            cmd.append(pnode)
            _run_checked(cmd, timeout=300, error_code="MKFS_FAILED")
        elif s["role"] == "ntfs":
            cmd = ["mkfs.ntfs", "-Q", "-F"]
            if s["label"]:
                cmd.extend(["-L", s["label"]])
            cmd.append(pnode)
            _run_checked(cmd, timeout=300, error_code="MKFS_FAILED")
    nc.udev_settle()

    return {
        "dry_run": False,
        "device": dev_path,
        "table_type": eff_table,
        "created_partitions": [
            {"node": s["node"], "role": s["role"], "size_bytes": s["size_bytes"], "is_fill": s["is_fill"], "label": s["label"]}
            for s in normalized_specs
        ],
        "commands": commands,
        "detail": f"Created {len(normalized_specs)} {eff_table.upper()} partition(s) on {dev_path}.",
    }


def add_disk_partition(
    device: str,
    *,
    role: str = "lvm",
    size: str = "",
    fs_label: str = "",
    part_label: str = "",
    dry_run: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Create a new partition inside unallocated free space on `device` (including an OS SSD
    with free space after existing partitions) and format/initialize it without touching siblings.
    """
    cleaned = validate_dev_path(device, "Disk device")
    disk_list = list(disks) if disks is not None else query_block_devices()
    target_disk = next(
        (d for d in disk_list if nc.canonical_dev_identities(cleaned) & nc.canonical_dev_identities(d["name"])),
        None,
    )
    if target_disk is None:
        raise StorageError("DEVICE_NOT_FOUND", f"Whole disk {cleaned} was not found.")
    if target_disk.get("readonly"):
        raise StorageError("DEVICE_BUSY", f"Disk {target_disk['name']} is read-only.")
    existing_parts = list(target_disk.get("partitions") or [])
    if not existing_parts and (target_disk.get("protected") or target_disk.get("in_use")):
        raise StorageError(
            "PROTECTED_DEVICE" if target_disk.get("protected") else "DEVICE_BUSY",
            f"Disk {target_disk['name']} has no partition table and is already in use.",
            "; ".join(target_disk.get("reasons") or []),
        )

    seg_info = inspect_disk_segments(target_disk)
    if not seg_info["can_add_partition"]:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Disk {target_disk['name']} has no usable unallocated free space (or reached MBR 4-partition limit).",
        )
    pttype = seg_info["pttype"] or "gpt"
    eff_table = "dos" if pttype in {"dos", "mbr"} else "gpt"
    norm_role, type_clause = _resolve_partition_role_spec(role, eff_table, part_label)
    clean_label = validate_fs_label(fs_label)

    free_segs = [s for s in seg_info["segments"] if s.get("kind") == "free" and s.get("usable", True)]
    if not free_segs:
        raise StorageError(
            "VALIDATION_ERROR",
            f"No usable unallocated free space segments >= 16 MiB found on {target_disk['name']}.",
        )

    raw_size = (size or "").strip()
    is_fill = not raw_size or raw_size.lower() in {"remaining", "max", "100%", "100%free"}
    sector_size = max(512, int(seg_info.get("sector_size") or 512))
    align_bytes = 2048 * sector_size

    if is_fill:
        chosen_gap = max(free_segs, key=lambda s: int(s["size_bytes"]))
        req_bytes = int(chosen_gap["size_bytes"])
    else:
        parsed_b = _parse_size_to_bytes(raw_size)
        if parsed_b is None or parsed_b < _MIN_FREE_GAP_BYTES:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Partition size {raw_size!r} is invalid or smaller than 16 MiB.",
            )
        chosen_gap = next(
            (s for s in free_segs if int(s["size_bytes"]) >= parsed_b),
            None,
        )
        if chosen_gap is None:
            max_free_gib = seg_info["largest_free_bytes"] / (1024**3)
            raise StorageError(
                "VALIDATION_ERROR",
                f"Requested partition size ({parsed_b / (1024**3):.2f} GiB) exceeds largest contiguous free gap ({max_free_gib:.2f} GiB).",
            )
        req_bytes = parsed_b

    start_aligned = max(align_bytes, ((int(chosen_gap["start_bytes"]) + align_bytes - 1) // align_bytes) * align_bytes)
    gap_end = int(chosen_gap["end_bytes"])
    if gap_end - start_aligned < _MIN_FREE_GAP_BYTES:
        start_aligned = int(chosen_gap["start_bytes"])
    avail_aligned = max(0, gap_end - start_aligned)
    alloc_bytes = min(req_bytes, avail_aligned) if is_fill else min(req_bytes, avail_aligned)

    used_nums = {
        num
        for p in existing_parts
        if (num := _extract_part_number(str(p.get("name") or ""), p.get("partn"))) is not None
    }
    next_partn = 1
    while next_partn in used_nums:
        next_partn += 1
    predicted_part = _partition_node_for_number(target_disk["name"], next_partn)

    if not dry_run:
        _require_tool("sfdisk", "fdisk")
        if norm_role == "ext4":
            _require_tool("mkfs.ext4", "e2fsprogs")
        elif norm_role == "ntfs":
            _require_tool("mkfs.ntfs", "ntfs-3g")
        elif norm_role == "lvm":
            _require_tool("pvcreate", "lvm2")

    start_sec = start_aligned // sector_size
    size_mib = max(16, alloc_bytes // (1024 * 1024))
    is_uninit = not seg_info["pttype"] and len(existing_parts) == 0

    if is_uninit:
        part_line = (
            type_clause
            if is_fill
            else f"size={size_mib}MiB, {type_clause}"
        )
        sfdisk_script = f"label: {eff_table}\n{part_line}\n"
        sfdisk_cmd = ["sfdisk", "--wipe", "always", target_disk["name"]]
    else:
        part_line = (
            f"start={start_sec}, size={max(1, (gap_end - start_aligned) // sector_size)}, {type_clause}"
            if is_fill
            else f"start={start_sec}, size={size_mib}MiB, {type_clause}"
        )
        sfdisk_script = f"{part_line}\n"
        sfdisk_cmd = ["sfdisk", "--append", "--no-reread", target_disk["name"]]

    commands: list[str] = []
    escaped_script = sfdisk_script.replace("\n", "\\n")
    commands.append(f"printf '{escaped_script}' | {format_cmd(sfdisk_cmd)}")
    notify_tool = "partx" if (shutil.which("partx") or not shutil.which("partprobe")) else "partprobe"
    commands.append(
        format_cmd(
            ["partx", "-u", target_disk["name"]]
            if notify_tool == "partx"
            else ["partprobe", target_disk["name"]]
        )
    )
    if norm_role == "lvm":
        commands.append(format_cmd(["pvcreate", "-y", predicted_part]))
    elif norm_role == "ext4":
        cmd = ["mkfs.ext4", "-F"]
        if clean_label:
            cmd.extend(["-L", clean_label])
        cmd.append(predicted_part)
        commands.append(format_cmd(cmd))
    elif norm_role == "ntfs":
        cmd = ["mkfs.ntfs", "-Q", "-F"]
        if clean_label:
            cmd.extend(["-L", clean_label])
        cmd.append(predicted_part)
        commands.append(format_cmd(cmd))

    if dry_run:
        return {
            "dry_run": True,
            "device": target_disk["name"],
            "partition": predicted_part,
            "partn": next_partn,
            "role": norm_role,
            "size_bytes": alloc_bytes,
            "commands": commands,
            "detail": f"Dry-run preview to create {predicted_part} ({norm_role}, {alloc_bytes / (1024**3):.1f} GiB) in free space on {target_disk['name']}.",
        }

    old_canons: set[str] = set()
    for p in existing_parts:
        old_canons |= nc.canonical_dev_identities(str(p.get("name") or ""))

    _run_checked(sfdisk_cmd, stdin_text=sfdisk_script, error_code="PARTITION_FAILED")
    _notify_kernel_partition_table(target_disk["name"])

    actual_part = predicted_part
    res_lsblk = nc.run_capture(["lsblk", "-nrpo", "NAME,TYPE", target_disk["name"]], timeout=15)
    if res_lsblk.returncode == 0:
        disk_ids = nc.canonical_dev_identities(target_disk["name"])
        for line in res_lsblk.stdout.splitlines():
            cols = line.split()
            if len(cols) >= 2 and cols[1] == "part":
                p_ids = nc.canonical_dev_identities(cols[0])
                if not (disk_ids & p_ids) and not (old_canons & p_ids):
                    actual_part = cols[0]
                    break

    if not Path(actual_part).exists():
        raise StorageError(
            "PARTITION_NOT_VISIBLE",
            f"New partition {actual_part} did not become visible after partitioning {target_disk['name']}.",
        )
    if shutil.which("wipefs"):
        nc.run_capture(["wipefs", "-a", actual_part], timeout=30)
    if norm_role == "lvm":
        _run_checked(["pvcreate", "-y", actual_part], error_code="PVCREATE_FAILED")
    elif norm_role == "ext4":
        cmd = ["mkfs.ext4", "-F"]
        if clean_label:
            cmd.extend(["-L", clean_label])
        cmd.append(actual_part)
        _run_checked(cmd, timeout=300, error_code="MKFS_FAILED")
    elif norm_role == "ntfs":
        cmd = ["mkfs.ntfs", "-Q", "-F"]
        if clean_label:
            cmd.extend(["-L", clean_label])
        cmd.append(actual_part)
        _run_checked(cmd, timeout=300, error_code="MKFS_FAILED")
    nc.udev_settle()

    return {
        "dry_run": False,
        "device": target_disk["name"],
        "partition": actual_part,
        "partn": next_partn,
        "role": norm_role,
        "size_bytes": alloc_bytes,
        "commands": commands,
        "detail": f"Created partition {actual_part} ({norm_role}) on {target_disk['name']}.",
    }


def delete_disk_partition(
    partition_device: str,
    *,
    wipe_signatures: bool = True,
    dry_run: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Safely delete an unused partition (including an unused extra partition on an OS disk),
    hard-blocking protected OS/EFI/boot/swap/Recovery or mounted/LVM partitions.
    """
    disk_list = list(disks) if disks is not None else query_block_devices()
    target = verify_device_safe_for_destructive_op(
        partition_device, allow_lvm_lv=False, disks=disk_list
    )
    if target["kind"] != "part":
        raise StorageError(
            "VALIDATION_ERROR",
            f"Expected a partition device path (got whole disk {target['device']}).",
        )
    part_dev = target["device"]
    part_info = target["info"]
    target_ids = nc.canonical_dev_identities(part_dev)

    parent_disk = ""
    for d in disk_list:
        for p in d.get("partitions") or []:
            if target_ids & nc.canonical_dev_identities(str(p.get("name") or "")):
                parent_disk = str(d.get("name") or "")
                break
        if parent_disk:
            break
    if not parent_disk:
        raise StorageError("DEVICE_NOT_FOUND", f"Could not determine parent disk for {part_dev}.")

    partn = _extract_part_number(part_dev, part_info.get("partn"))
    if partn is None or partn < 1:
        raise StorageError("VALIDATION_ERROR", f"Could not determine partition number for {part_dev}.")

    if not dry_run:
        _require_tool("sfdisk", "fdisk")

    commands: list[str] = []
    if wipe_signatures and (shutil.which("wipefs") or dry_run):
        commands.append(format_cmd(["wipefs", "-a", part_dev]))
    del_cmd = ["sfdisk", "--no-reread", "--delete", parent_disk, str(partn)]
    commands.append(format_cmd(del_cmd))
    notify_tool = "partx" if (shutil.which("partx") or not shutil.which("partprobe")) else "partprobe"
    commands.append(
        format_cmd(["partx", "-u", parent_disk] if notify_tool == "partx" else ["partprobe", parent_disk])
    )

    if dry_run:
        return {
            "dry_run": True,
            "device": part_dev,
            "disk": parent_disk,
            "partn": partn,
            "commands": commands,
            "detail": f"Dry-run preview to delete unused partition {part_dev} (partition #{partn} on {parent_disk}).",
        }

    if wipe_signatures and shutil.which("wipefs"):
        nc.run_capture(["wipefs", "-a", part_dev], timeout=30)
    _run_checked(del_cmd, error_code="PARTITION_DELETE_FAILED")
    _notify_kernel_partition_table(parent_disk)

    return {
        "dry_run": False,
        "device": part_dev,
        "disk": parent_disk,
        "partn": partn,
        "commands": commands,
        "detail": f"Deleted partition {part_dev} from {parent_disk}.",
    }


def _seed_ntfs_game_directories(ntfs_dev: str, *, run_as_user: str = "") -> None:
    """Mount freshly formatted `ntfs_dev` briefly to create `SteamLibrary/` and `hoyo/`."""
    fs_driver, extra_opt = uag.detect_ntfs_driver()
    uid, gid = 0, 0
    if run_as_user and run_as_user != "root":
        try:
            uid, gid, _home = nc.lookup_user_info(run_as_user)
        except KeyError:
            uid, gid = 0, 0
    opts = f"rw,uid={uid},gid={gid},dmask=002,fmask=113"
    if extra_opt:
        opts = f"{opts},{extra_opt}"

    tmp_mnt = Path(tempfile.mkdtemp(prefix="nas-ntfs-init-"))
    mounted = False
    try:
        _run_checked(
            ["mount", "-t", fs_driver, "-o", opts, ntfs_dev, str(tmp_mnt)],
            timeout=60,
            error_code="MOUNT_ERROR",
        )
        mounted = True
        try:
            base = tmp_mnt
            for sub in (
                nc.resolve_default_steam_subdir(),
                nc.resolve_default_hoyo_subdir(),
            ):
                (base / sub).mkdir(parents=True, exist_ok=True)
            nc.run_capture(["sync"], timeout=30)
        finally:
            um = nc.run_capture(["umount", str(tmp_mnt)], timeout=60)
            if um.returncode != 0:
                um2 = nc.run_capture(["umount", "-l", str(tmp_mnt)], timeout=30)
                if um2.returncode != 0:
                    raise StorageError(
                        "UMOUNT_FAILED",
                        f"Unable to unmount temporary NTFS init mount {tmp_mnt}: "
                        f"{(um.stderr or um.stdout or 'umount failed').strip()}",
                        "Leaving the mountpoint intact to avoid deleting files on a live filesystem.",
                    )
            mounted = False
    finally:
        if not mounted:
            shutil.rmtree(tmp_mnt, ignore_errors=True)


# ---------------------------------------------------------------------------
# LVM PV / VG / RAID LV / Thin Pool / Cache Operations
# ---------------------------------------------------------------------------


def manage_volume_group(
    vg_name: str,
    devices: Sequence[str],
    *,
    action: str = "create",
    wipe_signatures: bool = False,
    dry_run: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
    pvs: Sequence[Mapping[str, Any]] | None = None,
    vgs: Sequence[Mapping[str, Any]] | None = None,
    md_arrays: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create a new LVM Volume Group or extend an existing VG with unused disks, partitions, or MD arrays."""
    norm_vg = validate_lvm_name(vg_name, "Volume Group name")
    norm_action = (action or "").strip().lower()
    if norm_action not in {"create", "extend"}:
        raise StorageError("VALIDATION_ERROR", f"Unsupported VG action {action!r} (expected 'create' or 'extend').")

    cleaned_devs: list[str] = []
    seen: set[str] = set()
    for raw in devices:
        d = validate_dev_path(raw)
        if d not in seen:
            seen.add(d)
            cleaned_devs.append(d)
    if not cleaned_devs:
        raise StorageError("VALIDATION_ERROR", "Select at least one physical disk, partition, or MD array.")

    vg_list = list(vgs) if vgs is not None else query_vgs()
    existing_vgs = {v["vg_name"] for v in vg_list}
    if norm_action == "create" and norm_vg in existing_vgs:
        raise StorageError("VALIDATION_ERROR", f"Volume Group {norm_vg!r} already exists.")
    if norm_action == "extend" and norm_vg not in existing_vgs:
        raise StorageError("VALIDATION_ERROR", f"Volume Group {norm_vg!r} does not exist.")

    pv_list = list(pvs) if pvs is not None else query_pvs()
    disk_list = list(disks) if disks is not None else query_block_devices(pvs=pv_list)
    need_md_query = md_arrays is None and (
        disks is None or any(Path(d).name.startswith("md") or "/md/" in d for d in cleaned_devs)
    )
    md_list = (
        list(md_arrays)
        if md_arrays is not None
        else (query_md_arrays(pvs=pv_list, disks=disk_list) if need_md_query else [])
    )
    _validate_no_overlapping_devices(cleaned_devs, disk_list, md_list)

    pv_by_canon: dict[str, Mapping[str, Any]] = {}
    for pv in pv_list:
        for alias in nc.canonical_dev_identities(pv["pv_name"]):
            pv_by_canon[alias] = pv

    needs_pvcreate: list[str] = []
    needs_wipe: list[tuple[str, str, list[str]]] = []
    for dev in cleaned_devs:
        matched_pv = None
        for alias in nc.canonical_dev_identities(dev):
            if alias in pv_by_canon:
                matched_pv = pv_by_canon[alias]
                break
        if matched_pv is not None:
            pv_vg = str(matched_pv.get("vg_name") or "").strip()
            if pv_vg:
                raise StorageError(
                    "DEVICE_BUSY",
                    f"Device {dev} already belongs to Volume Group {pv_vg!r}.",
                )
        else:
            target = verify_device_safe_for_destructive_op(
                dev,
                allow_lvm_lv=False,
                allow_md_array=True,
                disks=disk_list,
                md_arrays=md_list,
            )
            child_parts = [
                str(p["name"])
                for p in (target["info"].get("partitions") or [])
                if p.get("name")
            ]
            if target["kind"] == "disk" and child_parts and not wipe_signatures:
                raise StorageError(
                    "DEVICE_HAS_PARTITIONS",
                    f"Disk {dev} has existing partition(s) ({', '.join(child_parts)}); enable 'Wipe existing signatures' before pvcreate, or select a specific partition.",
                )
            if wipe_signatures:
                needs_wipe.append((dev, target["kind"], child_parts))
            needs_pvcreate.append(dev)

    if not dry_run:
        if needs_wipe:
            _require_tool("wipefs", "util-linux")
        _require_tool("pvcreate", "lvm2")
        _require_tool("vgcreate" if norm_action == "create" else "vgextend", "lvm2")

    commands: list[str] = []
    for dev, dev_kind, child_parts in needs_wipe:
        for pdev in child_parts:
            commands.append(format_cmd(["wipefs", "-a", pdev]))
        commands.append(format_cmd(["wipefs", "-a", dev]))
        if dev_kind == "disk" and child_parts and (shutil.which("partprobe") or dry_run):
            commands.append(format_cmd(["partprobe", dev]))
    for dev in needs_pvcreate:
        commands.append(format_cmd(["pvcreate", "-y", dev]))
    vg_cmd = [
        "vgcreate" if norm_action == "create" else "vgextend",
        "-y",
        norm_vg,
        *cleaned_devs,
    ]
    commands.append(format_cmd(vg_cmd))

    if dry_run:
        return {
            "dry_run": True,
            "action": norm_action,
            "vg": norm_vg,
            "devices": cleaned_devs,
            "wipe_signatures": wipe_signatures,
            "commands": commands,
            "detail": f"Dry-run preview to {norm_action} VG {norm_vg}.",
        }

    for dev, dev_kind, child_parts in needs_wipe:
        for pdev in child_parts:
            _run_checked(["wipefs", "-a", pdev], error_code="WIPEFS_FAILED")
        _run_checked(["wipefs", "-a", dev], error_code="WIPEFS_FAILED")
        if dev_kind == "disk" and child_parts:
            if shutil.which("partprobe"):
                nc.run_capture(["partprobe", dev], timeout=30)
            nc.udev_settle()
    for dev in needs_pvcreate:
        _run_checked(["pvcreate", "-y", dev], error_code="PVCREATE_FAILED")
    _run_checked(vg_cmd, error_code="VG_OP_FAILED")
    nc.udev_settle()
    return {
        "dry_run": False,
        "action": norm_action,
        "vg": norm_vg,
        "devices": cleaned_devs,
        "wipe_signatures": wipe_signatures,
        "commands": commands,
        "detail": f"{'Created' if norm_action == 'create' else 'Extended'} Volume Group {norm_vg} ({', '.join(cleaned_devs)}).",
    }


def _raid_geometry(
    raid_type: str,
    available_pv_count: int,
    *,
    stripes: int | None = None,
    mirrors: int | None = None,
) -> tuple[str, int, int, bool]:
    """
    Validate RAID layout options and return `(norm_raid, data_stripes, total_legs, uses_rmeta)`.
    """
    norm_raid = (raid_type or "linear").strip().lower()
    if norm_raid not in SUPPORTED_RAID_TYPES:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Unsupported LVM RAID type {raid_type!r}. Valid: {', '.join(SUPPORTED_RAID_TYPES)}.",
        )
    min_pvs = int(SUPPORTED_RAID_TYPES[norm_raid]["min_pvs"])
    if available_pv_count < min_pvs:
        raise StorageError(
            "VALIDATION_ERROR",
            f"LVM {norm_raid} requires at least {min_pvs} PVs in the VG/selection (found {available_pv_count}).",
        )
    if norm_raid == "linear":
        return norm_raid, 1, 1, False

    if norm_raid in {"striped", "raid0", "raid0_meta"}:
        eff_stripes = stripes if stripes is not None else available_pv_count
        if eff_stripes < 2 or eff_stripes > available_pv_count:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Stripe count for {norm_raid} must be between 2 and {available_pv_count} (got {eff_stripes}).",
            )
        return norm_raid, eff_stripes, eff_stripes, norm_raid == "raid0_meta"

    if norm_raid == "raid1":
        eff_mirrors = mirrors if mirrors is not None else 1
        if eff_mirrors < 1 or (eff_mirrors + 1) > available_pv_count:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Mirror copies (-m) for raid1 must be between 1 and {available_pv_count - 1} (got {eff_mirrors}).",
            )
        return norm_raid, 1, eff_mirrors + 1, True

    if norm_raid == "raid5":
        eff_stripes = stripes if stripes is not None else (available_pv_count - 1)
        if eff_stripes < 2 or (eff_stripes + 1) > available_pv_count:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Data stripes for raid5 must be between 2 and {available_pv_count - 1} (got {eff_stripes}).",
            )
        return norm_raid, eff_stripes, eff_stripes + 1, True

    if norm_raid == "raid6":
        eff_stripes = stripes if stripes is not None else (available_pv_count - 2)
        if eff_stripes < 3 or (eff_stripes + 2) > available_pv_count:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Data stripes for raid6 must be between 3 and {available_pv_count - 2} (got {eff_stripes}).",
            )
        return norm_raid, eff_stripes, eff_stripes + 2, True

    eff_stripes = stripes if stripes is not None else (available_pv_count // 2)
    if eff_stripes < 2 or (eff_stripes * 2) > available_pv_count:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Stripes for raid10 (with 2-way mirrors) must be between 2 and {available_pv_count // 2} (got {eff_stripes}).",
        )
    return norm_raid, eff_stripes, eff_stripes * 2, True


def _build_raid_type_args(
    raid_type: str,
    available_pv_count: int,
    *,
    stripes: int | None = None,
    stripe_size_kb: int | None = None,
    mirrors: int | None = None,
) -> list[str]:
    norm_raid, data_stripes, total_legs, _ = _raid_geometry(
        raid_type,
        available_pv_count,
        stripes=stripes,
        mirrors=mirrors,
    )
    if norm_raid == "linear":
        return []

    args = ["--type", norm_raid]
    if norm_raid in {"striped", "raid0", "raid0_meta", "raid5", "raid6"}:
        args.extend(["-i", str(data_stripes)])
    elif norm_raid == "raid1":
        args.extend(["-m", str(total_legs - 1)])
    elif norm_raid == "raid10":
        args.extend(["-i", str(data_stripes), "-m", "1"])

    if stripe_size_kb is not None and norm_raid != "raid1":
        if stripe_size_kb < 4 or stripe_size_kb > 4096 or (stripe_size_kb & (stripe_size_kb - 1)) != 0:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Stripe size must be a power of 2 between 4 and 4096 KiB (got {stripe_size_kb}).",
            )
        args.extend(["-I", f"{stripe_size_kb}k"])

    return args


def _format_binary_gib_tib(num_bytes: int) -> str:
    if num_bytes >= 1024**4:
        return f"{math.floor((num_bytes / (1024**4)) * 100) / 100:.2f} TiB"
    if num_bytes >= 1024**3:
        return f"{math.floor((num_bytes / (1024**3)) * 100) / 100:.2f} GiB"
    return f"{max(0, num_bytes) // (1024**2)} MiB"


def _resolve_raid_lv_size_args(
    size_args: list[str],
    *,
    norm_raid: str,
    data_stripes: int,
    total_legs: int,
    uses_rmeta: bool,
    target_pvs: Sequence[Mapping[str, Any]],
    vg_entry: Mapping[str, Any],
    norm_vg: str,
    is_thinpool: bool = False,
    meta_bytes: int = 0,
    redundant_meta: bool = False,
    label: str = "LV size",
) -> list[str]:
    """
    Resolve percentage size specs (`%FREE`, `%PVS`, `%VG`) for LVM RAID volumes into exact
    logical extent counts (`-l <extents>`) and validate explicit `-L` sizes so RAID parity,
    `_rmeta` overhead, unequal PVs, and thin-pool metadata headroom never exhaust a PV.

    LVM2 treats `%FREE` as a percentage of total raw VG free space applied as an upper limit
    on the LV's *logical* (post-parity) size, which on RAID 5/6/10/1 easily exceeds 100% of
    the array's usable capacity and fills the smallest PV to 0 free extents.
    """
    if norm_raid == "linear" or not size_args:
        return list(size_args)

    extent_size = int(vg_entry.get("extent_size_bytes") or 0) or (4 * 1024 * 1024)
    rmeta_unit_extents = max(1, math.ceil((4 * 1024 * 1024) / extent_size))
    rmeta_extents = rmeta_unit_extents if uses_rmeta else 0
    meta_data_extents = math.ceil(meta_bytes / extent_size) if (is_thinpool and meta_bytes > 0) else 0
    meta_rmeta_extents = rmeta_unit_extents if (is_thinpool and redundant_meta) else 0
    meta_leg_extents = (meta_data_extents + meta_rmeta_extents) if is_thinpool else 0

    raw_pv_free = [int(p.get("pv_free_bytes") or 0) // extent_size for p in target_pvs]
    if target_pvs and any(e > 0 for e in raw_pv_free):
        pv_free_extents = raw_pv_free
    elif int(vg_entry.get("vg_free_bytes") or 0) > 0:
        eff_n = max(len(target_pvs), int(vg_entry.get("pv_count") or 0), total_legs)
        approx = (int(vg_entry.get("vg_free_bytes") or 0) // eff_n) // extent_size
        pv_free_extents = [approx] * eff_n
    else:
        if size_args[0] == "-l":
            raise StorageError(
                "VALIDATION_ERROR",
                f"Cannot resolve {label} ({size_args[1]}) because Volume Group {norm_vg!r} reports no free space.",
            )
        return list(size_args)

    if len(pv_free_extents) < total_legs:
        raise StorageError(
            "VALIDATION_ERROR",
            f"{norm_raid.upper()} requires {total_legs} PVs with free space, but only {len(pv_free_extents)} were found in {norm_vg!r}.",
        )

    desc_free = sorted(pv_free_extents, reverse=True)
    bottleneck_free = desc_free[total_legs - 1]
    reserve_per_leg = rmeta_extents + meta_leg_extents
    max_leg_extents = max(0, bottleneck_free - reserve_per_leg)
    max_usable_bytes = max_leg_extents * data_stripes * extent_size

    if size_args[0] == "-l":
        m_pct = _EXTENT_PCT_RE.match(size_args[1])
        if not m_pct:
            return list(size_args)
        pct = int(m_pct.group(1))
        scope = m_pct.group(2).upper()
        if scope == "VG" and target_pvs and all(int(p.get("pv_size_bytes") or 0) > 0 for p in target_pvs):
            desc_size = sorted([int(p.get("pv_size_bytes") or 0) // extent_size for p in target_pvs], reverse=True)
            base_leg_extents = max(0, desc_size[total_legs - 1] - reserve_per_leg)
            target_leg_extents = (base_leg_extents * pct) // 100
            if target_leg_extents > max_leg_extents:
                raise StorageError(
                    "VALIDATION_ERROR",
                    f"{label} ({size_args[1]}) exceeds currently free {norm_raid.upper()} capacity on {norm_vg!r} "
                    f"(max usable after overhead: {_format_binary_gib_tib(max_usable_bytes)}).",
                )
        else:
            if max_leg_extents <= 0:
                extra_msg = " and thin-pool metadata" if is_thinpool else ""
                raise StorageError(
                    "VALIDATION_ERROR",
                    f"Not enough free space per PV in {norm_vg!r} for {norm_raid.upper()} data{extra_msg} "
                    f"(smallest selected PV leg has {_format_binary_gib_tib(bottleneck_free * extent_size)} free; "
                    f"at least {_format_binary_gib_tib((reserve_per_leg + 1) * extent_size)} per PV is required).",
                )
            target_leg_extents = (max_leg_extents * pct) // 100

        if target_leg_extents < 1:
            raise StorageError(
                "VALIDATION_ERROR",
                f"{label} ({size_args[1]}) allocates less than 1 usable {norm_raid.upper()} stripe extent on {norm_vg!r}.",
            )
        return ["-l", str(target_leg_extents * data_stripes)]

    if size_args[0] == "-L":
        req_bytes = _parse_size_to_bytes(size_args[1])
        if req_bytes is None or req_bytes <= 0:
            return list(size_args)
        req_logical_extents = math.ceil(req_bytes / extent_size)
        req_leg_extents = math.ceil(req_logical_extents / data_stripes)
        per_pv_needed = req_leg_extents + rmeta_extents
        if per_pv_needed > bottleneck_free:
            max_no_meta = max(0, bottleneck_free - rmeta_extents) * data_stripes * extent_size
            raise StorageError(
                "VALIDATION_ERROR",
                f"{label} ({size_args[1]}) exceeds usable {norm_raid.upper()} capacity in {norm_vg!r}.",
                f"Smallest PV leg has {_format_binary_gib_tib(bottleneck_free * extent_size)} free "
                f"(max usable: {_format_binary_gib_tib(max_usable_bytes if is_thinpool else max_no_meta)}"
                + (" after reserving metadata headroom" if is_thinpool else "")
                + ").",
            )
        if is_thinpool:
            remaining = [e - per_pv_needed if idx < total_legs else e for idx, e in enumerate(desc_free)]
            if redundant_meta:
                pvs_with_room = sum(1 for r in remaining if r >= meta_leg_extents)
                meta_ok = pvs_with_room >= 2
            else:
                meta_ok = sum(remaining) >= meta_data_extents
            if not meta_ok:
                raise StorageError(
                    "VALIDATION_ERROR",
                    f"{label} ({size_args[1]}) leaves insufficient free extents for the thin-pool metadata LV "
                    f"({_format_binary_gib_tib(meta_bytes)}"
                    + (" mirrored across 2 PVs" if redundant_meta else "")
                    + ").",
                    f"Reduce {label} to at most {_format_binary_gib_tib(max_usable_bytes)} "
                    f"(or use a percentage such as '90%FREE', which reserves metadata headroom automatically).",
                )
    return list(size_args)


def _is_lvm_raid_fragmentation_error(exc: StorageError) -> bool:
    """
    Detect the upstream LVM2 `lvcreate` allocator bug (`lib/metadata/lv_manip.c`,
    `A_CLING_TO_ALLOCATED` setting `num_positional_areas = ah->area_count` without
    `+ ah->parity_count`): when a PV's free space is split across multiple non-contiguous
    segments, `lvcreate --type raid5/6` can place a parity `_rimage` segment on a PV
    already holding another `_rimage` and abort with:
      `LV <vg>/<lv>_rimage_N using PV <pv> is not redundant.`
    """
    return "is not redundant" in (exc.message or "").lower()


def _wait_for_raid_lv_sync(
    vg_name: str,
    lv_name: str,
    *,
    timeout: float = 30.0,
    poll_interval: float = 0.25,
) -> None:
    """
    Wait for a newly created tiny RAID seed LV (1 extent per leg) to finish its
    initial sync so `lvextend --alloc cling` can extend it immediately.
    """
    lv_spec = f"{vg_name}/{lv_name}"
    deadline = time.monotonic() + timeout
    last_pct: float | None = None
    while True:
        res = nc.run_capture(
            ["lvs", "--noheadings", "--nosuffix", "-o", "copy_percent", lv_spec],
            timeout=15,
        )
        raw = (res.stdout or "").strip() if res.returncode == 0 else ""
        if res.returncode == 0:
            if not raw:
                return
            pct = _parse_float_safe(raw)
            if pct is None or pct >= 100.0:
                return
            last_pct = pct
        if time.monotonic() >= deadline:
            pct_str = f"{last_pct:.1f}%" if last_pct is not None else "unknown"
            raise StorageError(
                "LVCREATE_FAILED",
                f"Timed out waiting for RAID seed LV {lv_spec} to finish initial sync (copy_percent={pct_str}).",
            )
        time.sleep(poll_interval)


def create_lvm_volume(
    vg_name: str,
    lv_name: str,
    *,
    kind: str,
    size: str,
    raid_type: str = "linear",
    thinpool_lv: str = "",
    meta_size: str = "1G",
    stripes: int | None = None,
    stripe_size_kb: int | None = None,
    mirrors: int | None = None,
    pv_devices: Sequence[str] = (),
    filesystem: str = "none",
    fs_label: str = "",
    init_game_dirs: bool = False,
    run_as_user: str = "",
    dry_run: bool = False,
    pvs: Sequence[Mapping[str, Any]] | None = None,
    vgs: Sequence[Mapping[str, Any]] | None = None,
    lvs: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Create an LVM Thin Pool (linear or LVM RAID-backed), a Thin LV, or a Standard/RAID Thick LV,
    with optional immediate filesystem formatting (`gpt-ntfs`, `ext4`, `ntfs`).
    """
    norm_vg = validate_lvm_name(vg_name, "Volume Group")
    norm_lv = validate_lvm_name(lv_name, "Logical Volume")
    norm_kind = (kind or "").strip().lower()
    if norm_kind not in {"thinpool", "thin", "thick"}:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Invalid LV kind {kind!r} (expected 'thinpool', 'thin', or 'thick').",
        )
    norm_fs = (filesystem or "none").strip().lower()
    if norm_fs not in {"none", "gpt-ntfs", "mbr-ntfs", "gpt-ext4", "ext4", "ntfs"}:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Unsupported filesystem option {filesystem!r} (expected 'none', 'gpt-ntfs', 'mbr-ntfs', 'gpt-ext4', 'ext4', or 'ntfs').",
        )
    if norm_kind == "thinpool" and norm_fs != "none":
        raise StorageError(
            "VALIDATION_ERROR",
            "Thin pools cannot be formatted directly; format a thin LV created inside the pool.",
        )
    norm_label = validate_fs_label(fs_label)

    vg_list = list(vgs) if vgs is not None else query_vgs()
    vg_entry = next((v for v in vg_list if v["vg_name"] == norm_vg), None)
    if vg_entry is None:
        raise StorageError("VALIDATION_ERROR", f"Volume Group {norm_vg!r} was not found.")

    lv_list = list(lvs) if lvs is not None else query_lvs()
    existing_lvs = {item["lv_name"]: item for item in lv_list if item["vg_name"] == norm_vg}
    if norm_lv in existing_lvs:
        raise StorageError("VALIDATION_ERROR", f"Logical Volume {norm_vg}/{norm_lv} already exists.")

    pv_list = list(pvs) if pvs is not None else query_pvs()
    vg_pvs = [item for item in pv_list if item.get("vg_name") == norm_vg]
    selected_pvs: list[str] = []
    if pv_devices:
        vg_pv_canons = {
            alias: item["pv_name"]
            for item in vg_pvs
            for alias in nc.canonical_dev_identities(item["pv_name"])
        }
        for raw_pv in pv_devices:
            cleaned_pv = validate_dev_path(raw_pv, "PV device")
            matched = next(
                (vg_pv_canons[a] for a in nc.canonical_dev_identities(cleaned_pv) if a in vg_pv_canons),
                None,
            )
            if not matched:
                raise StorageError(
                    "VALIDATION_ERROR",
                    f"PV {cleaned_pv} is not a member of Volume Group {norm_vg!r}.",
                )
            if matched not in selected_pvs:
                selected_pvs.append(matched)

    eff_pv_count = len(selected_pvs) if selected_pvs else max(len(vg_pvs), int(vg_entry.get("pv_count") or 0))
    commands: list[str] = []
    raid_fallback_ctx: dict[str, Any] | None = None

    if norm_kind == "thin":
        norm_pool = validate_lvm_name(thinpool_lv, "Thin Pool LV")
        pool_entry = existing_lvs.get(norm_pool)
        if pool_entry is None or pool_entry.get("role") != "thin-pool":
            raise StorageError(
                "VALIDATION_ERROR",
                f"Thin pool {norm_vg}/{norm_pool} does not exist.",
            )
        size_args = build_lvcreate_size_args(size, virtual=True, label="Virtual size")
        create_cmds = [
            ["lvcreate", "-y", *size_args, "-T", f"{norm_vg}/{norm_pool}", "-n", norm_lv]
        ]
    elif norm_kind == "thinpool":
        norm_raid = (raid_type or "linear").strip().lower()
        size_args = build_lvcreate_size_args(size, virtual=False, label="Thin pool data size")
        meta_args = build_lvcreate_size_args(meta_size or "1G", virtual=False, label="Thin pool metadata size")
        if meta_args[0] != "-L":
            raise StorageError(
                "VALIDATION_ERROR",
                "Thin pool metadata size must use explicit units such as '512M' or '2G'.",
            )
        if norm_raid == "linear":
            create_cmds = [
                [
                    "lvcreate",
                    "-y",
                    "--type",
                    "thin-pool",
                    *size_args,
                    "--poolmetadatasize",
                    meta_args[1],
                    "-n",
                    norm_lv,
                    norm_vg,
                    *selected_pvs,
                ]
            ]
        else:
            norm_raid, data_stripes, total_legs, uses_rmeta = _raid_geometry(
                norm_raid,
                eff_pv_count,
                stripes=stripes,
                mirrors=mirrors,
            )
            raid_args = _build_raid_type_args(
                norm_raid,
                eff_pv_count,
                stripes=stripes,
                stripe_size_kb=stripe_size_kb,
                mirrors=mirrors,
            )
            meta_lv = f"{norm_lv}_meta"
            if meta_lv in existing_lvs:
                raise StorageError(
                    "VALIDATION_ERROR",
                    f"Temporary metadata LV {norm_vg}/{meta_lv} already exists.",
                )
            redundant_meta = norm_raid in {"raid1", "raid5", "raid6", "raid10"} and eff_pv_count >= 2
            meta_raid_args = ["--type", "raid1", "-m", "1"] if redundant_meta else []
            target_pv_entries = (
                [p for p in vg_pvs if p.get("pv_name") in set(selected_pvs)]
                if selected_pvs
                else vg_pvs
            )
            resolved_size_args = _resolve_raid_lv_size_args(
                size_args,
                norm_raid=norm_raid,
                data_stripes=data_stripes,
                total_legs=total_legs,
                uses_rmeta=uses_rmeta,
                target_pvs=target_pv_entries,
                vg_entry=vg_entry,
                norm_vg=norm_vg,
                is_thinpool=True,
                meta_bytes=_parse_size_to_bytes(meta_args[1]) or 0,
                redundant_meta=redundant_meta,
                label="Thin pool data size",
            )
            if norm_raid in {"raid1", "raid5", "raid6", "raid10"}:
                raid_fallback_ctx = {
                    "raid_args": raid_args,
                    "resolved_size_args": resolved_size_args,
                    "data_stripes": data_stripes,
                    "selected_pvs": selected_pvs,
                }
            create_cmds = [
                [
                    "lvcreate",
                    "-y",
                    *raid_args,
                    *resolved_size_args,
                    "-n",
                    norm_lv,
                    norm_vg,
                    *selected_pvs,
                ],
                [
                    "lvcreate",
                    "-y",
                    *meta_raid_args,
                    *meta_args,
                    "-n",
                    meta_lv,
                    norm_vg,
                    *selected_pvs,
                ],
                [
                    "lvconvert",
                    "-y",
                    "--type",
                    "thin-pool",
                    "--poolmetadata",
                    f"{norm_vg}/{meta_lv}",
                    f"{norm_vg}/{norm_lv}",
                ],
            ]
    else:  # thick (linear or RAID)
        norm_raid, data_stripes, total_legs, uses_rmeta = _raid_geometry(
            raid_type,
            eff_pv_count,
            stripes=stripes,
            mirrors=mirrors,
        )
        raid_args = _build_raid_type_args(
            norm_raid,
            eff_pv_count,
            stripes=stripes,
            stripe_size_kb=stripe_size_kb,
            mirrors=mirrors,
        )
        size_args = build_lvcreate_size_args(size, virtual=False, label="LV size")
        target_pv_entries = (
            [p for p in vg_pvs if p.get("pv_name") in set(selected_pvs)]
            if selected_pvs
            else vg_pvs
        )
        resolved_size_args = _resolve_raid_lv_size_args(
            size_args,
            norm_raid=norm_raid,
            data_stripes=data_stripes,
            total_legs=total_legs,
            uses_rmeta=uses_rmeta,
            target_pvs=target_pv_entries,
            vg_entry=vg_entry,
            norm_vg=norm_vg,
            is_thinpool=False,
            label="LV size",
        )
        if norm_raid in {"raid1", "raid5", "raid6", "raid10"}:
            raid_fallback_ctx = {
                "raid_args": raid_args,
                "resolved_size_args": resolved_size_args,
                "data_stripes": data_stripes,
                "selected_pvs": selected_pvs,
            }
        create_cmds = [
            [
                "lvcreate",
                "-y",
                *raid_args,
                *resolved_size_args,
                "-n",
                norm_lv,
                norm_vg,
                *selected_pvs,
            ]
        ]

    for c in create_cmds:
        commands.append(format_cmd(c))

    dev_path = f"/dev/{norm_vg}/{norm_lv}"
    format_scheme = {
        "gpt-ntfs": "gpt-ntfs",
        "mbr-ntfs": "mbr-ntfs",
        "gpt-ext4": "gpt-ext4",
        "ext4": "raw-ext4",
        "ntfs": "raw-ntfs",
    }.get(norm_fs)

    if format_scheme:
        fake_lv_entry = {
            "vg_name": norm_vg,
            "lv_name": norm_lv,
            "dev_path": dev_path,
            "role": norm_kind,
            "is_open": False,
        }
        fmt_preview = partition_and_format_device(
            dev_path,
            scheme=format_scheme,
            label=norm_label,
            init_game_dirs=init_game_dirs,
            run_as_user=run_as_user,
            dry_run=True,
            disks=[],
            lvs=[fake_lv_entry],
        )
        commands.extend(fmt_preview["commands"])

    if dry_run:
        return {
            "dry_run": True,
            "vg": norm_vg,
            "lv": norm_lv,
            "dev_path": dev_path,
            "kind": norm_kind,
            "raid_type": raid_type if norm_kind != "thin" else None,
            "filesystem": norm_fs,
            "commands": commands,
            "detail": f"Dry-run preview to create {norm_kind} LV {norm_vg}/{norm_lv}.",
        }

    _require_tool("lvcreate", "lvm2")
    if any(c[0] == "lvconvert" for c in create_cmds):
        _require_tool("lvconvert", "lvm2")
    if norm_kind in {"thinpool", "thin"} and not shutil.which("thin_check"):
        raise StorageError(
            "TOOL_MISSING",
            "Thin provisioning utilities ('thin_check') are missing. Install package 'thin-provisioning-tools'.",
        )

    executed_lvs: list[str] = []
    used_fragmentation_fallback = False
    try:
        for idx, c in enumerate(create_cmds):
            is_primary_raid_create = (
                raid_fallback_ctx is not None
                and c[0] == "lvcreate"
                and "-n" in c
                and c[c.index("-n") + 1] == norm_lv
            )
            try:
                _run_checked(c, timeout=180, error_code="LVCREATE_FAILED")
                if c[0] == "lvcreate" and "-n" in c:
                    executed_lvs.append(c[c.index("-n") + 1])
            except StorageError as exc:
                if not is_primary_raid_create or not _is_lvm_raid_fragmentation_error(exc):
                    raise
                assert raid_fallback_ctx is not None
                seed_size_args = ["-l", str(raid_fallback_ctx["data_stripes"])]
                if raid_fallback_ctx["resolved_size_args"] == seed_size_args:
                    raise
                _require_tool("lvextend", "lvm2")
                seed_cmd = [
                    "lvcreate",
                    "-y",
                    *raid_fallback_ctx["raid_args"],
                    *seed_size_args,
                    "-n",
                    norm_lv,
                    norm_vg,
                    *raid_fallback_ctx["selected_pvs"],
                ]
                extend_cmd = [
                    "lvextend",
                    "-y",
                    "--alloc",
                    "cling",
                    *raid_fallback_ctx["resolved_size_args"],
                    f"{norm_vg}/{norm_lv}",
                    *raid_fallback_ctx["selected_pvs"],
                ]
                _run_checked(seed_cmd, timeout=180, error_code="LVCREATE_FAILED")
                executed_lvs.append(norm_lv)
                used_fragmentation_fallback = True
                _wait_for_raid_lv_sync(norm_vg, norm_lv)
                _run_checked(extend_cmd, timeout=180, error_code="LVCREATE_FAILED")
                orig_fmt = format_cmd(c)
                if orig_fmt in commands:
                    pos = commands.index(orig_fmt)
                    commands[pos : pos + 1] = [format_cmd(seed_cmd), format_cmd(extend_cmd)]
                else:
                    commands.extend([format_cmd(seed_cmd), format_cmd(extend_cmd)])
        nc.udev_settle()

        if format_scheme:
            fresh_lv = {
                "vg_name": norm_vg,
                "lv_name": norm_lv,
                "dev_path": dev_path,
                "role": norm_kind,
                "is_open": False,
            }
            partition_and_format_device(
                dev_path,
                scheme=format_scheme,
                label=norm_label,
                init_game_dirs=init_game_dirs,
                run_as_user=run_as_user,
                dry_run=False,
                disks=[],
                lvs=[fresh_lv],
            )
    except BaseException:
        for created_name in reversed(executed_lvs):
            nc.run_capture(["lvremove", "-y", f"{norm_vg}/{created_name}"], timeout=30)
        raise

    return {
        "dry_run": False,
        "vg": norm_vg,
        "lv": norm_lv,
        "dev_path": dev_path,
        "kind": norm_kind,
        "raid_type": raid_type if norm_kind != "thin" else None,
        "filesystem": norm_fs,
        "commands": commands,
        "detail": f"Created {norm_kind} LV {norm_vg}/{norm_lv}"
        + (f" ({norm_fs})" if norm_fs != "none" else "")
        + ".",
    }


def remove_lvm_volume(
    vg_name: str,
    lv_name: str,
    *,
    protected_lvs: Sequence[str] = (),
    allow_configured: bool = False,
    detach_cache: bool = True,
    assume_unexported_for_dry_run: bool = False,
    dry_run: bool = False,
    lvs: Sequence[Mapping[str, Any]] | None = None,
    vgs: Sequence[Mapping[str, Any]] | None = None,
    pvs: Sequence[Mapping[str, Any]] | None = None,
    disks: Sequence[Mapping[str, Any]] | None = None,
    proc_mounts: Sequence[Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """Safely remove an unused, closed LVM Logical Volume (auto-detaching cache when requested)."""
    norm_vg = validate_lvm_name(vg_name, "Volume Group")
    norm_lv = validate_lvm_name(lv_name, "Logical Volume")

    if not allow_configured and norm_lv in set(protected_lvs):
        raise StorageError(
            "PROTECTED_LV",
            f"Refusing to delete active configured volume {norm_vg}/{norm_lv}.",
            "Confirm deletion of configured NAS volumes, remove it from served clones, or switch configured NAS paths first.",
        )

    lv_list = list(lvs) if lvs is not None else query_lvs()
    entry = next(
        (item for item in lv_list if item["vg_name"] == norm_vg and item["lv_name"] == norm_lv),
        None,
    )
    if entry is None:
        raise StorageError("LV_NOT_FOUND", f"Logical Volume {norm_vg}/{norm_lv} was not found.")
    if entry.get("protected"):
        raise StorageError(
            "PROTECTED_DEVICE",
            f"Refusing to delete protected Logical Volume {norm_vg}/{norm_lv}.",
            "; ".join(str(r) for r in (entry.get("reasons") or [])),
        )

    vg_list = list(vgs) if vgs is not None else query_vgs()
    pv_list = list(pvs) if pvs is not None else query_pvs()
    disk_list = list(disks) if disks is not None else query_block_devices(pvs=pv_list)
    vg_entry = next((v for v in vg_list if v.get("vg_name") == norm_vg), None)
    if vg_entry is not None and vg_entry.get("protected"):
        raise StorageError(
            "PROTECTED_DEVICE",
            f"Refusing to delete {norm_vg}/{norm_lv}: Volume Group {norm_vg!r} is protected.",
            "; ".join(str(v) for v in (vg_entry.get("system_mounts") or [])),
        )
    vg_mount_info = _find_vg_mounts(
        norm_vg, lv_list, pv_list, disk_list, proc_mounts=proc_mounts
    )
    if vg_mount_info.get("system_mounts"):
        raise StorageError(
            "PROTECTED_DEVICE",
            f"Refusing to delete {norm_vg}/{norm_lv}: VG {norm_vg!r} contains OS/system mount(s) "
            f"({', '.join(vg_mount_info['system_mounts'])}).",
        )

    if entry.get("role") == "thin-pool":
        thin_children = [
            item["lv_name"]
            for item in lv_list
            if item["vg_name"] == norm_vg and item.get("pool_lv") == norm_lv
        ]
        if thin_children:
            raise StorageError(
                "DEVICE_BUSY",
                f"Thin pool {norm_vg}/{norm_lv} still contains thin LV(s): {', '.join(thin_children)}.",
            )

    mounted_kids = nc.find_mounted_children(entry["dev_path"])
    if mounted_kids:
        sys_mounts = [mp for _d, mp in mounted_kids if _is_protected_mount(mp)]
        if sys_mounts:
            raise StorageError(
                "PROTECTED_DEVICE",
                f"Refusing to delete {norm_vg}/{norm_lv}: contains protected OS/system mount(s) ({', '.join(sys_mounts)}).",
            )
        desc = ", ".join(f"{dev}->{mp}" for dev, mp in mounted_kids)
        raise StorageError(
            "DEVICE_BUSY",
            f"Logical Volume {norm_vg}/{norm_lv} is currently mounted ({desc}).",
        )
    if entry.get("is_open") and not (dry_run and assume_unexported_for_dry_run):
        raise StorageError(
            "DEVICE_BUSY",
            f"Logical Volume {norm_vg}/{norm_lv} is currently open (attr={entry.get('lv_attr')}).",
            "Unexport active iSCSI target or close mounts/VM first.",
        )

    is_cached = bool(entry.get("cached"))
    if is_cached and not detach_cache:
        raise StorageError(
            "DEVICE_BUSY",
            f"Logical Volume {norm_vg}/{norm_lv} has an active LVM cache; detach cache first.",
        )

    commands: list[str] = []
    uncache_cmd = ["lvconvert", "-y", "--uncache", f"{norm_vg}/{norm_lv}"]
    if is_cached:
        commands.append(format_cmd(uncache_cmd))
    rm_cmd = ["lvremove", "-y", f"{norm_vg}/{norm_lv}"]
    commands.append(format_cmd(rm_cmd))

    if dry_run:
        return {
            "dry_run": True,
            "vg": norm_vg,
            "lv": norm_lv,
            "detached_cache": is_cached,
            "commands": commands,
            "detail": f"Dry-run preview to remove {norm_vg}/{norm_lv}.",
        }

    if is_cached:
        _require_tool("lvconvert", "lvm2")
    _require_tool("lvremove", "lvm2")
    if is_cached:
        res_uc = nc.run_capture(uncache_cmd, timeout=600)
        if res_uc.returncode != 0 and entry.get("role") == "thin-pool":
            fb_cmd = ["lvconvert", "-y", "--uncache", f"{norm_vg}/{norm_lv}_tdata"]
            res_fb = nc.run_capture(fb_cmd, timeout=600)
            if res_fb.returncode != 0:
                detail = (res_uc.stderr or res_uc.stdout or res_fb.stderr or res_fb.stdout).strip()
                raise StorageError("LVCONVERT_UNCACHE_FAILED", f"Failed to detach cache: {detail}")
        elif res_uc.returncode != 0:
            detail = (res_uc.stderr or res_uc.stdout).strip()
            raise StorageError("LVCONVERT_UNCACHE_FAILED", f"Failed to detach cache: {detail}")

    _run_checked(rm_cmd, timeout=60, error_code="LVREMOVE_FAILED")
    nc.udev_settle()
    return {
        "dry_run": False,
        "vg": norm_vg,
        "lv": norm_lv,
        "detached_cache": is_cached,
        "commands": commands,
        "detail": f"Removed Logical Volume {norm_vg}/{norm_lv}.",
    }


def remove_volume_group(
    vg_name: str,
    *,
    force_remove_lvs: bool = False,
    unmount_non_system: bool = False,
    wipe_pvs: bool = True,
    assume_unexported_for_dry_run: bool = False,
    dry_run: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
    pvs: Sequence[Mapping[str, Any]] | None = None,
    vgs: Sequence[Mapping[str, Any]] | None = None,
    lvs: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Safely tear down and delete an LVM Volume Group (`vgremove`) and optionally wipe its member PVs.
    Never overridable if any LV or member PV in the VG holds an OS/system mount (`/`, `/boot`, `/usr`, etc.).
    """
    norm_vg = validate_lvm_name(vg_name, "Volume Group")
    vg_list = list(vgs) if vgs is not None else query_vgs()
    vg_entry = next((v for v in vg_list if v["vg_name"] == norm_vg), None)
    if vg_entry is None:
        raise StorageError("VG_NOT_FOUND", f"Volume Group {norm_vg!r} was not found.")

    pv_list = list(pvs) if pvs is not None else query_pvs()
    lv_list = list(lvs) if lvs is not None else query_lvs()
    disk_list = list(disks) if disks is not None else query_block_devices(pvs=pv_list)

    vg_pvs = [pv for pv in pv_list if pv.get("vg_name") == norm_vg]
    vg_lvs = [lv for lv in lv_list if lv.get("vg_name") == norm_vg]

    mount_info = _find_vg_mounts(norm_vg, lv_list, pv_list, disk_list)
    if mount_info["system_mounts"]:
        raise StorageError(
            "PROTECTED_DEVICE",
            f"Refusing to delete Volume Group {norm_vg!r}: contains protected OS/system mount(s) ({', '.join(mount_info['system_mounts'])}).",
        )

    non_sys_mounts = sorted(
        mount_info["non_system_mounts"],
        key=lambda item: len(item[1]),
        reverse=True,
    )
    if non_sys_mounts and not unmount_non_system:
        desc = ", ".join(f"{dev}->{mp}" for dev, mp, _lvp in non_sys_mounts)
        raise StorageError(
            "DEVICE_BUSY",
            f"Volume Group {norm_vg!r} has mounted filesystem(s): {desc}.",
            "Unmount filesystems first or enable unmount_non_system.",
        )

    if vg_lvs and not force_remove_lvs:
        lv_names = ", ".join(lv["lv_name"] for lv in vg_lvs)
        raise StorageError(
            "VG_NOT_EMPTY",
            f"Volume Group {norm_vg!r} still contains {len(vg_lvs)} Logical Volume(s): {lv_names}.",
            "Enable 'Delete all LVs inside VG' to tear down volumes automatically.",
        )

    mounted_lv_paths = {lv_dev for _d, _mp, lv_dev in non_sys_mounts}
    thin_pool_with_children = {
        str(lv.get("pool_lv") or "")
        for lv in vg_lvs
        if lv.get("role") == "thin" and lv.get("pool_lv")
    }
    for lv in vg_lvs:
        if not lv.get("is_open"):
            continue
        lv_dev = str(lv.get("dev_path") or f"/dev/{norm_vg}/{lv['lv_name']}")
        if unmount_non_system and lv_dev in mounted_lv_paths:
            continue
        if lv.get("role") == "thin-pool" and lv["lv_name"] in thin_pool_with_children:
            continue
        if dry_run and assume_unexported_for_dry_run:
            continue
        raise StorageError(
            "DEVICE_BUSY",
            f"Logical Volume {norm_vg}/{lv['lv_name']} is currently open (attr={lv.get('lv_attr')}).",
            "Unexport active iSCSI targets, stop the updater VM, or close holders before deleting the VG.",
        )

    # Order LV removals cleanly: snapshots -> remaining thin LVs -> cached pools/thick -> thin-pools -> thick LVs
    thin_snaps = [lv for lv in vg_lvs if lv.get("role") == "thin" and lv.get("origin")]
    thin_roots = [lv for lv in vg_lvs if lv.get("role") == "thin" and not lv.get("origin")]
    thin_pools = [lv for lv in vg_lvs if lv.get("role") == "thin-pool"]
    thick_lvs = [lv for lv in vg_lvs if lv.get("role") not in {"thin", "thin-pool"}]

    ordered_lvs_to_uncache = [lv for lv in (*thin_pools, *thick_lvs) if lv.get("cached")]
    ordered_lvs_to_remove = [*thin_snaps, *thin_roots, *thin_pools, *thick_lvs]
    pv_names = [pv["pv_name"] for pv in vg_pvs]

    commands: list[str] = []
    for _dev, mp, _lvp in non_sys_mounts:
        commands.append(format_cmd(["umount", mp]))
    for lv in [*thin_snaps, *thin_roots]:
        commands.append(format_cmd(["lvremove", "-y", f"{norm_vg}/{lv['lv_name']}"]))
    for lv in ordered_lvs_to_uncache:
        commands.append(format_cmd(["lvconvert", "-y", "--uncache", f"{norm_vg}/{lv['lv_name']}"]))
    for lv in [*thin_pools, *thick_lvs]:
        commands.append(format_cmd(["lvremove", "-y", f"{norm_vg}/{lv['lv_name']}"]))
    commands.append(format_cmd(["vgchange", "-an", norm_vg]))
    commands.append(format_cmd(["vgremove", "-y", norm_vg]))
    if wipe_pvs:
        for pv_dev in pv_names:
            commands.append(format_cmd(["pvremove", "-y", pv_dev]))
            if shutil.which("wipefs") or dry_run:
                commands.append(format_cmd(["wipefs", "-a", pv_dev]))

    if dry_run:
        return {
            "dry_run": True,
            "vg": norm_vg,
            "removed_lvs": [lv["lv_name"] for lv in ordered_lvs_to_remove],
            "wiped_pvs": pv_names if wipe_pvs else [],
            "commands": commands,
            "detail": f"Dry-run preview to delete VG {norm_vg}"
            + (f" ({len(ordered_lvs_to_remove)} LV(s))" if ordered_lvs_to_remove else "")
            + ".",
        }

    _require_tool("vgremove", "lvm2")
    _require_tool("vgchange", "lvm2")
    if ordered_lvs_to_remove:
        _require_tool("lvremove", "lvm2")
    if ordered_lvs_to_uncache:
        _require_tool("lvconvert", "lvm2")
    if wipe_pvs and pv_names:
        _require_tool("pvremove", "lvm2")

    for _dev, mp, _lvp in non_sys_mounts:
        _run_checked(["umount", mp], timeout=60, error_code="UMOUNT_FAILED")
    for lv in [*thin_snaps, *thin_roots]:
        _run_checked(["lvremove", "-y", f"{norm_vg}/{lv['lv_name']}"], timeout=60, error_code="LVREMOVE_FAILED")
    for lv in ordered_lvs_to_uncache:
        uc_cmd = ["lvconvert", "-y", "--uncache", f"{norm_vg}/{lv['lv_name']}"]
        res_uc = nc.run_capture(uc_cmd, timeout=600)
        if res_uc.returncode != 0 and lv.get("role") == "thin-pool":
            res_fb = nc.run_capture(["lvconvert", "-y", "--uncache", f"{norm_vg}/{lv['lv_name']}_tdata"], timeout=600)
            if res_fb.returncode != 0:
                detail = (res_uc.stderr or res_uc.stdout or res_fb.stderr or res_fb.stdout).strip()
                raise StorageError("LVCONVERT_UNCACHE_FAILED", f"Failed to detach cache from {norm_vg}/{lv['lv_name']}: {detail}")
        elif res_uc.returncode != 0:
            detail = (res_uc.stderr or res_uc.stdout).strip()
            raise StorageError("LVCONVERT_UNCACHE_FAILED", f"Failed to detach cache from {norm_vg}/{lv['lv_name']}: {detail}")
    for lv in [*thin_pools, *thick_lvs]:
        _run_checked(["lvremove", "-y", f"{norm_vg}/{lv['lv_name']}"], timeout=60, error_code="LVREMOVE_FAILED")

    _run_checked(["vgchange", "-an", norm_vg], timeout=60, error_code="VG_OP_FAILED")
    _run_checked(["vgremove", "-y", norm_vg], timeout=60, error_code="VG_OP_FAILED")
    if wipe_pvs:
        for pv_dev in pv_names:
            _run_checked(["pvremove", "-y", pv_dev], timeout=30, error_code="PVREMOVE_FAILED")
            if shutil.which("wipefs"):
                _run_checked(["wipefs", "-a", pv_dev], timeout=30, error_code="WIPEFS_FAILED")
    nc.udev_settle()
    return {
        "dry_run": False,
        "vg": norm_vg,
        "removed_lvs": [lv["lv_name"] for lv in ordered_lvs_to_remove],
        "wiped_pvs": pv_names if wipe_pvs else [],
        "commands": commands,
        "detail": f"Deleted Volume Group {norm_vg}"
        + (f" and wiped {len(pv_names)} PV(s)" if wipe_pvs and pv_names else "")
        + ".",
    }


def manage_physical_volume(
    device: str,
    *,
    wipe_signatures: bool = True,
    dry_run: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
    pvs: Sequence[Mapping[str, Any]] | None = None,
    vgs: Sequence[Mapping[str, Any]] | None = None,
    lvs: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Safely detach an empty PV from its VG (`vgreduce`) and remove its PV label (`pvremove`)."""
    cleaned_dev = validate_dev_path(device, "PV device")
    pv_list = list(pvs) if pvs is not None else query_pvs()
    matched_pv = next(
        (pv for pv in pv_list if nc.canonical_dev_identities(cleaned_dev) & nc.canonical_dev_identities(pv["pv_name"])),
        None,
    )
    if matched_pv is None:
        raise StorageError("DEVICE_NOT_FOUND", f"Device {cleaned_dev} is not an active LVM Physical Volume.")

    pv_dev = str(matched_pv["pv_name"])
    pv_vg = str(matched_pv.get("vg_name") or "").strip()
    vg_list = list(vgs) if vgs is not None else query_vgs()
    lv_list = list(lvs) if lvs is not None else query_lvs()
    disk_list = list(disks) if disks is not None else query_block_devices(pvs=pv_list)

    # Hard block OS/system disks or VGs with OS/system mounts
    target_ids = nc.canonical_dev_identities(pv_dev)
    for d in disk_list:
        if d.get("protected") and (target_ids & nc.canonical_dev_identities(d["name"])):
            raise StorageError("PROTECTED_DEVICE", f"Refusing PV removal on protected OS disk {pv_dev}.")
        for part in d.get("partitions") or []:
            if part.get("protected") and (target_ids & nc.canonical_dev_identities(part["name"])):
                raise StorageError("PROTECTED_DEVICE", f"Refusing PV removal on protected OS partition {pv_dev}.")

    if pv_vg:
        mount_info = _find_vg_mounts(pv_vg, lv_list, pv_list, disk_list)
        if mount_info["system_mounts"]:
            raise StorageError(
                "PROTECTED_DEVICE",
                f"Refusing PV removal from VG {pv_vg!r}: contains protected OS/system mount(s) ({', '.join(mount_info['system_mounts'])}).",
            )
        if int(matched_pv.get("pv_used_bytes") or 0) > 0:
            raise StorageError(
                "DEVICE_BUSY",
                f"PV {pv_dev} in VG {pv_vg!r} still has allocated extents.",
                "Remove LVs using this PV or use 'Delete VG' instead.",
            )
        vg_entry = next((v for v in vg_list if v["vg_name"] == pv_vg), None)
        vg_pv_count = int(vg_entry.get("pv_count") or 0) if vg_entry else sum(
            1 for item in pv_list if item.get("vg_name") == pv_vg
        )
        if vg_pv_count <= 1:
            raise StorageError(
                "VALIDATION_ERROR",
                f"PV {pv_dev} is the last Physical Volume in VG {pv_vg!r}.",
                "Use 'Delete VG' to remove the Volume Group instead.",
            )

    commands: list[str] = []
    if pv_vg:
        commands.append(format_cmd(["vgreduce", pv_vg, pv_dev]))
    commands.append(format_cmd(["pvremove", "-y", pv_dev]))
    if wipe_signatures and (shutil.which("wipefs") or dry_run):
        commands.append(format_cmd(["wipefs", "-a", pv_dev]))

    if dry_run:
        return {
            "dry_run": True,
            "device": pv_dev,
            "vg": pv_vg or None,
            "wipe_signatures": wipe_signatures,
            "commands": commands,
            "detail": f"Dry-run preview to remove PV {pv_dev}" + (f" from VG {pv_vg}" if pv_vg else "") + ".",
        }

    _require_tool("pvremove", "lvm2")
    if pv_vg:
        _require_tool("vgreduce", "lvm2")
        _run_checked(["vgreduce", pv_vg, pv_dev], timeout=30, error_code="VG_OP_FAILED")
    _run_checked(["pvremove", "-y", pv_dev], timeout=30, error_code="PVREMOVE_FAILED")
    if wipe_signatures and shutil.which("wipefs"):
        _run_checked(["wipefs", "-a", pv_dev], timeout=30, error_code="WIPEFS_FAILED")
    nc.udev_settle()
    return {
        "dry_run": False,
        "device": pv_dev,
        "vg": pv_vg or None,
        "wipe_signatures": wipe_signatures,
        "commands": commands,
        "detail": f"Removed PV label on {pv_dev}" + (f" (detached from VG {pv_vg})" if pv_vg else "") + ".",
    }


def setup_steam_staging_volume(
    *,
    source_kind: str = "vg_lv",
    vg_name: str = "",
    lv_name: str = "lv_steam_staging",
    lv_size: str = "120G",
    raid_type: str = "linear",
    pv_devices: Sequence[str] = (),
    device: str = "",
    format_ext4: bool = True,
    fs_label: str = "SteamStage",
    mount_point: str = "/mnt/steam-staging",
    existing_path: str = "",
    zfs_dataset: str = "",
    zfs_quota: str = "",
    persist_fstab: bool = True,
    run_as_user: str = "",
    dry_run: bool = False,
    env_file: Path | None = None,
    fstab_path: Path = Path("/etc/fstab"),
    disks: Sequence[Mapping[str, Any]] | None = None,
    pvs: Sequence[Mapping[str, Any]] | None = None,
    vgs: Sequence[Mapping[str, Any]] | None = None,
    lvs: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Create and/or bind a fast case-sensitive staging mount (`STEAM_DOWNLOAD_STAGING`)
    from an existing mount, unused partition/disk, dedicated LVM LV, or native ZFS dataset.
    """
    norm_kind = (source_kind or "vg_lv").strip().lower()
    if norm_kind not in {"vg_lv", "partition", "existing_mount", "zfs_dataset"}:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Unsupported Steam staging source_kind {source_kind!r} "
            "(expected 'vg_lv', 'partition', 'existing_mount', or 'zfs_dataset').",
        )

    eff_env = nc.get_dotenv_path(env_file)
    if norm_kind == "zfs_dataset":
        norm_mp = validate_mount_path(mount_point or "/mnt/steam-staging", "STEAM_DOWNLOAD_STAGING")
        if eff_env:
            master_mnt = Path(nc.resolve_default_mount_dir(env_file=eff_env))
            if norm_mp == master_mnt or master_mnt in norm_mp.parents:
                raise StorageError(
                    "VALIDATION_ERROR",
                    f"STEAM_DOWNLOAD_STAGING ({norm_mp}) must be outside NAS_MOUNT_DIR ({master_mnt}).",
                )
        import zfs_backend as zb

        ds_target = (zfs_dataset or "").strip()
        if not ds_target:
            pool_prefix = vg_name.strip() or nc.resolve_zfs_dataset_prefix(env_file=eff_env)
            if not pool_prefix:
                raise StorageError("VALIDATION_ERROR", "Select a ZFS pool/dataset for Steam staging.")
            ds_target = zb.zvol_dataset_name(pool_prefix, lv_name or "steam_staging")
        try:
            zres = zb.create_zfs_filesystem(
                ds_target,
                mountpoint=str(norm_mp),
                compression="lz4",
                atime="off",
                sync="disabled",
                recordsize="128k",
                casesensitivity="sensitive",
                quota=zfs_quota,
                chown_user=run_as_user,
                set_steam_staging=True,
                env_file=eff_env,
                dry_run=dry_run,
            )
        except zb.ZfsError as exc:
            raise StorageError(exc.code, exc.message, exc.detail) from exc
        return {
            "dry_run": dry_run,
            "source_kind": norm_kind,
            "device": ds_target,
            "dataset": ds_target,
            "mount_point": zres["mountpoint"],
            "persist_fstab": False,
            "commands": zres["commands"],
            "detail": zres["detail"],
        }
    if norm_kind == "existing_mount":
        target_path = validate_mount_path(existing_path or mount_point, "STEAM_DOWNLOAD_STAGING")
        if eff_env:
            master_mnt = Path(nc.resolve_default_mount_dir(env_file=eff_env))
            if (
                target_path == master_mnt
                or master_mnt in target_path.parents
                or target_path in master_mnt.parents
            ):
                raise StorageError(
                    "VALIDATION_ERROR",
                    f"STEAM_DOWNLOAD_STAGING ({target_path}) must be outside NAS_MOUNT_DIR ({master_mnt}).",
                )
        info = inspect_mount_path(str(target_path), fstab_path=fstab_path)
        if not dry_run:
            if not info.get("exists") and not info.get("is_mountpoint"):
                raise StorageError(
                    "PATH_NOT_FOUND",
                    f"Directory {target_path} does not exist.",
                )
            if info.get("is_windows_fs"):
                raise StorageError(
                    "VALIDATION_ERROR",
                    f"{target_path} uses Windows/case-insensitive filesystem ({info.get('fstype')}); ext4/xfs is required for SteamCMD staging.",
                )
        commands = [f"# Configure STEAM_DOWNLOAD_STAGING={target_path}"]
        if dry_run:
            return {
                "dry_run": True,
                "source_kind": norm_kind,
                "mount_point": str(target_path),
                "device": info.get("device"),
                "commands": commands,
                "detail": f"Dry-run preview to configure STEAM_DOWNLOAD_STAGING={target_path}.",
            }
        if eff_env:
            save_storage_paths_config(
                eff_env,
                steam_download_staging=str(target_path),
                owner_user=run_as_user or None,
            )
        return {
            "dry_run": False,
            "source_kind": norm_kind,
            "mount_point": str(target_path),
            "device": info.get("device"),
            "commands": commands,
            "detail": f"Configured STEAM_DOWNLOAD_STAGING={target_path}.",
        }

    norm_mp = validate_mount_path(mount_point or "/mnt/steam-staging", "STEAM_DOWNLOAD_STAGING")
    if eff_env:
        master_mnt = Path(nc.resolve_default_mount_dir(env_file=eff_env))
        if norm_mp == master_mnt or master_mnt in norm_mp.parents:
            raise StorageError(
                "VALIDATION_ERROR",
                f"STEAM_DOWNLOAD_STAGING ({norm_mp}) must be outside NAS_MOUNT_DIR ({master_mnt}).",
            )

    commands: list[str] = []
    block_dev = ""
    if norm_kind == "partition":
        disk_list = list(disks) if disks is not None else query_block_devices(pvs=pvs)
        cleaned_dev = validate_dev_path(device, "Staging SSD/disk device")
        cleaned_ids = nc.canonical_dev_identities(cleaned_dev)
        for d in disk_list:
            if (cleaned_ids & nc.canonical_dev_identities(d["name"])) and d.get("protected"):
                raise StorageError(
                    "PROTECTED_DEVICE",
                    f"Refusing to use protected OS disk {d['name']} for Steam staging.",
                )
            for part in d.get("partitions") or []:
                if (cleaned_ids & nc.canonical_dev_identities(part["name"])) and part.get("protected"):
                    raise StorageError(
                        "PROTECTED_DEVICE",
                        f"Refusing to use protected OS/boot/swap partition {part['name']} for Steam staging.",
                    )
        # Check if device is whole disk vs partition
        target = verify_device_safe_for_destructive_op(cleaned_dev, allow_lvm_lv=True, disks=disk_list, lvs=lvs) if format_ext4 else None
        is_whole_disk = bool(target and target["kind"] == "disk")
        if format_ext4:
            fmt_res = partition_and_format_device(
                cleaned_dev,
                scheme="gpt-ext4" if is_whole_disk else "raw-ext4",
                label=fs_label or "SteamStage",
                dry_run=dry_run,
                disks=disk_list,
                lvs=lvs,
            )
            commands.extend(fmt_res["commands"])
            block_dev = str(fmt_res["formatted_device"])
        else:
            block_dev = cleaned_dev
            if not dry_run:
                detected_fs = _probe_blkid_field(block_dev, "TYPE").lower()
                if detected_fs and detected_fs not in FAST_CASE_SENSITIVE_FS_TYPES:
                    raise StorageError(
                        "VALIDATION_ERROR",
                        f"{block_dev} has filesystem {detected_fs!r}; enable Format as ext4 first.",
                    )
        mnt_res = mount_host_filesystem(
            block_dev,
            str(norm_mp),
            fstype="ext4",
            persist_fstab=persist_fstab,
            chown_user=run_as_user,
            dry_run=dry_run,
            fstab_path=fstab_path,
        )
        commands.extend(mnt_res["commands"])
    else:  # vg_lv
        norm_vg = validate_lvm_name(vg_name, "Volume Group name")
        norm_lv = validate_lvm_name(lv_name or "lv_steam_staging", "Staging LV name")
        lv_res = create_lvm_volume(
            norm_vg,
            norm_lv,
            kind="thick",
            size=lv_size or "120G",
            raid_type=raid_type or "linear",
            pv_devices=pv_devices,
            filesystem="ext4",
            fs_label=fs_label or "SteamStage",
            run_as_user=run_as_user,
            dry_run=dry_run,
            pvs=pvs,
            vgs=vgs,
            lvs=lvs,
        )
        commands.extend(lv_res["commands"])
        block_dev = str(lv_res["dev_path"])
        try:
            mnt_res = mount_host_filesystem(
                block_dev,
                str(norm_mp),
                fstype="ext4",
                persist_fstab=persist_fstab,
                chown_user=run_as_user,
                dry_run=dry_run,
                fstab_path=fstab_path,
            )
            commands.extend(mnt_res["commands"])
        except BaseException:
            if not dry_run:
                nc.run_capture(["lvremove", "-y", f"{norm_vg}/{norm_lv}"], timeout=60)
            raise

    if eff_env:
        commands.append(f"# Persist STEAM_DOWNLOAD_STAGING={norm_mp} in {eff_env}")
        if not dry_run:
            save_storage_paths_config(
                eff_env,
                steam_download_staging=str(norm_mp),
                owner_user=run_as_user or None,
            )

    return {
        "dry_run": dry_run,
        "source_kind": norm_kind,
        "device": block_dev,
        "mount_point": str(norm_mp),
        "persist_fstab": persist_fstab,
        "commands": commands,
        "detail": (
            f"{'Dry-run preview to provision' if dry_run else 'Provisioned'} ext4 Steam staging "
            f"{block_dev} -> {norm_mp}."
        ),
    }


def setup_raid_lvm_stack(
    vg_name: str,
    *,
    use_existing_vg: bool = False,
    devices: Sequence[str] = (),
    wipe_signatures: bool = False,
    raid_type: str = "raid5",
    stripe_size_kb: int | None = None,
    mirrors: int | None = None,
    layout: str = "thinpool_master",
    pool_name: str = "thinpool_game",
    pool_size: str = "90%FREE",
    meta_size: str = "1G",
    lv_name: str = "lv_game_master",
    lv_size: str = "2T",
    filesystem: str = "gpt-ntfs",
    fs_label: str = "Games",
    init_game_dirs: bool = True,
    run_as_user: str = "",
    cache_config: Mapping[str, Any] | None = None,
    extra_volumes: Sequence[Mapping[str, Any]] = (),
    staging_config: Mapping[str, Any] | None = None,
    save_env_paths: bool = False,
    env_file: Path | None = None,
    fstab_path: Path = Path("/etc/fstab"),
    dry_run: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
    pvs: Sequence[Mapping[str, Any]] | None = None,
    vgs: Sequence[Mapping[str, Any]] | None = None,
    lvs: Sequence[Mapping[str, Any]] | None = None,
    md_arrays: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    One-shot guided provisioning for an LVM RAID stack from physical disks or an existing VG:
      1. Optionally create a new VG (`wipefs` + `pvcreate` + `vgcreate`) from selected physical disks.
      2. Create either a RAID Thin Pool + formatted Thin LV (`layout='thinpool_master'`) OR
         a direct RAID Thick LV + filesystem (`layout='direct_lv'`).
      3. Optionally attach SSD/NVMe cache to the Thin Pool / LV (`cache_config`).
      4. Optionally create additional spare LVs (`extra_volumes`, e.g. Jellyfin/Torrents) + mounts.
      5. Optionally provision & mount ext4 SteamCMD staging (`staging_config`).
    """
    norm_vg = validate_lvm_name(vg_name, "Volume Group name")
    norm_layout = (layout or "thinpool_master").strip().lower()
    if norm_layout not in {"thinpool_master", "direct_lv"}:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Unsupported LVM layout {layout!r} (expected 'thinpool_master' or 'direct_lv').",
        )
    norm_lv = validate_lvm_name(lv_name, "Logical Volume name")
    norm_pool = validate_lvm_name(pool_name, "Thin Pool LV name") if norm_layout == "thinpool_master" else ""

    norm_fs = (filesystem or "gpt-ntfs").strip().lower()
    if norm_fs not in {"none", "gpt-ntfs", "mbr-ntfs", "gpt-ext4", "ext4", "ntfs", "raw-ntfs", "raw-ext4"}:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Unsupported filesystem preset {filesystem!r}.",
        )
    lv_fs = {"raw-ntfs": "ntfs", "raw-ext4": "ext4"}.get(norm_fs, norm_fs)

    # Pre-validate extra volumes, cache config, and staging config before making any changes.
    used_lv_names = {norm_lv}
    if norm_pool:
        used_lv_names.add(norm_pool)
        used_lv_names.add(f"{norm_pool}_meta")
    used_mounts: set[str] = set()
    validated_extras: list[dict[str, Any]] = []
    for idx, raw_ex in enumerate(extra_volumes or (), start=1):
        if not isinstance(raw_ex, Mapping):
            raise StorageError("VALIDATION_ERROR", f"Extra volume #{idx} must be a mapping.")
        ex_name = validate_lvm_name(str(raw_ex.get("lv_name") or ""), f"Extra volume #{idx} LV name")
        if ex_name in used_lv_names:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Duplicate LV name {ex_name!r} across primary and extra volumes.",
            )
        used_lv_names.add(ex_name)
        ex_raid = str(raw_ex.get("raid_type") or "linear").strip().lower()
        ex_size = str(raw_ex.get("size") or "").strip()
        if not ex_size:
            raise StorageError("VALIDATION_ERROR", f"Extra volume {ex_name!r} requires a size.")
        ex_fs = str(raw_ex.get("filesystem") or "ext4").strip().lower()
        if ex_fs not in {"none", "gpt-ntfs", "mbr-ntfs", "gpt-ext4", "ext4", "ntfs"}:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Unsupported filesystem {ex_fs!r} for extra volume {ex_name!r}.",
            )
        ex_label = validate_fs_label(str(raw_ex.get("fs_label") or ""))
        ex_mp = str(raw_ex.get("mount_point") or "").strip()
        norm_ex_mp = ""
        if ex_mp:
            if ex_fs in {"none", "gpt-ntfs", "mbr-ntfs", "gpt-ext4"}:
                raise StorageError(
                    "VALIDATION_ERROR",
                    f"Host mount point {ex_mp!r} for {ex_name!r} requires direct 'ext4' or 'ntfs' filesystem (got {ex_fs!r}).",
                )
            norm_ex_mp = str(validate_mount_path(ex_mp, f"Mount point for {ex_name}"))
            if norm_ex_mp in used_mounts:
                raise StorageError("VALIDATION_ERROR", f"Duplicate mount point {norm_ex_mp!r}.")
            used_mounts.add(norm_ex_mp)
        validated_extras.append(
            {
                "lv_name": ex_name,
                "raid_type": ex_raid,
                "size": ex_size,
                "filesystem": ex_fs,
                "fs_label": ex_label,
                "mount_point": norm_ex_mp,
                "persist_fstab": bool(raw_ex.get("persist_fstab", True)),
                "chown_user": str(raw_ex.get("chown_user") or run_as_user or ""),
                "stripe_size_kb": raw_ex.get("stripe_size_kb"),
            }
        )

    pv_list = list(pvs) if pvs is not None else query_pvs()
    vg_list = list(vgs) if vgs is not None else query_vgs()
    lv_list = list(lvs) if lvs is not None else query_lvs()
    disk_list = list(disks) if disks is not None else query_block_devices(pvs=pv_list)

    commands: list[str] = []
    selected_devs = [validate_dev_path(d) for d in devices if str(d).strip()]
    selected_canons: set[str] = set()
    for d in selected_devs:
        selected_canons |= nc.canonical_dev_identities(d)

    validated_cache: dict[str, Any] | None = None
    if cache_config:
        c_dev = validate_dev_path(str(cache_config.get("fast_device") or ""), "Cache SSD/NVMe device")
        if nc.canonical_dev_identities(c_dev) & selected_canons:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Cache device {c_dev} cannot also be selected as a data array PV in the same step.",
            )
        c_lv = validate_lvm_name(
            str(cache_config.get("cache_lv_name") or f"cache_{norm_pool or norm_lv}"),
            "Cache LV name",
        )
        if c_lv in used_lv_names:
            raise StorageError("VALIDATION_ERROR", f"Cache LV name {c_lv!r} collides with another volume.")
        used_lv_names.add(c_lv)
        validated_cache = {
            "fast_device": c_dev,
            "cache_size": str(cache_config.get("cache_size") or "100%PVS"),
            "cache_lv_name": c_lv,
            "cache_type": str(cache_config.get("cache_type") or "cache"),
            "cache_mode": str(cache_config.get("cache_mode") or "writethrough"),
            "chunk_size": str(cache_config.get("chunk_size") or "auto"),
            "migration_threshold": cache_config.get("migration_threshold"),
            "wipe_signatures": bool(cache_config.get("wipe_signatures", False)),
        }

    validated_staging: dict[str, Any] | None = None
    if staging_config:
        st_kind = str(staging_config.get("source_kind") or "vg_lv").strip().lower()
        raw_st_mp = (
            staging_config.get("existing_path") or staging_config.get("mount_point")
            if st_kind == "existing_mount"
            else staging_config.get("mount_point")
        )
        st_mp = str(raw_st_mp or "/mnt/steam-staging").strip()
        norm_st_mp = str(validate_mount_path(st_mp, "STEAM_DOWNLOAD_STAGING"))
        if norm_st_mp in used_mounts:
            raise StorageError("VALIDATION_ERROR", f"Duplicate mount point {norm_st_mp!r} with Steam staging.")
        used_mounts.add(norm_st_mp)
        st_lv = validate_lvm_name(
            str(staging_config.get("lv_name") or "lv_steam_staging"),
            "Staging LV name",
        )
        if st_kind == "vg_lv":
            if st_lv in used_lv_names:
                raise StorageError("VALIDATION_ERROR", f"Staging LV name {st_lv!r} collides with another LV.")
            used_lv_names.add(st_lv)
        validated_staging = {
            **dict(staging_config),
            "source_kind": st_kind,
            "lv_name": st_lv,
            "mount_point": norm_st_mp,
            "lv_size": str(staging_config.get("lv_size") or "120G"),
            "raid_type": str(staging_config.get("raid_type") or "linear"),
            "persist_fstab": bool(staging_config.get("persist_fstab", True)),
            "run_as_user": str(staging_config.get("run_as_user") or run_as_user or ""),
        }

    if not use_existing_vg:
        if not selected_devs:
            raise StorageError(
                "VALIDATION_ERROR",
                "Select at least one physical disk or unassigned PV to create the new Volume Group.",
            )
        vg_res = manage_volume_group(
            norm_vg,
            selected_devs,
            action="create",
            wipe_signatures=wipe_signatures,
            dry_run=dry_run,
            disks=disk_list,
            pvs=pv_list,
            vgs=vg_list,
            md_arrays=md_arrays,
        )
        commands.extend(vg_res["commands"])
        if dry_run:
            dev_size_map: dict[str, int] = {}
            for d_entry in disk_list:
                dsz = int(d_entry.get("size_bytes") or 0)
                if dsz > 0:
                    for alias in nc.canonical_dev_identities(str(d_entry.get("name") or "")):
                        dev_size_map[alias] = dsz
                for part in d_entry.get("partitions") or []:
                    psz = int(part.get("size_bytes") or 0)
                    if psz > 0:
                        for alias in nc.canonical_dev_identities(str(part.get("name") or "")):
                            dev_size_map[alias] = psz
            for md_entry in md_arrays or ():
                msz = int(md_entry.get("size_bytes") or 0)
                if msz > 0:
                    for alias in nc.canonical_dev_identities(str(md_entry.get("name") or "")):
                        dev_size_map[alias] = msz
            pe_bytes = 4 * 1024 * 1024
            eff_pvs: list[dict[str, Any]] = []
            for d in vg_res["devices"]:
                raw_sz = next(
                    (dev_size_map[a] for a in nc.canonical_dev_identities(d) if a in dev_size_map),
                    10**12,
                )
                pv_sz = ((raw_sz - 1024 * 1024) // pe_bytes) * pe_bytes if raw_sz > 2 * pe_bytes else raw_sz
                eff_pvs.append({"pv_name": d, "vg_name": norm_vg, "pv_size_bytes": pv_sz, "pv_free_bytes": pv_sz})
            total_free = sum(int(p["pv_free_bytes"]) for p in eff_pvs)
            eff_vgs: list[dict[str, Any]] = [
                {
                    "vg_name": norm_vg,
                    "pv_count": len(vg_res["devices"]),
                    "vg_size_bytes": total_free,
                    "vg_free_bytes": total_free,
                    "extent_size_bytes": pe_bytes,
                }
            ]
            eff_lvs: list[dict[str, Any]] = []
        else:
            eff_pvs = query_pvs()
            eff_vgs = query_vgs()
            eff_lvs = query_lvs()
    else:
        eff_pvs = list(pv_list)
        eff_vgs = list(vg_list)
        eff_lvs = list(lv_list)

    # Restrict primary RAID & extra VG LVs to slow/data PVs so SSD cache/staging PVs aren't accidentally mixed into HDD RAID stripes.
    data_pv_filter = selected_devs if selected_devs else ()
    if use_existing_vg and not data_pv_filter:
        excluded_ids: set[str] = set()
        if validated_cache is not None:
            excluded_ids |= nc.canonical_dev_identities(
                str(validated_cache.get("fast_device") or "")
            )
        if validated_staging is not None and validated_staging.get("device"):
            excluded_ids |= nc.canonical_dev_identities(
                str(validated_staging.get("device") or "")
            )
        derived_pvs = [
            str(pv.get("pv_name") or "")
            for pv in eff_pvs
            if str(pv.get("vg_name") or "") == norm_vg
            and str(pv.get("pv_name") or "")
            and not (nc.canonical_dev_identities(str(pv.get("pv_name") or "")) & excluded_ids)
        ]
        if derived_pvs:
            data_pv_filter = tuple(derived_pvs)
    created_lvs_in_stack: list[str] = []
    mounted_in_stack: list[tuple[str, bool]] = []
    created_extras_summary: list[dict[str, Any]] = []
    cache_result: dict[str, Any] | None = None
    staging_result: dict[str, Any] | None = None

    try:
        if norm_layout == "thinpool_master":
            pool_res = create_lvm_volume(
                norm_vg,
                norm_pool,
                kind="thinpool",
                size=pool_size,
                raid_type=raid_type,
                meta_size=meta_size,
                stripe_size_kb=stripe_size_kb,
                mirrors=mirrors,
                pv_devices=data_pv_filter,
                filesystem="none",
                dry_run=dry_run,
                pvs=eff_pvs,
                vgs=eff_vgs,
                lvs=eff_lvs,
            )
            commands.extend(pool_res["commands"])
            if not dry_run:
                created_lvs_in_stack.append(norm_pool)
                eff_pvs = query_pvs()
                eff_vgs = query_vgs()
                eff_lvs = query_lvs()
            else:
                eff_lvs = [
                    *eff_lvs,
                    {
                        "vg_name": norm_vg,
                        "lv_name": norm_pool,
                        "dev_path": f"/dev/{norm_vg}/{norm_pool}",
                        "role": "thin-pool",
                        "is_open": False,
                        "is_active": True,
                    },
                ]
            lv_res = create_lvm_volume(
                norm_vg,
                norm_lv,
                kind="thin",
                size=lv_size,
                thinpool_lv=norm_pool,
                filesystem=lv_fs,
                fs_label=fs_label,
                init_game_dirs=init_game_dirs,
                run_as_user=run_as_user,
                dry_run=dry_run,
                pvs=eff_pvs,
                vgs=eff_vgs,
                lvs=eff_lvs,
            )
            commands.extend(lv_res["commands"])
            if not dry_run:
                created_lvs_in_stack.append(norm_lv)
                eff_pvs = query_pvs()
                eff_vgs = query_vgs()
                eff_lvs = query_lvs()
            else:
                eff_lvs = [
                    *eff_lvs,
                    {
                        "vg_name": norm_vg,
                        "lv_name": norm_lv,
                        "dev_path": f"/dev/{norm_vg}/{norm_lv}",
                        "role": "thin",
                        "pool_lv": norm_pool,
                        "is_open": False,
                        "is_active": True,
                    },
                ]
        else:
            lv_res = create_lvm_volume(
                norm_vg,
                norm_lv,
                kind="thick",
                size=lv_size,
                raid_type=raid_type,
                stripe_size_kb=stripe_size_kb,
                mirrors=mirrors,
                pv_devices=data_pv_filter,
                filesystem=lv_fs,
                fs_label=fs_label,
                init_game_dirs=init_game_dirs,
                run_as_user=run_as_user,
                dry_run=dry_run,
                pvs=eff_pvs,
                vgs=eff_vgs,
                lvs=eff_lvs,
            )
            commands.extend(lv_res["commands"])
            if not dry_run:
                created_lvs_in_stack.append(norm_lv)
                eff_pvs = query_pvs()
                eff_vgs = query_vgs()
                eff_lvs = query_lvs()
            else:
                eff_lvs = [
                    *eff_lvs,
                    {
                        "vg_name": norm_vg,
                        "lv_name": norm_lv,
                        "dev_path": f"/dev/{norm_vg}/{norm_lv}",
                        "role": "thick",
                        "is_open": False,
                        "is_active": True,
                    },
                ]

        # Step 3: Extra spare LVs (Jellyfin, Torrents, Transcoding, etc.) BEFORE extending VG with cache SSD!
        for ex in validated_extras:
            ex_res = create_lvm_volume(
                norm_vg,
                ex["lv_name"],
                kind="thick",
                size=ex["size"],
                raid_type=ex["raid_type"],
                stripe_size_kb=ex["stripe_size_kb"],
                pv_devices=data_pv_filter,
                filesystem=ex["filesystem"],
                fs_label=ex["fs_label"],
                run_as_user=ex["chown_user"],
                dry_run=dry_run,
                pvs=eff_pvs,
                vgs=eff_vgs,
                lvs=eff_lvs,
            )
            commands.extend(ex_res["commands"])
            if not dry_run:
                created_lvs_in_stack.append(ex["lv_name"])
                eff_pvs = query_pvs()
                eff_vgs = query_vgs()
                eff_lvs = query_lvs()
            else:
                eff_lvs = [
                    *eff_lvs,
                    {
                        "vg_name": norm_vg,
                        "lv_name": ex["lv_name"],
                        "dev_path": ex_res["dev_path"],
                        "role": "thick",
                        "is_open": False,
                        "is_active": True,
                    },
                ]
            if ex["mount_point"]:
                mnt_res = mount_host_filesystem(
                    ex_res["dev_path"],
                    ex["mount_point"],
                    fstype=ex["filesystem"],
                    persist_fstab=ex["persist_fstab"],
                    chown_user=ex["chown_user"],
                    dry_run=dry_run,
                    fstab_path=fstab_path,
                )
                commands.extend(mnt_res["commands"])
                if not dry_run:
                    mounted_in_stack.append((ex["mount_point"], bool(ex["persist_fstab"])))
            created_extras_summary.append(
                {
                    "lv_name": ex["lv_name"],
                    "dev_path": ex_res["dev_path"],
                    "filesystem": ex["filesystem"],
                    "mount_point": ex["mount_point"] or None,
                }
            )

        # Step 4: Attach SSD/NVMe Cache if requested
        if validated_cache is not None:
            cache_target = norm_pool if norm_layout == "thinpool_master" else norm_lv
            cache_result = attach_lvm_cache(
                norm_vg,
                cache_target,
                validated_cache["fast_device"],
                cache_size=validated_cache["cache_size"],
                cache_lv_name=validated_cache["cache_lv_name"],
                cache_type=validated_cache["cache_type"],
                cache_mode=validated_cache["cache_mode"],
                chunk_size=validated_cache.get("chunk_size", "auto"),
                migration_threshold=validated_cache.get("migration_threshold"),
                auto_extend_vg=True,
                wipe_signatures=validated_cache["wipe_signatures"],
                dry_run=dry_run,
                disks=disk_list,
                pvs=eff_pvs,
                lvs=eff_lvs,
            )
            commands.extend(cache_result["commands"])
            if not dry_run:
                eff_pvs = query_pvs()
                eff_vgs = query_vgs()
                eff_lvs = query_lvs()
            else:
                fast_ids = nc.canonical_dev_identities(validated_cache["fast_device"])
                already_pv = any(
                    pv.get("vg_name") == norm_vg
                    and (nc.canonical_dev_identities(str(pv.get("pv_name") or "")) & fast_ids)
                    for pv in eff_pvs
                )
                if not already_pv:
                    eff_pvs = [
                        *eff_pvs,
                        {
                            "pv_name": validated_cache["fast_device"],
                            "vg_name": norm_vg,
                            "pv_free_bytes": 10**12,
                        },
                    ]

        # Step 5: Optional ext4 Steam Staging setup
        if validated_staging is not None:
            st_kind = validated_staging["source_kind"]
            st_kwargs: dict[str, Any] = {
                "source_kind": st_kind,
                "mount_point": validated_staging["mount_point"],
                "persist_fstab": validated_staging["persist_fstab"],
                "run_as_user": validated_staging["run_as_user"],
                "dry_run": dry_run,
                "env_file": env_file,
                "fstab_path": fstab_path,
                "disks": disk_list,
                "pvs": eff_pvs,
                "vgs": eff_vgs,
                "lvs": eff_lvs,
            }
            if st_kind == "vg_lv":
                st_vg = validated_staging.get("vg_name") or norm_vg
                st_pv_filter = (
                    list(validated_staging.get("pv_devices") or ())
                    or (data_pv_filter if st_vg == norm_vg else ())
                )
                st_kwargs.update(
                    vg_name=st_vg,
                    lv_name=validated_staging["lv_name"],
                    lv_size=validated_staging["lv_size"],
                    raid_type=validated_staging["raid_type"],
                    pv_devices=st_pv_filter,
                )
            elif st_kind == "partition":
                st_kwargs.update(
                    device=str(validated_staging.get("device") or ""),
                    format_ext4=bool(validated_staging.get("format_ext4", True)),
                )
            elif st_kind == "existing_mount":
                st_kwargs.update(
                    existing_path=validated_staging["mount_point"],
                )
            staging_result = setup_steam_staging_volume(**st_kwargs)
            commands.extend(staging_result["commands"])
            if not dry_run:
                if st_kind == "vg_lv" and (validated_staging.get("vg_name") or norm_vg) == norm_vg:
                    created_lvs_in_stack.append(validated_staging["lv_name"])
                if st_kind in {"vg_lv", "partition"}:
                    mounted_in_stack.append(
                        (validated_staging["mount_point"], bool(validated_staging["persist_fstab"]))
                    )
    except BaseException:
        if not dry_run:
            eff_fstab = Path(fstab_path) if fstab_path is not None else Path("/etc/fstab")
            for mp, persist_fstab in reversed(mounted_in_stack):
                nc.run_capture(["umount", mp], timeout=30)
                if persist_fstab:
                    _remove_fstab_entry(eff_fstab, mp)
            if cache_result is not None:
                cache_target = norm_pool if norm_layout == "thinpool_master" else norm_lv
                nc.run_capture(
                    ["lvconvert", "-y", "--uncache", f"{norm_vg}/{cache_target}"], timeout=120
                )
            for created_name in reversed(created_lvs_in_stack):
                nc.run_capture(["lvremove", "-y", f"{norm_vg}/{created_name}"], timeout=60)
        raise

    if save_env_paths:
        eff_env = nc.get_dotenv_path(env_file)
        if eff_env:
            commands.append(f"# Persist NAS_VG={norm_vg}, NAS_MASTER_LV={norm_lv} in {eff_env}")
            if not dry_run:
                save_storage_paths_config(
                    eff_env,
                    vg=norm_vg,
                    master_lv=norm_lv,
                    thinpool_lv=norm_pool if norm_layout == "thinpool_master" else None,
                    owner_user=run_as_user or None,
                )

    dev_path = f"/dev/{norm_vg}/{norm_lv}"
    return {
        "dry_run": dry_run,
        "vg": norm_vg,
        "use_existing_vg": use_existing_vg,
        "layout": norm_layout,
        "raid_type": raid_type,
        "pool_name": norm_pool if norm_layout == "thinpool_master" else None,
        "lv_name": norm_lv,
        "dev_path": dev_path,
        "filesystem": norm_fs,
        "cache": cache_result,
        "extra_volumes": created_extras_summary,
        "staging": staging_result,
        "commands": commands,
        "detail": (
            f"{'Dry-run preview for' if dry_run else 'Provisioned'} {raid_type.upper()} LVM "
            f"{norm_vg}/{norm_pool + ' -> ' if norm_pool else ''}{norm_lv}"
            + (f" ({norm_fs})" if norm_fs != "none" else "")
            + (f" + {len(created_extras_summary)} spare LV(s)" if created_extras_summary else "")
            + (" + SSD cache" if cache_result else "")
            + (" + ext4 staging" if staging_result else "")
            + "."
        ),
    }


def attach_lvm_cache(
    vg_name: str,
    target_lv: str,
    fast_device: str,
    *,
    cache_size: str = "100%PVS",
    cache_lv_name: str = "",
    cache_type: str = "cache",
    cache_mode: str = "writethrough",
    chunk_size: str = "auto",
    migration_threshold: str | int | None = None,
    auto_extend_vg: bool = True,
    wipe_signatures: bool = False,
    dry_run: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
    pvs: Sequence[Mapping[str, Any]] | None = None,
    lvs: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Attach an SSD/NVMe LVM cache (`dm-cache` or `dm-writecache`) to a Thin Pool
    or Thick/RAID LV inside `vg_name`, allocating the cachevol strictly on `fast_device`.
    """
    norm_vg = validate_lvm_name(vg_name, "Volume Group")
    norm_target = validate_lvm_name(target_lv, "Target LV")
    fast_dev = validate_dev_path(fast_device, "Cache SSD/NVMe device")
    norm_type = (cache_type or "cache").strip().lower()
    if norm_type not in {"cache", "writecache"}:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Invalid cache type {cache_type!r} (expected 'cache' or 'writecache').",
        )
    norm_mode = (cache_mode or "writethrough").strip().lower()
    if norm_mode not in {"writethrough", "writeback"}:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Invalid cache mode {cache_mode!r} (expected 'writethrough' or 'writeback').",
        )
    norm_mig = normalize_migration_threshold(migration_threshold) if norm_type == "cache" else None

    lv_list = list(lvs) if lvs is not None else query_lvs()
    vg_lvs = {item["lv_name"]: item for item in lv_list if item["vg_name"] == norm_vg}
    target_entry = vg_lvs.get(norm_target)
    if target_entry is None:
        raise StorageError("LV_NOT_FOUND", f"Logical Volume {norm_vg}/{norm_target} was not found.")

    if target_entry.get("role") == "thin":
        pool_hint = target_entry.get("pool_lv") or "thinpool"
        raise StorageError(
            "VALIDATION_ERROR",
            f"{norm_vg}/{norm_target} is an individual thin LV; LVM caches the thin pool instead.",
            f"Select thin pool '{norm_vg}/{pool_hint}' as the target LV to accelerate master and all clones together.",
        )
    if target_entry.get("cached"):
        raise StorageError(
            "ALREADY_CACHED",
            f"{norm_vg}/{norm_target} already has an LVM cache attached.",
            "Detach/flush the existing cache first before attaching a new one.",
        )
    if norm_type == "writecache" and target_entry.get("is_active"):
        # dm-writecache requires inactive LV during lvconvert attachment on many lvm2 versions,
        # whereas dm-cache supports online attachment to thin pools and active LVs.
        if target_entry.get("is_open"):
            raise StorageError(
                "DEVICE_BUSY",
                f"dm-writecache cannot be attached while {norm_vg}/{norm_target} is open; use dm-cache ('cache') or close active consumers first.",
            )

    eff_cache_lv = validate_lvm_name(
        cache_lv_name or f"cache_{norm_target}",
        "Cache LV name",
    )
    if eff_cache_lv in vg_lvs:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Cache LV {norm_vg}/{eff_cache_lv} already exists.",
        )

    size_args = build_lvcreate_size_args(cache_size or "100%PVS", virtual=False, label="Cache size")

    pv_list = list(pvs) if pvs is not None else query_pvs()
    matched_pv = None
    for pv in pv_list:
        if nc.canonical_dev_identities(fast_dev) & nc.canonical_dev_identities(pv["pv_name"]):
            matched_pv = pv
            break

    commands: list[str] = []
    needs_pvcreate = False
    needs_vgextend = False
    fast_pv_arg = fast_dev
    fast_child_parts: list[str] = []
    fast_dev_size_bytes: int | None = None

    if matched_pv is not None:
        fast_pv_arg = matched_pv["pv_name"]
        fast_dev_size_bytes = (
            _parse_int_safe(matched_pv.get("pv_free_bytes"))
            or _parse_int_safe(matched_pv.get("pv_size_bytes"))
        )
        pv_vg = str(matched_pv.get("vg_name") or "").strip()
        if pv_vg and pv_vg != norm_vg:
            raise StorageError(
                "DEVICE_BUSY",
                f"Cache device {fast_dev} belongs to another Volume Group ({pv_vg!r}).",
            )
        if not pv_vg:
            if not auto_extend_vg:
                raise StorageError(
                    "VALIDATION_ERROR",
                    f"PV {fast_dev} is not in Volume Group {norm_vg!r}.",
                )
            needs_vgextend = True
    else:
        if not auto_extend_vg:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Device {fast_dev} is not initialized as a PV in Volume Group {norm_vg!r}.",
            )
        disk_list = list(disks) if disks is not None else query_block_devices(pvs=pv_list)
        target_fast = verify_device_safe_for_destructive_op(fast_dev, allow_lvm_lv=False, disks=disk_list)
        fast_dev_size_bytes = _parse_int_safe((target_fast.get("info") or {}).get("size_bytes"))
        if target_fast["kind"] == "disk":
            fast_child_parts = [
                str(p.get("name") or "")
                for p in (target_fast["info"].get("partitions") or [])
                if p.get("name")
            ]
        if fast_child_parts and not wipe_signatures:
            raise StorageError(
                "DEVICE_HAS_PARTITIONS",
                f"Disk {fast_dev} contains existing partition(s) ({', '.join(fast_child_parts)}); "
                "select a partition instead or enable 'Wipe existing signatures'.",
            )
        if wipe_signatures and not shutil.which("wipefs") and not dry_run:
            raise StorageError(
                "TOOL_MISSING",
                "Required wipe utility 'wipefs' is not installed.",
                "Install util-linux or disable signature wiping.",
            )
        needs_pvcreate = True
        needs_vgextend = True

    est_cache_bytes: int | None = None
    m_pct = _EXTENT_PCT_RE.match(cache_size or "100%PVS")
    if m_pct:
        pct = int(m_pct.group(1))
        if fast_dev_size_bytes and fast_dev_size_bytes > 0:
            est_cache_bytes = int((fast_dev_size_bytes * pct) // 100)
    else:
        est_cache_bytes = _parse_size_to_bytes(cache_size or "")

    eff_chunk_size = (
        normalize_cache_chunk_size(chunk_size, cache_bytes=est_cache_bytes)
        if norm_type == "cache"
        else ""
    )

    if needs_pvcreate:
        if wipe_signatures and (shutil.which("wipefs") or dry_run):
            for cp in fast_child_parts:
                commands.append(format_cmd(["wipefs", "-a", cp]))
            commands.append(format_cmd(["wipefs", "-a", fast_dev]))
        commands.append(format_cmd(["pvcreate", "-y", fast_dev]))
    if needs_vgextend:
        commands.append(format_cmd(["vgextend", "-y", norm_vg, fast_dev]))

    create_cache_cmd = [
        "lvcreate",
        "-y",
        *size_args,
        "-n",
        eff_cache_lv,
        norm_vg,
        fast_pv_arg,
    ]
    commands.append(format_cmd(create_cache_cmd))

    if norm_type == "cache":
        convert_cmd = [
            "lvconvert",
            "-y",
            "--type",
            "cache",
            "--cachevol",
            f"{norm_vg}/{eff_cache_lv}",
            "--cachemode",
            norm_mode,
            "--chunksize",
            eff_chunk_size,
            f"{norm_vg}/{norm_target}",
        ]
    else:
        convert_cmd = [
            "lvconvert",
            "-y",
            "--type",
            "writecache",
            "--cachevol",
            f"{norm_vg}/{eff_cache_lv}",
            f"{norm_vg}/{norm_target}",
        ]
    commands.append(format_cmd(convert_cmd))

    lvchange_target = (
        f"{norm_vg}/{norm_target}_tdata"
        if target_entry.get("role") == "thin-pool"
        else f"{norm_vg}/{norm_target}"
    )
    tune_cmd: list[str] | None = None
    if norm_type == "cache" and norm_mig:
        tune_cmd = [
            "lvchange",
            "--cachesettings",
            f"migration_threshold={norm_mig}",
            lvchange_target,
        ]
        commands.append(format_cmd(tune_cmd))

    if dry_run:
        return {
            "dry_run": True,
            "vg": norm_vg,
            "target_lv": norm_target,
            "cache_lv": eff_cache_lv,
            "fast_device": fast_pv_arg,
            "cache_type": norm_type,
            "cache_mode": norm_mode if norm_type == "cache" else "writeback",
            "chunk_size": eff_chunk_size or None,
            "migration_threshold": norm_mig,
            "commands": commands,
            "detail": (
                f"Dry-run preview to attach {norm_type} ({eff_cache_lv} on {fast_pv_arg}"
                + (f", chunksize {eff_chunk_size}" if eff_chunk_size else "")
                + (f", migration_threshold={norm_mig}" if norm_mig else "")
                + f") to {norm_vg}/{norm_target}."
            ),
        }

    _require_tool("lvcreate", "lvm2")
    _require_tool("lvconvert", "lvm2")
    if norm_type == "cache" and not shutil.which("cache_check"):
        raise StorageError(
            "TOOL_MISSING",
            "LVM cache metadata tool 'cache_check' is missing. Install package 'thin-provisioning-tools'.",
        )

    if needs_pvcreate:
        if wipe_signatures:
            if not shutil.which("wipefs"):
                raise StorageError("TOOL_MISSING", "Required wipe utility 'wipefs' is not installed.")
            for cp in fast_child_parts:
                nc.run_capture(["wipefs", "-a", cp], timeout=30)
            _run_checked(["wipefs", "-a", fast_dev], error_code="WIPEFS_FAILED")
        _run_checked(["pvcreate", "-y", fast_dev], error_code="PVCREATE_FAILED")
    if needs_vgextend:
        _run_checked(["vgextend", "-y", norm_vg, fast_dev], error_code="VGEXTEND_FAILED")

    _run_checked(create_cache_cmd, timeout=120, error_code="LVCREATE_FAILED")
    deactivated_for_writecache = False
    cache_attached = False
    try:
        if norm_type == "writecache" and target_entry.get("is_active"):
            _run_checked(["lvchange", "-an", f"{norm_vg}/{norm_target}"], timeout=60, error_code="LVCHANGE_FAILED")
            deactivated_for_writecache = True
        try:
            _run_checked(convert_cmd, timeout=180, error_code="LVCONVERT_CACHE_FAILED")
            cache_attached = True
        except StorageError as primary_err:
            if target_entry.get("role") != "thin-pool":
                raise
            # Compatibility fallback across lvm2 releases for thin-pool caching:
            # 1) attach cachevol directly to `<vg>/<pool>_tdata`;
            # 2) fall back to classic `--type cache-pool` -> `--cachepool` for older kernels/lvm2,
            #    keeping `_cmeta` strictly on `fast_pv_arg` so metadata never spills onto HDDs.
            tdata_target = f"{norm_vg}/{norm_target}_tdata"
            if norm_type == "cache":
                fallback_tdata = [
                    "lvconvert",
                    "-y",
                    "--type",
                    "cache",
                    "--cachevol",
                    f"{norm_vg}/{eff_cache_lv}",
                    "--cachemode",
                    norm_mode,
                    "--chunksize",
                    eff_chunk_size,
                    tdata_target,
                ]
            else:
                fallback_tdata = [
                    "lvconvert",
                    "-y",
                    "--type",
                    "writecache",
                    "--cachevol",
                    f"{norm_vg}/{eff_cache_lv}",
                    tdata_target,
                ]
            try:
                _run_checked(fallback_tdata, timeout=180, error_code="LVCONVERT_CACHE_FAILED")
                cache_attached = True
            except StorageError:
                if norm_type != "cache":
                    raise primary_err
                # Reserve 64M on fast_pv_arg when cache_size filled 100%PVS so _cmeta fits on the SSD
                if m_pct and int(m_pct.group(1)) >= 99:
                    nc.run_capture(["lvreduce", "-y", "-L", "-64M", f"{norm_vg}/{eff_cache_lv}"], timeout=60)
                _run_checked(
                    [
                        "lvconvert",
                        "-y",
                        "--type",
                        "cache-pool",
                        "--cachemode",
                        norm_mode,
                        "--chunksize",
                        eff_chunk_size,
                        f"{norm_vg}/{eff_cache_lv}",
                        fast_pv_arg,
                    ],
                    timeout=180,
                    error_code="LVCONVERT_CACHE_FAILED",
                )
                _run_checked(
                    [
                        "lvconvert",
                        "-y",
                        "--type",
                        "cache",
                        "--cachepool",
                        f"{norm_vg}/{eff_cache_lv}",
                        f"{norm_vg}/{norm_target}",
                    ],
                    timeout=180,
                    error_code="LVCONVERT_CACHE_FAILED",
                )
                cache_attached = True
        if deactivated_for_writecache:
            _run_checked(["lvchange", "-ay", f"{norm_vg}/{norm_target}"], timeout=60, error_code="LVCHANGE_FAILED")
            deactivated_for_writecache = False
        if tune_cmd is not None:
            _run_checked(tune_cmd, timeout=60, error_code="LVCHANGE_FAILED")
    except BaseException:
        if deactivated_for_writecache:
            nc.run_capture(["lvchange", "-ay", f"{norm_vg}/{norm_target}"], timeout=60)
        if cache_attached:
            nc.run_capture(
                ["lvconvert", "-y", "--uncache", f"{norm_vg}/{norm_target}"], timeout=120
            )
        nc.run_capture(["lvremove", "-y", f"{norm_vg}/{eff_cache_lv}"], timeout=30)
        raise
    nc.udev_settle()

    return {
        "dry_run": False,
        "vg": norm_vg,
        "target_lv": norm_target,
        "cache_lv": eff_cache_lv,
        "fast_device": fast_pv_arg,
        "cache_type": norm_type,
        "cache_mode": norm_mode if norm_type == "cache" else "writeback",
        "chunk_size": eff_chunk_size or None,
        "migration_threshold": norm_mig,
        "commands": commands,
        "detail": (
            f"Attached {norm_type} ({norm_mode if norm_type == 'cache' else 'writeback'}"
            + (f", chunksize {eff_chunk_size}" if eff_chunk_size else "")
            + (f", migration_threshold={norm_mig}" if norm_mig else "")
            + f") using {fast_pv_arg} to {norm_vg}/{norm_target}."
        ),
    }


def tune_lvm_cache(
    vg_name: str,
    target_lv: str,
    *,
    cache_mode: str | None = None,
    migration_threshold: str | int | None = None,
    dry_run: bool = False,
    lvs: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Tune live `dm-cache` parameters (`--cachemode` and/or `migration_threshold`)
    via `lvchange`, automatically targeting `<pool>_tdata` for cached thin pools.
    """
    norm_vg = validate_lvm_name(vg_name, "Volume Group")
    norm_target = validate_lvm_name(target_lv, "Target LV")

    norm_mode: str | None = None
    if cache_mode is not None and str(cache_mode).strip():
        norm_mode = str(cache_mode).strip().lower()
        if norm_mode not in {"writethrough", "writeback", "passthrough"}:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Invalid cache mode {cache_mode!r} (expected 'writethrough', 'writeback', or 'passthrough').",
            )
    norm_mig = normalize_migration_threshold(migration_threshold)
    if norm_mode is None and norm_mig is None:
        raise StorageError(
            "VALIDATION_ERROR",
            "Specify at least one cache setting to change (cache_mode or migration_threshold).",
        )

    lv_list = list(lvs) if lvs is not None else query_lvs()
    target_entry = next(
        (item for item in lv_list if item["vg_name"] == norm_vg and item["lv_name"] == norm_target),
        None,
    )
    if target_entry is None:
        raise StorageError("LV_NOT_FOUND", f"Logical Volume {norm_vg}/{norm_target} was not found.")
    if not target_entry.get("cached"):
        raise StorageError("NOT_CACHED", f"Logical Volume {norm_vg}/{norm_target} does not have a cache attached.")

    cinfo = target_entry.get("cache") if isinstance(target_entry.get("cache"), Mapping) else {}
    if str(cinfo.get("type") or "cache") == "writecache":
        raise StorageError(
            "VALIDATION_ERROR",
            f"{norm_vg}/{norm_target} uses dm-writecache; cache mode and migration_threshold tuning only apply to dm-cache.",
        )

    dirty_blocks = _parse_int_safe(cinfo.get("dirty_blocks")) or 0
    if norm_mode == "passthrough" and dirty_blocks > 0:
        raise StorageError(
            "CACHE_DIRTY",
            f"Cannot switch {norm_vg}/{norm_target} directly to passthrough while {dirty_blocks} dirty cache blocks remain.",
            "Switch to 'writethrough' first and wait for dirty blocks to reach 0 before enabling passthrough.",
        )

    lvchange_target = (
        f"{norm_vg}/{norm_target}_tdata"
        if target_entry.get("role") == "thin-pool"
        else f"{norm_vg}/{norm_target}"
    )

    cmd_list: list[list[str]] = []
    if norm_mode is not None:
        cmd_list.append(["lvchange", "--cachemode", norm_mode, lvchange_target])
    if norm_mig is not None:
        cmd_list.append(["lvchange", "--cachesettings", f"migration_threshold={norm_mig}", lvchange_target])
    commands = [format_cmd(c) for c in cmd_list]

    changes_desc: list[str] = []
    if norm_mode is not None:
        changes_desc.append(f"mode={norm_mode}")
    if norm_mig is not None:
        changes_desc.append(f"migration_threshold={norm_mig}")
    summary = ", ".join(changes_desc)

    if dry_run:
        return {
            "dry_run": True,
            "vg": norm_vg,
            "target_lv": norm_target,
            "lvchange_target": lvchange_target,
            "cache_mode": norm_mode,
            "migration_threshold": norm_mig,
            "commands": commands,
            "detail": f"Dry-run preview to tune dm-cache on {lvchange_target} ({summary}).",
        }

    _require_tool("lvchange", "lvm2")
    for cmd in cmd_list:
        _run_checked(cmd, timeout=120, error_code="LVCHANGE_FAILED")

    return {
        "dry_run": False,
        "vg": norm_vg,
        "target_lv": norm_target,
        "lvchange_target": lvchange_target,
        "cache_mode": norm_mode,
        "migration_threshold": norm_mig,
        "commands": commands,
        "detail": f"Updated dm-cache settings on {lvchange_target} ({summary}).",
    }


def detach_lvm_cache(
    vg_name: str,
    target_lv: str,
    *,
    dry_run: bool = False,
    lvs: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Flush dirty blocks and remove the LVM cache from `vg_name/target_lv`."""
    norm_vg = validate_lvm_name(vg_name, "Volume Group")
    norm_target = validate_lvm_name(target_lv, "Target LV")

    lv_list = list(lvs) if lvs is not None else query_lvs()
    target_entry = next(
        (item for item in lv_list if item["vg_name"] == norm_vg and item["lv_name"] == norm_target),
        None,
    )
    if target_entry is None:
        raise StorageError("LV_NOT_FOUND", f"Logical Volume {norm_vg}/{norm_target} was not found.")
    if not target_entry.get("cached"):
        raise StorageError("NOT_CACHED", f"Logical Volume {norm_vg}/{norm_target} does not have a cache attached.")

    # When a thin pool is cached, `lvconvert --uncache <vg>/<thinpool>` (or `<vg>/<thinpool>_tdata` on older lvm2)
    # flushes and detaches the cachevol cleanly. `lvm2 >= 2.03` accepts `<vg>/<thinpool>` directly.
    cmd = ["lvconvert", "-y", "--uncache", f"{norm_vg}/{norm_target}"]
    commands = [format_cmd(cmd)]
    if dry_run:
        return {
            "dry_run": True,
            "vg": norm_vg,
            "target_lv": norm_target,
            "commands": commands,
            "detail": f"Dry-run preview to flush and detach cache from {norm_vg}/{norm_target}.",
        }

    _require_tool("lvconvert", "lvm2")
    res = nc.run_capture(cmd, timeout=600)
    if res.returncode != 0 and target_entry.get("role") == "thin-pool":
        # Fallback for older lvm2 versions requiring explicit `_tdata` subvolume name
        fallback_cmd = ["lvconvert", "-y", "--uncache", f"{norm_vg}/{norm_target}_tdata"]
        res_fb = nc.run_capture(fallback_cmd, timeout=600)
        if res_fb.returncode == 0:
            commands = [format_cmd(fallback_cmd)]
        else:
            detail = (res.stderr or res.stdout or res_fb.stderr or res_fb.stdout).strip()
            raise StorageError("LVCONVERT_UNCACHE_FAILED", f"Failed to detach cache: {detail}")
    elif res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise StorageError("LVCONVERT_UNCACHE_FAILED", f"Failed to detach cache: {detail}")

    nc.udev_settle()
    return {
        "dry_run": False,
        "vg": norm_vg,
        "target_lv": norm_target,
        "commands": commands,
        "detail": f"Flushed and detached LVM cache from {norm_vg}/{norm_target}.",
    }


# ---------------------------------------------------------------------------
# Software MD RAID (`mdadm`) & Partition Table Deletion
# ---------------------------------------------------------------------------


def _atomic_write_text(path: Path, text: str, default_mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = default_mode
    if path.is_file():
        try:
            mode = os.stat(path).st_mode & 0o777
        except OSError:
            mode = default_mode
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
            fp.write(text)
            fp.flush()
            os.fsync(fp.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _validate_md_array_target(
    raw: str,
    existing_mds: Sequence[Mapping[str, Any]],
) -> tuple[str, str, str]:
    """Validate and normalize an MD array target name into `(md_dev, kname, md_name_flag)`."""
    cleaned = (raw or "").strip()
    if not cleaned:
        raise StorageError("VALIDATION_ERROR", "MD RAID array name is required (e.g. md0 or games_raid).")
    if any(ch in cleaned for ch in ("\n", "\r", "\x00", " ", "\t", '"', "'")) or ".." in Path(cleaned).parts:
        raise StorageError("VALIDATION_ERROR", f"Invalid MD RAID array name: {raw!r}.")

    if cleaned.startswith("/dev/md/"):
        short = cleaned[len("/dev/md/"):]
    elif cleaned.startswith("/dev/"):
        short = cleaned[len("/dev/"):]
    else:
        short = cleaned
    if "/" in short or not _MD_NAME_RE.match(short):
        raise StorageError(
            "VALIDATION_ERROR",
            f"Invalid MD RAID array name {raw!r}.",
            "Use e.g. 'md0', '/dev/md0', or an alphanumeric name like 'games_raid'.",
        )

    if _MD_KNAME_RE.match(short):
        md_dev = f"/dev/{short}"
        md_name_flag = ""
    else:
        md_dev = f"/dev/md/{short}"
        md_name_flag = short

    target_ids = nc.canonical_dev_identities(md_dev) | nc.canonical_dev_identities(f"/dev/md/{short}")
    for md in existing_mds:
        if target_ids & _md_identities(md):
            raise StorageError(
                "VALIDATION_ERROR",
                f"MD RAID array {md_dev} already exists ({md.get('name')}).",
            )
    return md_dev, short, md_name_flag


def _upsert_mdadm_conf_entry(
    conf_path: Path,
    array_line: str,
    md_dev: str,
    uuid: str = "",
) -> None:
    norm_line = (array_line or "").strip()
    if not norm_line:
        return
    existing = conf_path.read_text(encoding="utf-8", errors="replace").splitlines() if conf_path.is_file() else []
    dev_variants = {md_dev, os.path.normpath(md_dev)}
    out: list[str] = []
    replaced = False
    for raw in existing:
        stripped = raw.strip()
        if stripped.startswith("ARRAY "):
            cols = stripped.split()
            line_dev = cols[1] if len(cols) >= 2 else ""
            uuid_match = bool(uuid and f"UUID={uuid}" in stripped)
            dev_match = line_dev in dev_variants
            if uuid_match or dev_match:
                if not replaced:
                    out.append(norm_line)
                    replaced = True
                continue
        out.append(raw.rstrip("\r"))
    if not replaced:
        out.append(norm_line)
    _atomic_write_text(conf_path, "\n".join(out) + "\n", default_mode=0o644)


def _remove_mdadm_conf_entry(
    conf_path: Path,
    md_dev: str,
    *,
    alias_paths: Sequence[str] = (),
    uuid: str = "",
) -> bool:
    if not conf_path.is_file():
        return False
    existing = conf_path.read_text(encoding="utf-8", errors="replace").splitlines()
    dev_variants = {md_dev, *(alias_paths or ()), os.path.normpath(md_dev)}
    out: list[str] = []
    removed = False
    for raw in existing:
        stripped = raw.strip()
        if stripped.startswith("ARRAY "):
            cols = stripped.split()
            line_dev = cols[1] if len(cols) >= 2 else ""
            uuid_match = bool(uuid and f"UUID={uuid}" in stripped)
            dev_match = line_dev in dev_variants
            if uuid_match or dev_match:
                removed = True
                continue
        out.append(raw.rstrip("\r"))
    if not removed:
        return False
    _atomic_write_text(conf_path, ("\n".join(out) + "\n") if out else "", default_mode=0o644)
    return True


def _resolve_md_entry(
    md_device: str,
    md_arrays: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    cleaned = validate_dev_path(md_device, "MD RAID device")
    target_ids = nc.canonical_dev_identities(cleaned)
    for md in md_arrays:
        if target_ids & _md_identities(md):
            return dict(md)
    raise StorageError("MD_NOT_FOUND", f"MD RAID array {cleaned} was not found.")


def create_md_array(
    array_name: str,
    devices: Sequence[str],
    *,
    raid_level: str = "raid5",
    spare_devices: Sequence[str] = (),
    chunk_kb: int | None = None,
    metadata: str = "1.2",
    wipe_signatures: bool = False,
    persist_mdadm_conf: bool = True,
    lvm_layout: str = "none",
    lvm_vg_name: str = "",
    pool_name: str = "thinpool_game",
    pool_size: str = "90%FREE",
    meta_size: str = "1G",
    lv_name: str = "lv_game_master",
    lv_size: str = "2T",
    filesystem: str = "gpt-ntfs",
    fs_label: str = "Games",
    init_game_dirs: bool = True,
    run_as_user: str = "",
    save_env_paths: bool = False,
    env_file: Path | None = None,
    fstab_path: Path = Path("/etc/fstab"),
    mdadm_conf_path: Path = DEFAULT_MDADM_CONF,
    dry_run: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
    pvs: Sequence[Mapping[str, Any]] | None = None,
    vgs: Sequence[Mapping[str, Any]] | None = None,
    lvs: Sequence[Mapping[str, Any]] | None = None,
    md_arrays: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Create a software `mdadm` RAID array from physical disks, unused partitions, and/or
    existing idle MD arrays (nested RAID), with optional upper LVM PV/VG/Thin Pool layering.
    """
    norm_level = (raid_level or "raid5").strip().lower()
    if norm_level not in SUPPORTED_MD_RAID_LEVELS:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Unsupported mdadm RAID level {raid_level!r}. Valid: {', '.join(SUPPORTED_MD_RAID_LEVELS)}.",
        )
    norm_meta = (metadata or "1.2").strip()
    if norm_meta not in {"1.2", "1.1", "1.0", "0.90"}:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Unsupported mdadm superblock metadata {metadata!r} (expected '1.2', '1.1', '1.0', or '0.90').",
        )
    if chunk_kb is not None:
        if chunk_kb < 4 or chunk_kb > 4096 or (chunk_kb & (chunk_kb - 1)) != 0:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Chunk size must be a power of 2 between 4 and 4096 KiB (got {chunk_kb}).",
            )

    norm_upper = (lvm_layout or "none").strip().lower()
    if norm_upper not in {"none", "pv_only", "vg_only", "thinpool_master", "direct_lv"}:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Unsupported upper LVM layout {lvm_layout!r}.",
        )
    if norm_upper in {"vg_only", "thinpool_master", "direct_lv"} and not (lvm_vg_name or "").strip():
        raise StorageError(
            "VALIDATION_ERROR",
            f"Upper LVM layout {norm_upper!r} requires a Volume Group name.",
        )

    cleaned_active: list[str] = []
    seen_all: set[str] = set()
    for raw in devices:
        d = validate_dev_path(raw)
        if d not in seen_all:
            seen_all.add(d)
            cleaned_active.append(d)
    cleaned_spares: list[str] = []
    for raw in spare_devices or ():
        d = validate_dev_path(raw)
        if d not in seen_all:
            seen_all.add(d)
            cleaned_spares.append(d)

    min_devs = int(SUPPORTED_MD_RAID_LEVELS[norm_level]["min_devices"])
    if len(cleaned_active) < min_devs:
        raise StorageError(
            "VALIDATION_ERROR",
            f"mdadm {norm_level.upper()} requires at least {min_devs} active device(s) ({len(cleaned_active)} selected).",
        )
    if cleaned_spares and norm_level == "raid0":
        raise StorageError(
            "VALIDATION_ERROR",
            "RAID 0 does not support spare devices.",
        )

    pv_list = list(pvs) if pvs is not None else query_pvs()
    vg_list = list(vgs) if vgs is not None else query_vgs()
    lv_list = list(lvs) if lvs is not None else query_lvs()
    disk_list = list(disks) if disks is not None else query_block_devices(pvs=pv_list)
    md_list = (
        list(md_arrays)
        if md_arrays is not None
        else query_md_arrays(pvs=pv_list, disks=disk_list)
    )

    md_dev, md_kname, md_name_flag = _validate_md_array_target(array_name, md_list)

    all_selected = [*cleaned_active, *cleaned_spares]
    resolved_targets: list[dict[str, Any]] = []
    has_nested = False
    for dev in all_selected:
        t = verify_device_safe_for_destructive_op(
            dev,
            allow_lvm_lv=False,
            allow_md_array=True,
            disks=disk_list,
            md_arrays=md_list,
        )
        if t["kind"] == "md":
            has_nested = True
        child_parts = [
            str(p["name"])
            for p in (t["info"].get("partitions") or [])
            if t["kind"] == "disk" and p.get("name")
        ]
        if t["kind"] == "disk" and child_parts and not wipe_signatures:
            raise StorageError(
                "DEVICE_HAS_PARTITIONS",
                f"Disk {dev} has existing partition(s) ({', '.join(child_parts)}); enable 'Wipe existing signatures' before mdadm --create, or select a specific partition.",
            )
        t["child_parts"] = child_parts
        resolved_targets.append(t)

    _validate_no_overlapping_devices(all_selected, disk_list, md_list)

    commands: list[str] = []
    if wipe_signatures:
        for t in resolved_targets:
            for cp in t["child_parts"]:
                commands.append(format_cmd(["wipefs", "-a", cp]))
            commands.append(format_cmd(["mdadm", "--zero-superblock", t["device"]]))
            commands.append(format_cmd(["wipefs", "-a", t["device"]]))
            if t["kind"] == "disk" and t["child_parts"] and (shutil.which("partprobe") or dry_run):
                commands.append(format_cmd(["partprobe", t["device"]]))

    md_cmd = [
        "mdadm",
        "--create",
        md_dev,
        f"--level={norm_level}",
        f"--raid-devices={len(cleaned_active)}",
    ]
    if cleaned_spares:
        md_cmd.append(f"--spare-devices={len(cleaned_spares)}")
    md_cmd.extend([f"--metadata={norm_meta}"])
    if chunk_kb is not None and norm_level != "raid1":
        md_cmd.append(f"--chunk={chunk_kb}")
    if md_name_flag:
        md_cmd.append(f"--name={md_name_flag}")
    md_cmd.extend(["--run", "--force", *all_selected])
    commands.append(format_cmd(md_cmd))

    if persist_mdadm_conf:
        commands.append(
            f"# Persist {format_cmd(['mdadm', '--detail', '--brief', md_dev])} in {mdadm_conf_path}"
        )

    # Preview/prepare upper LVM layer on top of the new MD array
    synthetic_md = {
        "name": md_dev,
        "kname": md_kname,
        "array_name": md_kname,
        "alias_paths": [f"/dev/md/{md_kname}"] if not _MD_KNAME_RE.match(md_kname) else [],
        "raid_level": norm_level,
        "state": "active",
        "size_bytes": 10**12,
        "members": [{"device": d, "state": "active"} for d in cleaned_active],
        "protected": False,
        "in_use": False,
        "reasons": [],
        "partitions": [],
    }
    if norm_upper == "pv_only":
        commands.append(format_cmd(["pvcreate", "-y", md_dev]))
    elif norm_upper == "vg_only":
        vg_pre = manage_volume_group(
            lvm_vg_name,
            [md_dev],
            action="create",
            wipe_signatures=False,
            dry_run=True,
            disks=disk_list,
            pvs=pv_list,
            vgs=vg_list,
            md_arrays=[*md_list, synthetic_md],
        )
        commands.extend(vg_pre["commands"])
    elif norm_upper in {"thinpool_master", "direct_lv"}:
        stack_pre = setup_raid_lvm_stack(
            lvm_vg_name,
            use_existing_vg=False,
            devices=[md_dev],
            wipe_signatures=False,
            raid_type="linear",
            layout=norm_upper,
            pool_name=pool_name,
            pool_size=pool_size,
            meta_size=meta_size,
            lv_name=lv_name,
            lv_size=lv_size,
            filesystem=filesystem,
            fs_label=fs_label,
            init_game_dirs=init_game_dirs,
            run_as_user=run_as_user,
            save_env_paths=save_env_paths,
            env_file=env_file,
            fstab_path=fstab_path,
            dry_run=True,
            disks=disk_list,
            pvs=pv_list,
            vgs=vg_list,
            lvs=lv_list,
            md_arrays=[*md_list, synthetic_md],
        )
        commands.extend(stack_pre["commands"])

    if dry_run:
        return {
            "dry_run": True,
            "md_device": md_dev,
            "raid_level": norm_level,
            "devices": cleaned_active,
            "spare_devices": cleaned_spares,
            "nested": has_nested,
            "lvm_layout": norm_upper,
            "vg": lvm_vg_name if norm_upper in {"vg_only", "thinpool_master", "direct_lv"} else "",
            "commands": commands,
            "detail": (
                f"Dry-run preview to create mdadm {norm_level.upper()} {md_dev} "
                f"across {len(cleaned_active)} device(s)"
                + (" (nested RAID)" if has_nested else "")
                + (f" + LVM {norm_upper} ({lvm_vg_name})" if norm_upper not in {"none", "pv_only"} else "")
                + "."
            ),
        }

    _require_tool("mdadm", "mdadm")
    if wipe_signatures and any(t["child_parts"] for t in resolved_targets):
        _require_tool("wipefs", "util-linux")

    if wipe_signatures:
        for t in resolved_targets:
            for cp in t["child_parts"]:
                nc.run_capture(["wipefs", "-a", cp], timeout=30)
            nc.run_capture(["mdadm", "--zero-superblock", t["device"]], timeout=30)
            if shutil.which("wipefs"):
                _run_checked(["wipefs", "-a", t["device"]], error_code="WIPEFS_FAILED")
            if t["kind"] == "disk" and t["child_parts"] and shutil.which("partprobe"):
                nc.run_capture(["partprobe", t["device"]], timeout=30)
        nc.udev_settle()

    _run_checked(md_cmd, timeout=180, error_code="MDADM_CREATE_FAILED")
    nc.udev_settle()

    md_uuid = ""
    upper_result: dict[str, Any] | None = None
    try:
        if persist_mdadm_conf:
            brief_res = nc.run_capture(["mdadm", "--detail", "--brief", md_dev], timeout=15)
            if brief_res.returncode == 0 and brief_res.stdout.strip():
                first_line = next(
                    (ln.strip() for ln in brief_res.stdout.splitlines() if ln.strip().startswith("ARRAY ")),
                    "",
                )
                um = re.search(r"UUID=(\S+)", first_line)
                if um:
                    md_uuid = um.group(1)
                if first_line:
                    _upsert_mdadm_conf_entry(mdadm_conf_path, first_line, md_dev, uuid=md_uuid)
        if norm_upper == "pv_only":
            _require_tool("pvcreate", "lvm2")
            _run_checked(["pvcreate", "-y", md_dev], error_code="PVCREATE_FAILED")
        elif norm_upper == "vg_only":
            fresh_mds = query_md_arrays(pvs=query_pvs(), disks=disk_list)
            upper_result = manage_volume_group(
                lvm_vg_name,
                [md_dev],
                action="create",
                wipe_signatures=False,
                dry_run=False,
                disks=disk_list,
                md_arrays=fresh_mds or [synthetic_md],
            )
        elif norm_upper in {"thinpool_master", "direct_lv"}:
            fresh_mds = query_md_arrays(pvs=query_pvs(), disks=disk_list)
            upper_result = setup_raid_lvm_stack(
                lvm_vg_name,
                use_existing_vg=False,
                devices=[md_dev],
                wipe_signatures=False,
                raid_type="linear",
                layout=norm_upper,
                pool_name=pool_name,
                pool_size=pool_size,
                meta_size=meta_size,
                lv_name=lv_name,
                lv_size=lv_size,
                filesystem=filesystem,
                fs_label=fs_label,
                init_game_dirs=init_game_dirs,
                run_as_user=run_as_user,
                save_env_paths=save_env_paths,
                env_file=env_file,
                fstab_path=fstab_path,
                dry_run=False,
                disks=disk_list,
                md_arrays=fresh_mds or [synthetic_md],
            )
    except BaseException:
        # Roll back the newly created MD array if upper LVM provisioning fails before use.
        # Never zero superblocks of pre-existing nested MD arrays used as members.
        nc.run_capture(["mdadm", "--stop", md_dev], timeout=30)
        for t in resolved_targets:
            if t.get("kind") == "md":
                continue
            mem = str(t.get("device") or "")
            if mem:
                nc.run_capture(["mdadm", "--zero-superblock", mem], timeout=30)
        if persist_mdadm_conf:
            _remove_mdadm_conf_entry(mdadm_conf_path, md_dev, uuid=md_uuid)
        nc.udev_settle()
        raise

    return {
        "dry_run": False,
        "md_device": md_dev,
        "raid_level": norm_level,
        "devices": cleaned_active,
        "spare_devices": cleaned_spares,
        "nested": has_nested,
        "lvm_layout": norm_upper,
        "vg": lvm_vg_name if norm_upper in {"vg_only", "thinpool_master", "direct_lv"} else "",
        "upper": upper_result,
        "commands": commands,
        "detail": (
            f"Created mdadm {norm_level.upper()} {md_dev} from {len(cleaned_active)} device(s)"
            + (" (nested RAID)" if has_nested else "")
            + (f" and configured LVM {norm_upper} in VG {lvm_vg_name}" if upper_result else "")
            + "."
        ),
    }


def manage_md_array(
    md_device: str,
    *,
    action: str,
    member_device: str = "",
    raid_devices: int | None = None,
    wipe_signatures: bool = False,
    mdadm_conf_path: Path = DEFAULT_MDADM_CONF,
    dry_run: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
    md_arrays: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Edit an active `mdadm` array: add disk/spare, fail/remove member, grow, or scrub/check."""
    norm_action = (action or "").strip().lower()
    valid_actions = {"add_device", "fail_member", "remove_member", "grow", "scrub"}
    if norm_action not in valid_actions:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Unsupported MD manage action {action!r}. Valid: {', '.join(sorted(valid_actions))}.",
        )

    disk_list = list(disks) if disks is not None else query_block_devices()
    md_list = list(md_arrays) if md_arrays is not None else query_md_arrays(disks=disk_list)
    md_entry = _resolve_md_entry(md_device, md_list)
    md_dev = md_entry["name"]
    kname = str(md_entry.get("kname") or Path(md_dev).name)
    level = str(md_entry.get("raid_level") or "").lower()

    if md_entry.get("protected") and norm_action in {"fail_member", "remove_member", "grow"}:
        raise StorageError(
            "PROTECTED_DEVICE",
            f"Refusing {norm_action} on protected OS/system MD RAID array {md_dev}.",
        )

    commands: list[str] = []
    if norm_action == "add_device":
        if level == "raid0":
            raise StorageError("VALIDATION_ERROR", "Cannot hot-add spares directly to RAID 0.")
        mem_dev = validate_dev_path(member_device, "New member/spare device")
        t = verify_device_safe_for_destructive_op(
            mem_dev,
            allow_lvm_lv=False,
            allow_md_array=True,
            disks=disk_list,
            md_arrays=md_list,
        )
        child_parts = [
            str(p["name"])
            for p in (t["info"].get("partitions") or [])
            if t["kind"] == "disk" and p.get("name")
        ]
        if t["kind"] == "disk" and child_parts and not wipe_signatures:
            raise StorageError(
                "DEVICE_HAS_PARTITIONS",
                f"Disk {mem_dev} has partition(s) ({', '.join(child_parts)}); enable 'Wipe existing signatures' or pick a partition.",
            )
        _validate_no_overlapping_devices([md_dev, mem_dev], disk_list, md_list)
        if wipe_signatures:
            for cp in child_parts:
                commands.append(format_cmd(["wipefs", "-a", cp]))
            commands.append(format_cmd(["wipefs", "-a", mem_dev]))
        add_cmd = ["mdadm", "--manage", md_dev, "--add", mem_dev]
        commands.append(format_cmd(add_cmd))
        if not dry_run:
            _require_tool("mdadm", "mdadm")
            if wipe_signatures and shutil.which("wipefs"):
                for cp in child_parts:
                    nc.run_capture(["wipefs", "-a", cp], timeout=30)
                _run_checked(["wipefs", "-a", mem_dev], error_code="WIPEFS_FAILED")
                if t["kind"] == "disk" and child_parts and shutil.which("partprobe"):
                    nc.run_capture(["partprobe", mem_dev], timeout=30)
                nc.udev_settle()
            _run_checked(add_cmd, error_code="MDADM_MANAGE_FAILED")
        return {
            "dry_run": dry_run,
            "md_device": md_dev,
            "action": norm_action,
            "member_device": mem_dev,
            "commands": commands,
            "detail": f"{'Dry-run preview to add' if dry_run else 'Added'} {mem_dev} to {md_dev}.",
        }

    if norm_action == "fail_member":
        if level == "raid0":
            raise StorageError("VALIDATION_ERROR", "RAID 0 arrays have no redundancy; stop/delete array instead of failing a member.")
        mem_dev = validate_dev_path(member_device, "Member device")
        mem_ids = nc.canonical_dev_identities(mem_dev)
        matched_m = next(
            (m for m in md_entry.get("members") or [] if mem_ids & nc.canonical_dev_identities(str(m.get("device") or ""))),
            None,
        )
        if matched_m is None:
            raise StorageError("VALIDATION_ERROR", f"{mem_dev} is not a member of {md_dev}.")
        fail_cmd = ["mdadm", "--manage", md_dev, "--fail", matched_m["device"]]
        commands.append(format_cmd(fail_cmd))
        if not dry_run:
            _require_tool("mdadm", "mdadm")
            _run_checked(fail_cmd, error_code="MDADM_MANAGE_FAILED")
        return {
            "dry_run": dry_run,
            "md_device": md_dev,
            "action": norm_action,
            "member_device": matched_m["device"],
            "commands": commands,
            "detail": f"{'Dry-run preview to mark' if dry_run else 'Marked'} {matched_m['device']} faulty in {md_dev}.",
        }

    if norm_action == "remove_member":
        mem_dev = validate_dev_path(member_device, "Member device")
        mem_ids = nc.canonical_dev_identities(mem_dev)
        matched_m = next(
            (m for m in md_entry.get("members") or [] if mem_ids & nc.canonical_dev_identities(str(m.get("device") or ""))),
            None,
        )
        if matched_m is None:
            raise StorageError("VALIDATION_ERROR", f"{mem_dev} is not a member of {md_dev}.")
        if not matched_m.get("is_spare") and not matched_m.get("is_faulty"):
            raise StorageError(
                "DEVICE_BUSY",
                f"Member {matched_m['device']} is still active in {md_dev}; fail it first before removing.",
            )
        rm_cmd = ["mdadm", "--manage", md_dev, "--remove", matched_m["device"]]
        zero_cmd = ["mdadm", "--zero-superblock", matched_m["device"]]
        commands.append(format_cmd(rm_cmd))
        commands.append(format_cmd(zero_cmd))
        if not dry_run:
            _require_tool("mdadm", "mdadm")
            _run_checked(rm_cmd, error_code="MDADM_MANAGE_FAILED")
            nc.run_capture(zero_cmd, timeout=30)
            nc.udev_settle()
        return {
            "dry_run": dry_run,
            "md_device": md_dev,
            "action": norm_action,
            "member_device": matched_m["device"],
            "commands": commands,
            "detail": f"{'Dry-run preview to remove' if dry_run else 'Removed'} {matched_m['device']} from {md_dev}.",
        }

    if norm_action == "grow":
        if level not in {"raid1", "raid5", "raid6", "raid10"}:
            raise StorageError("VALIDATION_ERROR", f"Growing device count is not supported for {level or 'this array'} via UI.")
        cur_count = int(md_entry.get("raid_devices") or md_entry.get("active_devices") or len(md_entry.get("members") or []))
        if raid_devices is None or int(raid_devices) <= cur_count:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Target --raid-devices must be greater than current count ({cur_count}).",
            )
        avail_total = len(md_entry.get("members") or [])
        if int(raid_devices) > avail_total:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Add spare member(s) first: {md_dev} currently has {avail_total} total device(s), cannot grow to {raid_devices}.",
            )
        grow_cmd = ["mdadm", "--grow", md_dev, f"--raid-devices={int(raid_devices)}"]
        commands.append(format_cmd(grow_cmd))
        if not dry_run:
            _require_tool("mdadm", "mdadm")
            _run_checked(grow_cmd, timeout=180, error_code="MDADM_GROW_FAILED")
            brief_res = nc.run_capture(["mdadm", "--detail", "--brief", md_dev], timeout=15)
            if brief_res.returncode == 0 and brief_res.stdout.strip() and mdadm_conf_path.parent.is_dir():
                line = next((ln.strip() for ln in brief_res.stdout.splitlines() if ln.strip().startswith("ARRAY ")), "")
                if line:
                    _upsert_mdadm_conf_entry(mdadm_conf_path, line, md_dev, uuid=str(md_entry.get("uuid") or ""))
        return {
            "dry_run": dry_run,
            "md_device": md_dev,
            "action": norm_action,
            "raid_devices": int(raid_devices),
            "commands": commands,
            "detail": f"{'Dry-run preview to grow' if dry_run else 'Started grow of'} {md_dev} to {int(raid_devices)} devices.",
        }

    # action == "scrub"
    if level == "raid0":
        raise StorageError("VALIDATION_ERROR", "RAID 0 has no parity/mirror redundancy to scrub/check.")
    sync_path = Path(f"/sys/block/{kname}/md/sync_action")
    commands.append(f"echo check > {sync_path}")
    if not dry_run:
        if not sync_path.is_file():
            raise StorageError("VALIDATION_ERROR", f"Kernel md sync control {sync_path} was not found.")
        sync_path.write_text("check\n", encoding="utf-8")
    return {
        "dry_run": dry_run,
        "md_device": md_dev,
        "action": norm_action,
        "commands": commands,
        "detail": f"{'Dry-run preview to start' if dry_run else 'Started'} parity/consistency scrub on {md_dev}.",
    }


def delete_md_array(
    md_device: str,
    *,
    unmount_non_system: bool = False,
    remove_upper_vg: bool = False,
    force_remove_lvs: bool = False,
    zero_superblocks: bool = True,
    update_mdadm_conf: bool = True,
    assume_unexported_for_dry_run: bool = False,
    mdadm_conf_path: Path = DEFAULT_MDADM_CONF,
    dry_run: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
    pvs: Sequence[Mapping[str, Any]] | None = None,
    vgs: Sequence[Mapping[str, Any]] | None = None,
    lvs: Sequence[Mapping[str, Any]] | None = None,
    md_arrays: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Safely stop and remove a software `mdadm` RAID array, optionally tearing down its upper LVM VG,
    unmounting non-system filesystems, zeroing member superblocks, and updating `mdadm.conf`.
    """
    pv_list = list(pvs) if pvs is not None else query_pvs()
    vg_list = list(vgs) if vgs is not None else query_vgs()
    lv_list = list(lvs) if lvs is not None else query_lvs()
    disk_list = list(disks) if disks is not None else query_block_devices(pvs=pv_list)
    md_list = (
        list(md_arrays)
        if md_arrays is not None
        else query_md_arrays(pvs=pv_list, disks=disk_list)
    )

    md_entry = _resolve_md_entry(md_device, md_list)
    md_dev = md_entry["name"]

    if md_entry.get("protected"):
        raise StorageError(
            "PROTECTED_DEVICE",
            f"Refusing to delete protected MD RAID array {md_dev}: contains OS/system mounts.",
            "; ".join(md_entry.get("reasons") or []),
        )
    if md_entry.get("is_nested_member"):
        parent_md = md_entry.get("parent_md_array") or "outer MD array"
        raise StorageError(
            "DEVICE_BUSY",
            f"MD RAID array {md_dev} is a nested member of {parent_md}.",
            f"Delete outer array {parent_md} first.",
        )
    if md_entry.get("zfs_pool") or str(md_entry.get("fstype") or "").strip().lower() in {"zfs_member", "zfs"}:
        raise StorageError(
            "PROTECTED_DEVICE",
            f"Refusing to delete MD RAID array {md_dev}: it is a member of a ZFS pool.",
            "Destroy or export the ZFS pool first; never wipe live ZFS vdevs from storage manager.",
        )

    md_ids = _md_identities(md_entry)
    matched_pv = next(
        (pv for pv in pv_list if nc.canonical_dev_identities(str(pv.get("pv_name") or "")) & md_ids),
        None,
    )
    upper_vg = str(md_entry.get("vg_name") or (matched_pv.get("vg_name") if matched_pv else "") or "").strip()
    is_pv = bool(md_entry.get("is_pv") or matched_pv is not None)

    commands: list[str] = []
    unmounted_by_vg: set[str] = set()
    vg_preview: dict[str, Any] | None = None
    if upper_vg:
        if not remove_upper_vg:
            raise StorageError(
                "DEVICE_BUSY",
                f"MD RAID array {md_dev} is an LVM PV in Volume Group {upper_vg!r}.",
                "Enable 'Delete upper LVM VG' (or delete the VG first).",
            )
        vg_preview = remove_volume_group(
            upper_vg,
            force_remove_lvs=force_remove_lvs,
            unmount_non_system=unmount_non_system,
            wipe_pvs=True,
            assume_unexported_for_dry_run=assume_unexported_for_dry_run,
            dry_run=True,
            disks=disk_list,
            pvs=pv_list,
            vgs=vg_list,
            lvs=lv_list,
        )
        commands.extend(vg_preview["commands"])
        for c in vg_preview["commands"]:
            if c.startswith("umount "):
                parts = shlex.split(c)
                if len(parts) >= 2:
                    unmounted_by_vg.add(os.path.normpath(parts[1]))
    elif is_pv:
        commands.append(format_cmd(["pvremove", "-y", md_dev]))

    # Check direct non-VG mounts on md_dev or its child partitions
    mounts = parse_proc_mounts()
    direct_mounts: list[str] = []
    seen_mps: set[str] = set(unmounted_by_vg)
    for m_dev, m_mp in nc.find_mounted_children(md_dev):
        norm_mp = os.path.normpath(m_mp) if m_mp else ""
        if not norm_mp or norm_mp in seen_mps:
            continue
        if _is_protected_mount(m_mp):
            raise StorageError(
                "PROTECTED_DEVICE",
                f"Refusing to delete {md_dev}: contains protected OS/system mount ({m_mp}).",
            )
        seen_mps.add(norm_mp)
        direct_mounts.append(m_mp)
    for entry in mounts:
        m_dev = str(entry.get("device") or "")
        m_mp = str(entry.get("mountpoint") or "")
        norm_mp = os.path.normpath(m_mp) if m_mp else ""
        if not m_dev.startswith("/dev/") or not norm_mp or norm_mp in seen_mps:
            continue
        if nc.canonical_dev_identities(m_dev) & md_ids:
            if _is_protected_mount(m_mp):
                raise StorageError(
                    "PROTECTED_DEVICE",
                    f"Refusing to delete {md_dev}: contains protected OS/system mount ({m_mp}).",
                )
            seen_mps.add(norm_mp)
            direct_mounts.append(m_mp)
    direct_mounts.sort(key=len, reverse=True)
    if direct_mounts and not unmount_non_system:
        raise StorageError(
            "DEVICE_BUSY",
            f"MD RAID array {md_dev} has mounted filesystem(s): {', '.join(direct_mounts)}.",
            "Unmount filesystems first or enable unmount_non_system.",
        )
    for mp in direct_mounts:
        commands.append(format_cmd(["umount", mp]))

    commands.append(format_cmd(["mdadm", "--stop", md_dev]))
    member_devs = [str(m.get("device") or "") for m in md_entry.get("members") or [] if m.get("device")]
    if zero_superblocks:
        for mem in member_devs:
            commands.append(format_cmd(["mdadm", "--zero-superblock", mem]))
            if shutil.which("wipefs") or dry_run:
                commands.append(format_cmd(["wipefs", "-a", mem]))
    if update_mdadm_conf:
        commands.append(f"# Remove ARRAY entry for {md_dev} from {mdadm_conf_path}")

    if dry_run:
        return {
            "dry_run": True,
            "md_device": md_dev,
            "removed_vg": upper_vg or None,
            "unmounted": [*sorted(unmounted_by_vg), *direct_mounts],
            "zeroed_members": member_devs if zero_superblocks else [],
            "commands": commands,
            "detail": (
                f"Dry-run preview to stop & delete MD RAID array {md_dev}"
                + (f" (and VG {upper_vg})" if upper_vg else "")
                + "."
            ),
        }

    _require_tool("mdadm", "mdadm")
    if upper_vg:
        remove_volume_group(
            upper_vg,
            force_remove_lvs=force_remove_lvs,
            unmount_non_system=unmount_non_system,
            wipe_pvs=True,
            dry_run=False,
            disks=disk_list,
            pvs=pv_list,
            vgs=vg_list,
            lvs=lv_list,
        )
    elif is_pv:
        _require_tool("pvremove", "lvm2")
        _run_checked(["pvremove", "-y", md_dev], timeout=30, error_code="PVREMOVE_FAILED")

    for mp in direct_mounts:
        _require_tool("umount", "util-linux")
        _run_checked(["umount", mp], timeout=60, error_code="UMOUNT_FAILED")

    _run_checked(["mdadm", "--stop", md_dev], timeout=60, error_code="MDADM_STOP_FAILED")
    nc.udev_settle()
    if zero_superblocks:
        for mem in member_devs:
            nc.run_capture(["mdadm", "--zero-superblock", mem], timeout=30)
            if shutil.which("wipefs"):
                nc.run_capture(["wipefs", "-a", mem], timeout=30)
    if update_mdadm_conf:
        _remove_mdadm_conf_entry(
            mdadm_conf_path,
            md_dev,
            alias_paths=md_entry.get("alias_paths") or (),
            uuid=str(md_entry.get("uuid") or ""),
        )
    nc.udev_settle()
    return {
        "dry_run": False,
        "md_device": md_dev,
        "removed_vg": upper_vg or None,
        "unmounted": [*sorted(unmounted_by_vg), *direct_mounts],
        "zeroed_members": member_devs if zero_superblocks else [],
        "commands": commands,
        "detail": (
            f"Stopped & deleted MD RAID array {md_dev}"
            + (f" and removed VG {upper_vg}" if upper_vg else "")
            + "."
        ),
    }


def _can_hot_remove_md_member(md_entry: Mapping[str, Any], member_info: Mapping[str, Any]) -> bool:
    if member_info.get("is_spare") or member_info.get("is_faulty"):
        return True
    level = str(md_entry.get("raid_level") or "").lower()
    active_devs = int(md_entry.get("active_devices") or 0)
    raid_devs = int(md_entry.get("raid_devices") or len(md_entry.get("members") or []))
    if level == "raid1":
        return active_devs >= 2
    if level == "raid5":
        return raid_devs >= 3 and active_devs >= raid_devs
    if level == "raid6":
        return raid_devs >= 4 and active_devs >= (raid_devs - 1)
    if level == "raid10":
        return raid_devs >= 4 and active_devs >= raid_devs
    return False


def delete_disk_partition_table(
    device: str,
    *,
    detach_raid_member: bool = False,
    force_stop_array: bool = False,
    unmount_non_system: bool = False,
    assume_unexported_for_dry_run: bool = False,
    mdadm_conf_path: Path = DEFAULT_MDADM_CONF,
    dry_run: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
    pvs: Sequence[Mapping[str, Any]] | None = None,
    vgs: Sequence[Mapping[str, Any]] | None = None,
    lvs: Sequence[Mapping[str, Any]] | None = None,
    md_arrays: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Safely wipe all partitions, partition table (GPT/MBR), and RAID/LVM signatures on a
    physical disk — including disks that are active `mdraid` or LVM RAID members —
    while strictly protecting OS/system disks and protected mounts.
    """
    cleaned = validate_dev_path(device, "Whole disk device")
    target_ids = nc.canonical_dev_identities(cleaned)

    pv_list = list(pvs) if pvs is not None else query_pvs()
    vg_list = list(vgs) if vgs is not None else query_vgs()
    lv_list = list(lvs) if lvs is not None else query_lvs()
    disk_list = list(disks) if disks is not None else query_block_devices(pvs=pv_list)
    md_list = (
        list(md_arrays)
        if md_arrays is not None
        else query_md_arrays(pvs=pv_list, disks=disk_list)
    )

    target_disk: Mapping[str, Any] | None = None
    for d in disk_list:
        if target_ids & nc.canonical_dev_identities(d["name"]):
            target_disk = d
            break
        for p in d.get("partitions") or []:
            if target_ids & nc.canonical_dev_identities(p["name"]):
                raise StorageError(
                    "VALIDATION_ERROR",
                    f"{p['name']} is a partition, not a whole physical disk.",
                    f"Use Delete Partition on {p['name']}, or Delete Partition Table on parent disk {d['name']}.",
                )
    if target_disk is None:
        raise StorageError("DEVICE_NOT_FOUND", f"Physical disk {cleaned} was not found.")

    disk_dev = str(target_disk["name"])
    child_parts = [dict(p) for p in (target_disk.get("partitions") or []) if p.get("name")]

    if target_disk.get("protected") or any(p.get("protected") for p in child_parts):
        raise StorageError(
            "PROTECTED_DEVICE",
            f"Refusing to delete partition table on protected OS/system disk {disk_dev}.",
            "; ".join(target_disk.get("reasons") or []),
        )
    if target_disk.get("readonly"):
        raise StorageError("DEVICE_BUSY", f"Disk {disk_dev} is read-only.")
    zfs_labeled = bool(
        target_disk.get("zfs_pool")
        or str(target_disk.get("fstype") or "").strip().lower() in {"zfs_member", "zfs"}
        or any(
            p.get("zfs_pool")
            or str(p.get("fstype") or "").strip().lower() in {"zfs_member", "zfs"}
            for p in child_parts
        )
    )
    if zfs_labeled:
        raise StorageError(
            "PROTECTED_DEVICE",
            f"Refusing to delete partition table on {disk_dev}: disk is a ZFS pool member.",
            "Destroy or export the ZFS pool first; never wipe live ZFS vdevs from storage manager.",
        )

    # Collect all canonical identities belonging to this disk or any of its partitions
    disk_and_part_ids: set[str] = set(nc.canonical_dev_identities(disk_dev))
    part_names: list[str] = []
    for p in child_parts:
        pn = str(p["name"])
        part_names.append(pn)
        disk_and_part_ids |= nc.canonical_dev_identities(pn)

    commands: list[str] = []
    detached_md_ops: list[dict[str, Any]] = []
    stopped_md_names: list[str] = []
    removed_vg_names: list[str] = []
    planned_unmounted: set[str] = set()
    zeroed_already: set[str] = set()

    # 1. Inspect MD RAID memberships for the whole disk or any child partition
    for md in md_list:
        matched_members: list[Mapping[str, Any]] = [
            m
            for m in md.get("members") or []
            if m.get("device") and (nc.canonical_dev_identities(str(m["device"])) & disk_and_part_ids)
        ]
        if not matched_members:
            continue
        if md.get("protected"):
            raise StorageError(
                "PROTECTED_DEVICE",
                f"Refusing to detach {disk_dev} from protected MD RAID array {md['name']}.",
            )
        if md.get("zfs_pool") or str(md.get("fstype") or "").strip().lower() in {"zfs_member", "zfs"}:
            raise StorageError(
                "PROTECTED_DEVICE",
                f"Refusing to detach {disk_dev} from ZFS pool member MD RAID array {md['name']}.",
                "Destroy or export the ZFS pool first; never wipe live ZFS vdevs from storage manager.",
            )
        if not detach_raid_member:
            raise StorageError(
                "DEVICE_BUSY",
                f"Disk {disk_dev} is a member of MD RAID array {md['name']} ({md.get('raid_level')}).",
                "Enable 'Detach from RAID / LVM' to remove it cleanly.",
            )

        # Hot-remove only if a single member is in this array and redundancy survives, and user didn't force-stop
        if len(matched_members) == 1 and not force_stop_array and _can_hot_remove_md_member(md, matched_members[0]):
            mem = matched_members[0]
            mem_dev = str(mem["device"])
            need_fail = not bool(mem.get("is_spare") or mem.get("is_faulty"))
            if need_fail:
                commands.append(format_cmd(["mdadm", "--manage", md["name"], "--fail", mem_dev]))
            commands.append(format_cmd(["mdadm", "--manage", md["name"], "--remove", mem_dev]))
            commands.append(format_cmd(["mdadm", "--zero-superblock", mem_dev]))
            zeroed_already |= nc.canonical_dev_identities(mem_dev)
            detached_md_ops.append({"kind": "hot_remove", "md_device": md["name"], "member": mem_dev, "need_fail": need_fail})
        else:
            if not force_stop_array:
                raise StorageError(
                    "RAID_ARRAY_DESTRUCTIVE",
                    f"Removing {disk_dev} from {md['name']} ({md.get('raid_level')}) cannot keep the array online.",
                    "Enable 'Stop & delete parent RAID array / VG' to tear down the array first.",
                )
            md_pre = delete_md_array(
                md["name"],
                unmount_non_system=unmount_non_system,
                remove_upper_vg=True,
                force_remove_lvs=True,
                zero_superblocks=True,
                update_mdadm_conf=True,
                assume_unexported_for_dry_run=assume_unexported_for_dry_run,
                mdadm_conf_path=mdadm_conf_path,
                dry_run=True,
                disks=disk_list,
                pvs=pv_list,
                vgs=vg_list,
                lvs=lv_list,
                md_arrays=md_list,
            )
            commands.extend(md_pre["commands"])
            stopped_md_names.append(md["name"])
            if md_pre.get("removed_vg"):
                removed_vg_names.append(str(md_pre["removed_vg"]))
            for mp in md_pre.get("unmounted") or []:
                planned_unmounted.add(os.path.normpath(mp))
            for zm in md_pre.get("zeroed_members") or []:
                zeroed_already |= nc.canonical_dev_identities(zm)
            detached_md_ops.append({"kind": "stop_array", "md_device": md["name"]})

    # 2. Inspect LVM PV / VG memberships on this disk or its partitions
    lvm_ops: list[dict[str, Any]] = []
    seen_pvs: set[str] = set()
    remaining_vg_pvs: dict[str, int] = {}
    for pv in pv_list:
        pv_dev = str(pv.get("pv_name") or "")
        if not pv_dev or pv_dev in seen_pvs:
            continue
        if not (nc.canonical_dev_identities(pv_dev) & disk_and_part_ids):
            continue
        seen_pvs.add(pv_dev)
        pv_vg = str(pv.get("vg_name") or "").strip()
        if pv_vg and pv_vg in removed_vg_names:
            continue
        if not detach_raid_member:
            raise StorageError(
                "DEVICE_BUSY",
                f"Disk {disk_dev} contains LVM Physical Volume {pv_dev}"
                + (f" in VG {pv_vg!r}" if pv_vg else "")
                + ".",
                "Enable 'Detach from RAID / LVM' to remove it cleanly.",
            )
        if pv_vg:
            mount_info = _find_vg_mounts(pv_vg, lv_list, pv_list, disk_list)
            if mount_info["system_mounts"]:
                raise StorageError(
                    "PROTECTED_DEVICE",
                    f"Refusing to detach {disk_dev}: VG {pv_vg!r} contains OS/system mounts ({', '.join(mount_info['system_mounts'])}).",
                )
            vg_entry = next((v for v in vg_list if v["vg_name"] == pv_vg), None)
            if pv_vg not in remaining_vg_pvs:
                remaining_vg_pvs[pv_vg] = (
                    int(vg_entry.get("pv_count") or 0)
                    if vg_entry
                    else sum(1 for item in pv_list if item.get("vg_name") == pv_vg)
                )
            vg_pv_count = remaining_vg_pvs[pv_vg]
            pv_used = int(pv.get("pv_used_bytes") or 0)
            if pv_used == 0 and vg_pv_count > 1:
                remaining_vg_pvs[pv_vg] = vg_pv_count - 1
                commands.append(format_cmd(["vgreduce", pv_vg, pv_dev]))
                commands.append(format_cmd(["pvremove", "-y", pv_dev]))
                lvm_ops.append({"kind": "vgreduce", "vg": pv_vg, "pv_dev": pv_dev})
            else:
                if not force_stop_array:
                    raise StorageError(
                        "LVM_VG_DESTRUCTIVE",
                        f"PV {pv_dev} holds active data or is the only PV in VG {pv_vg!r}.",
                        "Enable 'Stop & delete parent RAID array / VG' to remove LVs and delete the VG first.",
                    )
                vg_pre = remove_volume_group(
                    pv_vg,
                    force_remove_lvs=True,
                    unmount_non_system=unmount_non_system,
                    wipe_pvs=True,
                    assume_unexported_for_dry_run=assume_unexported_for_dry_run,
                    dry_run=True,
                    disks=disk_list,
                    pvs=pv_list,
                    vgs=vg_list,
                    lvs=lv_list,
                )
                commands.extend(vg_pre["commands"])
                for c in vg_pre["commands"]:
                    if c.startswith("umount "):
                        ps = shlex.split(c)
                        if len(ps) >= 2:
                            planned_unmounted.add(os.path.normpath(ps[1]))
                removed_vg_names.append(pv_vg)
                lvm_ops.append({"kind": "remove_vg", "vg": pv_vg})
        else:
            commands.append(format_cmd(["pvremove", "-y", pv_dev]))
            lvm_ops.append({"kind": "pvremove", "pv_dev": pv_dev})

    # 3. Inspect any remaining direct mounts on the disk or its partitions
    proc_mounts = parse_proc_mounts()
    direct_mounts: list[str] = []
    seen_direct: set[str] = set(planned_unmounted)
    for m_dev, m_mp in nc.find_mounted_children(disk_dev):
        norm_mp = os.path.normpath(m_mp) if m_mp else ""
        if not norm_mp or norm_mp in seen_direct:
            continue
        if _is_protected_mount(m_mp):
            raise StorageError("PROTECTED_DEVICE", f"Refusing to wipe {disk_dev}: OS/system mount at {m_mp}.")
        seen_direct.add(norm_mp)
        direct_mounts.append(m_mp)
    for entry in proc_mounts:
        m_dev = str(entry.get("device") or "")
        m_mp = str(entry.get("mountpoint") or "")
        norm_mp = os.path.normpath(m_mp) if m_mp else ""
        if not m_dev.startswith("/dev/") or not norm_mp or norm_mp in seen_direct:
            continue
        if nc.canonical_dev_identities(m_dev) & disk_and_part_ids:
            if _is_protected_mount(m_mp):
                raise StorageError("PROTECTED_DEVICE", f"Refusing to wipe {disk_dev}: OS/system mount at {m_mp}.")
            seen_direct.add(norm_mp)
            direct_mounts.append(m_mp)
    for m_mp in target_disk.get("mounts") or []:
        norm_mp = os.path.normpath(m_mp) if m_mp else ""
        if not norm_mp or norm_mp in seen_direct:
            continue
        if _is_protected_mount(m_mp):
            raise StorageError("PROTECTED_DEVICE", f"Refusing to wipe {disk_dev}: OS/system mount at {m_mp}.")
        seen_direct.add(norm_mp)
        direct_mounts.append(m_mp)

    direct_mounts.sort(key=len, reverse=True)
    if direct_mounts and not unmount_non_system:
        raise StorageError(
            "DEVICE_BUSY",
            f"Disk {disk_dev} has mounted filesystem(s): {', '.join(direct_mounts)}.",
            "Unmount filesystems first or enable unmount_non_system.",
        )
    for mp in direct_mounts:
        commands.append(format_cmd(["umount", mp]))

    # 4. Wipe partition superblocks, partition table, and notify kernel
    for part in child_parts:
        pn = str(part["name"])
        if (
            (str(part.get("fstype") or "").lower() == "linux_raid_member" or part.get("md_array"))
            and not (nc.canonical_dev_identities(pn) & zeroed_already)
        ):
            commands.append(format_cmd(["mdadm", "--zero-superblock", pn]))
        if shutil.which("wipefs") or dry_run:
            commands.append(format_cmd(["wipefs", "-a", pn]))

    if (
        (str(target_disk.get("fstype") or "").lower() == "linux_raid_member" or target_disk.get("md_array"))
        and not (nc.canonical_dev_identities(disk_dev) & zeroed_already)
    ):
        commands.append(format_cmd(["mdadm", "--zero-superblock", disk_dev]))
    if shutil.which("wipefs") or dry_run:
        commands.append(format_cmd(["wipefs", "-a", disk_dev]))
    if shutil.which("sgdisk") or dry_run:
        commands.append(format_cmd(["sgdisk", "--zap-all", disk_dev]))
    notify_tool = "partprobe" if (shutil.which("partprobe") or not shutil.which("partx")) else "partx"
    commands.append(
        format_cmd(["partprobe", disk_dev] if notify_tool == "partprobe" else ["partx", "-u", disk_dev])
    )

    all_unmounted = [*sorted(planned_unmounted), *direct_mounts]
    if dry_run:
        return {
            "dry_run": True,
            "device": disk_dev,
            "detached_md_arrays": [op["md_device"] for op in detached_md_ops],
            "stopped_md_arrays": stopped_md_names,
            "removed_vgs": removed_vg_names,
            "unmounted": all_unmounted,
            "commands": commands,
            "detail": (
                f"Dry-run preview to delete partition table & signatures on {disk_dev}"
                + (f" (detaching {', '.join(stopped_md_names or [op['md_device'] for op in detached_md_ops])})" if detached_md_ops else "")
                + "."
            ),
        }

    # Execute steps in order
    for op in detached_md_ops:
        if op["kind"] == "hot_remove":
            _require_tool("mdadm", "mdadm")
            if op["need_fail"]:
                _run_checked(["mdadm", "--manage", op["md_device"], "--fail", op["member"]], error_code="MDADM_MANAGE_FAILED")
            _run_checked(["mdadm", "--manage", op["md_device"], "--remove", op["member"]], error_code="MDADM_MANAGE_FAILED")
            nc.run_capture(["mdadm", "--zero-superblock", op["member"]], timeout=30)
        else:
            delete_md_array(
                op["md_device"],
                unmount_non_system=unmount_non_system,
                remove_upper_vg=True,
                force_remove_lvs=True,
                zero_superblocks=True,
                update_mdadm_conf=True,
                mdadm_conf_path=mdadm_conf_path,
                dry_run=False,
                disks=disk_list,
                pvs=pv_list,
                vgs=vg_list,
                lvs=lv_list,
                md_arrays=md_list,
            )

    for lop in lvm_ops:
        if lop["kind"] == "vgreduce":
            _require_tool("vgreduce", "lvm2")
            _require_tool("pvremove", "lvm2")
            _run_checked(["vgreduce", lop["vg"], lop["pv_dev"]], timeout=30, error_code="VG_OP_FAILED")
            _run_checked(["pvremove", "-y", lop["pv_dev"]], timeout=30, error_code="PVREMOVE_FAILED")
        elif lop["kind"] == "pvremove":
            _require_tool("pvremove", "lvm2")
            _run_checked(["pvremove", "-y", lop["pv_dev"]], timeout=30, error_code="PVREMOVE_FAILED")
        elif lop["kind"] == "remove_vg":
            remove_volume_group(
                lop["vg"],
                force_remove_lvs=True,
                unmount_non_system=unmount_non_system,
                wipe_pvs=True,
                dry_run=False,
                disks=disk_list,
                pvs=pv_list,
                vgs=vg_list,
                lvs=lv_list,
            )

    for mp in direct_mounts:
        _require_tool("umount", "util-linux")
        _run_checked(["umount", mp], timeout=60, error_code="UMOUNT_FAILED")

    for part in child_parts:
        pn = str(part["name"])
        if not Path(pn).exists():
            continue
        if (
            (str(part.get("fstype") or "").lower() == "linux_raid_member" or part.get("md_array"))
            and not (nc.canonical_dev_identities(pn) & zeroed_already)
            and shutil.which("mdadm")
        ):
            nc.run_capture(["mdadm", "--zero-superblock", pn], timeout=30)
        if shutil.which("wipefs"):
            nc.run_capture(["wipefs", "-a", pn], timeout=30)

    if (
        (str(target_disk.get("fstype") or "").lower() == "linux_raid_member" or target_disk.get("md_array"))
        and not (nc.canonical_dev_identities(disk_dev) & zeroed_already)
        and shutil.which("mdadm")
    ):
        nc.run_capture(["mdadm", "--zero-superblock", disk_dev], timeout=30)
    if shutil.which("wipefs"):
        _run_checked(["wipefs", "-a", disk_dev], error_code="WIPEFS_FAILED")
    if shutil.which("sgdisk"):
        nc.run_capture(["sgdisk", "--zap-all", disk_dev], timeout=30)
    _notify_kernel_partition_table(disk_dev)

    return {
        "dry_run": False,
        "device": disk_dev,
        "detached_md_arrays": [op["md_device"] for op in detached_md_ops],
        "stopped_md_arrays": stopped_md_names,
        "removed_vgs": removed_vg_names,
        "unmounted": all_unmounted,
        "commands": commands,
        "detail": f"Deleted partition table & RAID/FS signatures on {disk_dev}. Disk is now blank.",
    }


# ---------------------------------------------------------------------------
# Host Mount Management (e.g. ext4 staging LV) & `.env` Path Configuration
# ---------------------------------------------------------------------------


def _probe_blkid_field(device: str, field_name: str) -> str:
    if not shutil.which("blkid"):
        return ""
    res = nc.run_capture(["blkid", "-o", "value", "-s", field_name, device], timeout=15)
    if res.returncode != 0:
        return ""
    return (res.stdout.splitlines() or [""])[0].strip()


def _upsert_fstab_entry(
    fstab_path: Path,
    spec: str,
    mountpoint: str,
    fstype: str,
    options: str = "defaults,nofail,noatime",
) -> None:
    existing_lines = (
        fstab_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if fstab_path.is_file()
        else []
    )
    norm_mp = os.path.normpath(mountpoint)
    escaped_mp = norm_mp.replace(" ", "\\040")
    new_line = f"{spec}\t{escaped_mp}\t{fstype}\t{options}\t0\t2"
    replaced = False
    out_lines: list[str] = []
    for raw in existing_lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#"):
            cols = stripped.split()
            if len(cols) >= 2 and (
                os.path.normpath(cols[1].replace("\\040", " ")) == norm_mp
                or cols[0] == spec
            ):
                if not replaced:
                    out_lines.append(new_line)
                    replaced = True
                continue
        out_lines.append(raw.rstrip("\r"))
    if not replaced:
        out_lines.append(new_line)

    fstab_path.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o644
    if fstab_path.is_file():
        try:
            mode = os.stat(fstab_path).st_mode & 0o777
        except OSError:
            mode = 0o644

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(fstab_path.parent),
            prefix=f".{fstab_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fp:
            tmp_path = Path(fp.name)
            fp.write("\n".join(out_lines) + "\n")
            fp.flush()
            os.fsync(fp.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, fstab_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def mount_host_filesystem(
    device: str,
    mount_point: str,
    *,
    fstype: str = "auto",
    persist_fstab: bool = False,
    chown_user: str = "",
    dry_run: bool = False,
    fstab_path: Path = Path("/etc/fstab"),
) -> dict[str, Any]:
    """
    Mount a persistent Linux filesystem (such as an `ext4` staging LV) at `mount_point`,
    optionally chowning the root directory to `chown_user` and persisting in `/etc/fstab` by UUID.
    """
    dev = validate_dev_path(device)
    mp = validate_mount_path(mount_point)
    detected_fs = _probe_blkid_field(dev, "TYPE")
    eff_fs = detected_fs if (not fstype or fstype == "auto") else fstype.strip().lower()
    if not eff_fs:
        if dry_run:
            eff_fs = "ext4"
        else:
            raise StorageError(
                "FILESYSTEM_MISSING",
                f"No filesystem signature detected on {dev}; format it (e.g. ext4) before mounting.",
            )
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,31}", eff_fs):
        raise StorageError("VALIDATION_ERROR", f"Invalid filesystem type: {fstype!r}")

    uuid = _probe_blkid_field(dev, "UUID")
    fstab_spec = f"UUID={uuid}" if uuid else dev

    commands = [
        format_cmd(["mkdir", "-p", str(mp)]),
        format_cmd(["mount", "-t", eff_fs, "-o", "noatime", dev, str(mp)]),
    ]
    if chown_user and chown_user != "root":
        commands.append(format_cmd(["chown", f"{chown_user}:{chown_user}", str(mp)]))
    if persist_fstab:
        commands.append(
            f"# Persist in {fstab_path}: {fstab_spec} {mp} {eff_fs} defaults,nofail,noatime 0 2"
        )

    if dry_run:
        return {
            "dry_run": True,
            "device": dev,
            "mount_point": str(mp),
            "fstype": eff_fs,
            "persist_fstab": persist_fstab,
            "commands": commands,
            "detail": f"Dry-run preview to mount {dev} ({eff_fs}) at {mp}.",
        }

    if nc.is_mountpoint(mp):
        # Check if the SAME device is already mounted there
        cur_mounts = parse_proc_mounts()
        cur_dev = next(
            (m["device"] for m in cur_mounts if os.path.normpath(m["mountpoint"]) == str(mp)),
            "",
        )
        if not (nc.canonical_dev_identities(dev) & nc.canonical_dev_identities(cur_dev)):
            raise StorageError(
                "MOUNT_BUSY",
                f"Mount point {mp} is already mounted by {cur_dev or 'another device'}.",
            )
    else:
        mp.mkdir(parents=True, exist_ok=True)
        _run_checked(
            ["mount", "-t", eff_fs, "-o", "noatime", dev, str(mp)],
            timeout=60,
            error_code="MOUNT_ERROR",
        )

    if chown_user and chown_user != "root" and os.geteuid() == 0:
        try:
            if not mp.is_symlink() and stat.S_ISDIR(mp.lstat().st_mode):
                pw = pwd.getpwnam(chown_user)
                os.lchown(mp, pw.pw_uid, pw.pw_gid)
        except (KeyError, OSError):
            pass

    if persist_fstab:
        uuid = _probe_blkid_field(dev, "UUID")
        fstab_spec = f"UUID={uuid}" if uuid else dev
        _upsert_fstab_entry(fstab_path, fstab_spec, str(mp), eff_fs)

    return {
        "dry_run": False,
        "device": dev,
        "mount_point": str(mp),
        "fstype": eff_fs,
        "persist_fstab": persist_fstab,
        "commands": commands,
        "detail": f"Mounted {dev} ({eff_fs}) at {mp}"
        + (" and saved to /etc/fstab." if persist_fstab else "."),
    }


def _remove_fstab_entry(fstab_path: Path, mountpoint: str) -> bool:
    if not fstab_path.is_file():
        return False
    norm_mp = os.path.normpath(mountpoint)
    existing_lines = fstab_path.read_text(encoding="utf-8", errors="replace").splitlines()
    out_lines: list[str] = []
    removed = False
    for raw in existing_lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#"):
            cols = stripped.split()
            if len(cols) >= 2 and os.path.normpath(cols[1].replace("\\040", " ")) == norm_mp:
                removed = True
                continue
        out_lines.append(raw.rstrip("\r"))
    if not removed:
        return False

    try:
        mode = os.stat(fstab_path).st_mode & 0o777
    except OSError:
        mode = 0o644
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(fstab_path.parent),
            prefix=f".{fstab_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fp:
            tmp_path = Path(fp.name)
            fp.write("\n".join(out_lines) + ("\n" if out_lines else ""))
            fp.flush()
            os.fsync(fp.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, fstab_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
    return True


def unmount_host_filesystem(
    target_or_mount: str,
    *,
    remove_fstab: bool = False,
    dry_run: bool = False,
    fstab_path: Path = Path("/etc/fstab"),
) -> dict[str, Any]:
    """
    Safely unmount a non-system host filesystem by mount point or device path,
    optionally removing its `/etc/fstab` entry.
    """
    cleaned = (target_or_mount or "").strip()
    if not cleaned:
        raise StorageError("VALIDATION_ERROR", "Specify a mount point or block device to unmount.")

    mounts = parse_proc_mounts()
    matched: Mapping[str, str] | None = None
    if cleaned.startswith("/dev/"):
        target_ids = nc.canonical_dev_identities(cleaned)
        matched = next(
            (m for m in mounts if m.get("device", "").startswith("/dev/") and (nc.canonical_dev_identities(m["device"]) & target_ids)),
            None,
        )
        eff_mp = str(matched["mountpoint"]) if matched else ""
    else:
        eff_mp = str(validate_mount_path(cleaned, "Mount point"))
        matched = next(
            (m for m in mounts if os.path.normpath(m.get("mountpoint") or "") == eff_mp),
            None,
        )

    if eff_mp and (_is_protected_mount(eff_mp) or any(eff_mp.startswith(p) for p in ("/dev/", "/proc/", "/sys/", "/run/", "/tmp/", "/home/", "/root/", "/opt/"))):
        raise StorageError("PROTECTED_DEVICE", f"Refusing to unmount protected system path {eff_mp!r}.")

    in_fstab = bool(eff_mp and _is_mountpoint_in_fstab(Path(eff_mp), fstab_path=fstab_path))
    if matched is None and not (remove_fstab and in_fstab):
        raise StorageError("NOT_MOUNTED", f"{cleaned} is not currently mounted.")

    commands: list[str] = []
    if matched is not None:
        commands.append(format_cmd(["umount", eff_mp]))
    if remove_fstab and eff_mp:
        commands.append(f"# Remove {eff_mp} entry from {fstab_path}")

    if dry_run:
        return {
            "dry_run": True,
            "mount_point": eff_mp,
            "device": str(matched["device"]) if matched else None,
            "remove_fstab": remove_fstab,
            "commands": commands,
            "detail": f"Dry-run preview to unmount {eff_mp or cleaned}"
            + (" and remove from /etc/fstab" if remove_fstab else "")
            + ".",
        }

    if matched is not None:
        _require_tool("umount", "util-linux")
        _run_checked(["umount", eff_mp], timeout=60, error_code="UMOUNT_FAILED")
        nc.udev_settle()
    if remove_fstab and eff_mp:
        _remove_fstab_entry(fstab_path, eff_mp)

    return {
        "dry_run": False,
        "mount_point": eff_mp,
        "device": str(matched["device"]) if matched else None,
        "remove_fstab": remove_fstab,
        "commands": commands,
        "detail": f"Unmounted {eff_mp or cleaned}"
        + (" and removed /etc/fstab entry." if remove_fstab else "."),
    }


def save_storage_paths_config(
    env_file: Path,
    *,
    storage_backend: str | None = None,
    zfs_pool: str | None = None,
    zfs_parent_dataset: str | None = None,
    zfs_max_pool_pct: float | str | None = None,
    zfs_snap_keep: int | str | None = None,
    zfs_arc_daytime_mb: int | str | None = None,
    zfs_arc_vm_mb: int | str | None = None,
    vg: str | None = None,
    master_lv: str | None = None,
    thinpool_lv: str | None = None,
    mount_dir: str | None = None,
    steam_download_staging: str | None = None,
    maintenance_mount_root: str | None = None,
    hoyo_subdir: str | None = None,
    steam_subdir: str | None = None,
    vm_name: str | None = None,
    owner_user: str | None = None,
) -> dict[str, Any]:
    """
    Validate and persist NAS mount points, storage backend (`lvm`/`zfs`), LVM/ZFS
    identifiers, ZFS ARC/snapshot settings, and subdirectories into `.env` atomically.
    """
    updates: dict[str, str | None] = {}

    if storage_backend is not None:
        sb = storage_backend.strip().lower()
        if sb not in nc.SUPPORTED_STORAGE_BACKENDS:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Invalid NAS_STORAGE_BACKEND {storage_backend!r} (expected 'lvm' or 'zfs').",
            )
        updates["NAS_STORAGE_BACKEND"] = sb
    if zfs_pool is not None:
        cleaned_zp = zfs_pool.strip()
        if cleaned_zp:
            import zfs_backend as zb

            try:
                updates["NAS_ZFS_POOL"] = zb.validate_pool_name(cleaned_zp, "NAS_ZFS_POOL")
            except zb.ZfsError as exc:
                raise StorageError(exc.code, exc.message, exc.detail) from exc
        else:
            updates["NAS_ZFS_POOL"] = None
    if zfs_parent_dataset is not None:
        cleaned_parent = zfs_parent_dataset.strip()
        if cleaned_parent:
            import zfs_backend as zb

            try:
                updates["NAS_ZFS_PARENT_DATASET"] = zb.validate_parent_dataset(cleaned_parent)
            except zb.ZfsError as exc:
                raise StorageError(exc.code, exc.message, exc.detail) from exc
        else:
            updates["NAS_ZFS_PARENT_DATASET"] = None
    if zfs_max_pool_pct is not None:
        try:
            pct = float(zfs_max_pool_pct)
        except (TypeError, ValueError) as exc:
            raise StorageError("VALIDATION_ERROR", f"Invalid NAS_ZFS_MAX_POOL_PCT: {zfs_max_pool_pct!r}.") from exc
        if not (50.0 <= pct <= 98.0):
            raise StorageError("VALIDATION_ERROR", "NAS_ZFS_MAX_POOL_PCT must be between 50 and 98.")
        updates["NAS_ZFS_MAX_POOL_PCT"] = f"{pct:g}"
    if zfs_snap_keep is not None:
        try:
            sk = int(zfs_snap_keep)
        except (TypeError, ValueError) as exc:
            raise StorageError("VALIDATION_ERROR", f"Invalid NAS_ZFS_SNAP_KEEP: {zfs_snap_keep!r}.") from exc
        if not (1 <= sk <= 100):
            raise StorageError("VALIDATION_ERROR", "NAS_ZFS_SNAP_KEEP must be between 1 and 100.")
        updates["NAS_ZFS_SNAP_KEEP"] = str(sk)
    if zfs_arc_daytime_mb is not None:
        try:
            dmb = int(zfs_arc_daytime_mb)
        except (TypeError, ValueError) as exc:
            raise StorageError("VALIDATION_ERROR", f"Invalid NAS_ZFS_ARC_DAYTIME_MB: {zfs_arc_daytime_mb!r}.") from exc
        if dmb < 0 or (0 < dmb < 256):
            raise StorageError("VALIDATION_ERROR", "NAS_ZFS_ARC_DAYTIME_MB must be 0 (unmanaged) or >= 256 MiB.")
        updates["NAS_ZFS_ARC_DAYTIME_MB"] = str(dmb) if dmb > 0 else None
    if zfs_arc_vm_mb is not None:
        try:
            vmb = int(zfs_arc_vm_mb)
        except (TypeError, ValueError) as exc:
            raise StorageError("VALIDATION_ERROR", f"Invalid NAS_ZFS_ARC_VM_MB: {zfs_arc_vm_mb!r}.") from exc
        if vmb < 0 or (0 < vmb < 256):
            raise StorageError("VALIDATION_ERROR", "NAS_ZFS_ARC_VM_MB must be 0 (disabled) or >= 256 MiB.")
        updates["NAS_ZFS_ARC_VM_MB"] = str(vmb) if vmb > 0 else None

    if vg is not None:
        updates["NAS_VG"] = validate_lvm_name(vg, "NAS_VG")
    if master_lv is not None:
        updates["NAS_MASTER_LV"] = validate_lvm_name(master_lv, "NAS_MASTER_LV")
    if thinpool_lv is not None:
        updates["NAS_THINPOOL_LV"] = validate_lvm_name(thinpool_lv, "NAS_THINPOOL_LV")
    if mount_dir is not None:
        norm_mount = validate_mount_path(mount_dir, "Master mount point (NAS_MOUNT_DIR)")
        updates["NAS_MOUNT_DIR"] = str(norm_mount)
    if steam_download_staging is not None:
        cleaned_staging = steam_download_staging.strip()
        if cleaned_staging:
            norm_staging = validate_mount_path(
                cleaned_staging,
                "ext4 Steam download staging path (STEAM_DOWNLOAD_STAGING)",
            )
            eff_master_mnt = Path(
                updates.get("NAS_MOUNT_DIR")
                or nc.resolve_default_mount_dir(env_file=env_file)
            )
            if norm_staging == eff_master_mnt or eff_master_mnt in norm_staging.parents:
                raise StorageError(
                    "VALIDATION_ERROR",
                    f"STEAM_DOWNLOAD_STAGING ({norm_staging}) must be outside NAS_MOUNT_DIR ({eff_master_mnt}).",
                )
            updates["STEAM_DOWNLOAD_STAGING"] = str(norm_staging)
        else:
            updates["STEAM_DOWNLOAD_STAGING"] = None
    if maintenance_mount_root is not None:
        norm_root = validate_mount_root_path(
            maintenance_mount_root,
            "Maintenance mount root (NAS_MAINTENANCE_MOUNT_ROOT)",
        )
        updates["NAS_MAINTENANCE_MOUNT_ROOT"] = str(norm_root)
    if hoyo_subdir is not None:
        updates["NAS_HOYO_SUBDIR"] = validate_relative_subdir(hoyo_subdir, "HoYo subdirectory")
    if steam_subdir is not None:
        updates["NAS_STEAM_SUBDIR"] = validate_relative_subdir(steam_subdir, "SteamLibrary subdirectory")
    if vm_name is not None:
        updates["NAS_VM_NAME"] = validate_lvm_name(vm_name, "Incus VM name (NAS_VM_NAME)")

    if not updates:
        raise StorageError(
            "VALIDATION_ERROR",
            "Specify at least one path or LVM setting to save.",
        )

    parsed = nc.upsert_env_file(
        env_file,
        updates,
        default_mode=0o600,
        owner_user=owner_user,
    )
    return {
        "env_file": str(env_file),
        "updated_keys": list(updates.keys()),
        "values": parsed,
    }


# ---------------------------------------------------------------------------
# Real-Time VG Disk Activity (/proc/diskstats)
# ---------------------------------------------------------------------------

DEFAULT_SMART_CACHE_TTL_SEC = 1800  # 30 minutes
DEFAULT_SMART_CACHE_FILE = Path("/var/lib/nas-game-updater/smart_health_cache.json")
DISKSTATS_SECTOR_BYTES = 512


def parse_proc_diskstats(
    diskstats_path: Path = Path("/proc/diskstats"),
) -> dict[str, dict[str, int]]:
    """Parse `/proc/diskstats` into `{kname: {...}}` cumulative kernel I/O counters."""
    raw = nc.read_text_safe(diskstats_path)
    out: dict[str, dict[str, int]] = {}
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) < 14:
            continue
        kname = parts[2]
        try:
            out[kname] = {
                "reads_completed": int(parts[3]),
                "reads_merged": int(parts[4]),
                "sectors_read": int(parts[5]),
                "read_ms": int(parts[6]),
                "writes_completed": int(parts[7]),
                "writes_merged": int(parts[8]),
                "sectors_written": int(parts[9]),
                "write_ms": int(parts[10]),
                "io_in_progress": int(parts[11]),
                "io_ms": int(parts[12]),
                "weighted_io_ms": int(parts[13]),
            }
        except ValueError:
            continue
    return out


def compute_disk_io_rates(
    prev_sample: Mapping[str, Mapping[str, int]],
    curr_sample: Mapping[str, Mapping[str, int]],
    elapsed_sec: float,
) -> dict[str, dict[str, float | int]]:
    """Compute per-device read/write throughput (bytes/sec), IOPS, util %, and queue depth."""
    dt = max(float(elapsed_sec), 1e-6)
    rates: dict[str, dict[str, float | int]] = {}
    for kname, curr in curr_sample.items():
        prev = prev_sample.get(kname)
        if prev is None:
            continue
        d_reads = max(0, int(curr.get("reads_completed", 0)) - int(prev.get("reads_completed", 0)))
        d_writes = max(0, int(curr.get("writes_completed", 0)) - int(prev.get("writes_completed", 0)))
        d_sec_r = max(0, int(curr.get("sectors_read", 0)) - int(prev.get("sectors_read", 0)))
        d_sec_w = max(0, int(curr.get("sectors_written", 0)) - int(prev.get("sectors_written", 0)))
        d_io_ms = max(0, int(curr.get("io_ms", 0)) - int(prev.get("io_ms", 0)))

        read_bps = (d_sec_r * DISKSTATS_SECTOR_BYTES) / dt
        write_bps = (d_sec_w * DISKSTATS_SECTOR_BYTES) / dt
        read_iops = d_reads / dt
        write_iops = d_writes / dt
        util_pct = min(100.0, (d_io_ms / (dt * 1000.0)) * 100.0)
        rates[kname] = {
            "read_bytes_per_sec": round(read_bps, 1),
            "write_bytes_per_sec": round(write_bps, 1),
            "read_iops": round(read_iops, 1),
            "write_iops": round(write_iops, 1),
            "total_iops": round(read_iops + write_iops, 1),
            "util_percent": round(util_pct, 1),
            "queue_depth": max(0, int(curr.get("io_in_progress", 0))),
        }
    return rates


def resolve_vg_backing_disks(
    vgs: Sequence[Mapping[str, Any]],
    pvs: Sequence[Mapping[str, Any]],
    md_arrays: Sequence[Mapping[str, Any]],
    disks: Sequence[Mapping[str, Any]],
    *,
    vg_filter: str | None = None,
    zfs_pools: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """
    Resolve every LVM Volume Group and OpenZFS pool down to its underlying physical disks/partitions.

    Handles:
      - Whole-disk PVs (`/dev/sda`)
      - Partition PVs (`/dev/sda1`) -> tracks `stat_kname` (`sda1`) and parent `disk_name` (`/dev/sda`)
      - Software MD RAID PVs (`/dev/md0`) and nested MD RAID (`md2 -> md0/md1 -> sda/sdb`)
      - OpenZFS pool vdevs (data, cache/L2ARC, logs/SLOG, special, spares — including `/dev/md*` legs!)
    """
    # Build lookup tables for physical disks & partitions
    part_to_disk: dict[str, dict[str, Any]] = {}
    disk_by_canon: dict[str, dict[str, Any]] = {}
    for d in disks:
        d_name = str(d.get("name") or "").strip()
        if not d_name:
            continue
        for alias in nc.canonical_dev_identities(d_name):
            disk_by_canon[alias] = dict(d)
        for p in d.get("partitions") or []:
            p_name = str(p.get("name") or "").strip()
            if not p_name:
                continue
            for alias in nc.canonical_dev_identities(p_name):
                part_to_disk[alias] = dict(d)

    # Build lookup table for MD RAID arrays
    md_by_canon: dict[str, dict[str, Any]] = {}
    for md in md_arrays:
        m_name = str(md.get("name") or "").strip()
        if not m_name:
            continue
        for alias in nc.canonical_dev_identities(m_name):
            md_by_canon[alias] = dict(md)
        for ap in md.get("alias_paths") or []:
            for alias in nc.canonical_dev_identities(str(ap)):
                md_by_canon[alias] = dict(md)

    valid_vgs = {str(v.get("vg_name") or "").strip() for v in vgs if str(v.get("vg_name") or "").strip()}
    target_vg = str(vg_filter or "").strip() or None

    resolved: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    def _expand_device(
        vg_name: str,
        pv_name: str,
        dev_path: str,
        via_chain: list[str],
        visited_mds: set[str],
    ) -> None:
        ids = nc.canonical_dev_identities(dev_path)
        md_hit = next((md_by_canon[a] for a in ids if a in md_by_canon), None)
        if md_hit is not None:
            md_kname = str(md_hit.get("kname") or Path(str(md_hit.get("name") or dev_path)).name)
            if md_kname in visited_mds:
                return
            next_visited = visited_mds | {md_kname}
            lvl = str(md_hit.get("raid_level") or "raid").upper()
            label = f"{md_kname} ({lvl})"
            for member in md_hit.get("members") or []:
                m_dev = str(member.get("device") or "").strip()
                if not m_dev:
                    continue
                _expand_device(vg_name, pv_name, m_dev, [*via_chain, label], next_visited)
            return

        # Leaf physical disk or partition
        parent_disk = next((disk_by_canon[a] for a in ids if a in disk_by_canon), None)
        if parent_disk is None:
            parent_disk = next((part_to_disk[a] for a in ids if a in part_to_disk), None)

        stat_kname = Path(dev_path).name
        disk_name = str(parent_disk.get("name") or dev_path) if parent_disk else dev_path
        disk_kname = str(parent_disk.get("kname") or Path(disk_name).name) if parent_disk else stat_kname

        dedup_key = (vg_name, stat_kname)
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)

        resolved.append(
            {
                "vg_name": vg_name,
                "pv_name": pv_name,
                "device": dev_path,
                "stat_kname": stat_kname,
                "disk_name": disk_name,
                "disk_kname": disk_kname,
                "media": str((parent_disk or {}).get("media") or "unknown"),
                "model": str((parent_disk or {}).get("model") or ""),
                "serial": str((parent_disk or {}).get("serial") or ""),
                "size_bytes": int((parent_disk or {}).get("size_bytes") or 0),
                "via_raid": list(via_chain),
                "role": (
                    f"MD {' -> '.join(via_chain)}"
                    if via_chain
                    else f"LVM PV ({Path(pv_name).name})"
                ),
            }
        )

    for pv in pvs:
        vg_name = str(pv.get("vg_name") or "").strip()
        pv_name = str(pv.get("pv_name") or "").strip()
        if not vg_name or not pv_name:
            continue
        if valid_vgs and vg_name not in valid_vgs:
            continue
        if target_vg and vg_name != target_vg:
            continue
        _expand_device(vg_name, pv_name, pv_name, [], set())

    for zp in zfs_pools or ():
        pname = str(zp.get("name") or "").strip()
        if not pname:
            continue
        zfs_group = f"zfs:{pname}"
        if target_vg and target_vg not in {zfs_group, pname}:
            continue
        for vdev in zp.get("vdevs") or []:
            v_kind = str(vdev.get("kind") or "data")
            v_type = str(vdev.get("vdev_type") or "stripe")
            role_label = f"ZFS {v_kind}" if v_kind != "data" else f"ZFS {v_type}"
            for mem in vdev.get("members") or []:
                m_dev = str(mem.get("canonical_device") or mem.get("device") or "").strip()
                if not m_dev or not m_dev.startswith("/dev/"):
                    continue
                _expand_device(zfs_group, m_dev, m_dev, [role_label], set())

    resolved.sort(key=lambda item: (item["vg_name"], item["disk_kname"], item["stat_kname"]))
    return resolved


# ---------------------------------------------------------------------------
# RAID Health Classification (MD RAID & LVM RAID)
# ---------------------------------------------------------------------------


def classify_md_raid_health(md: Mapping[str, Any]) -> dict[str, Any]:
    """Classify an mdadm array into Healthy / Degraded / Rebuilding / Warning / Failed / Inactive."""
    state_raw = str(md.get("state") or "active").lower()
    raid_level = str(md.get("raid_level") or "").lower()
    sync_action = str(md.get("sync_action") or "").lower()
    sync_pct = md.get("sync_percent")
    raid_devs = int(md.get("raid_devices") or 0)
    active_devs = int(md.get("active_devices") or 0)
    failed_devs = int(md.get("failed_devices") or 0)
    mismatch_cnt = _parse_int_safe(md.get("mismatch_cnt")) or 0
    members = list(md.get("members") or [])

    faulty_members = [str(m.get("device") or "") for m in members if m.get("is_faulty")]
    err_members = [
        f"{m.get('device')} ({int(m.get('errors') or 0)} I/O err)"
        for m in members
        if int(m.get("errors") or 0) > 0
    ]

    reasons: list[str] = []
    if faulty_members:
        reasons.append(f"Faulty member(s): {', '.join(faulty_members)}")
    if failed_devs > 0 and not faulty_members:
        reasons.append(f"{failed_devs} failed device(s)")
    if raid_devs > 0 and active_devs < raid_devs:
        reasons.append(f"Only {active_devs}/{raid_devs} active devices")
    if mismatch_cnt > 0:
        reasons.append(f"{mismatch_cnt} parity mismatch(es)")
    if err_members:
        reasons.append(f"Member errors: {', '.join(err_members)}")

    is_rebuilding = sync_action in {"recovery", "rebuild", "reshape", "resync", "repair"} or any(
        tok in state_raw for tok in ("recovering", "resyncing", "reshaping")
    )
    if is_rebuilding:
        pct_str = f" ({sync_pct}%)" if sync_pct is not None else ""
        reasons.append(f"{sync_action or 'sync'} in progress{pct_str}")

    if "inactive" in state_raw:
        status, label = "inactive", "Inactive"
    elif active_devs == 0 and raid_devs > 0:
        status, label = "failed", "Failed"
    elif "degraded" in state_raw or failed_devs > 0 or bool(faulty_members) or (
        raid_devs > 0 and active_devs < raid_devs
    ):
        if is_rebuilding:
            status, label = "rebuilding", "Degraded (Rebuilding)"
        else:
            status, label = "degraded", "Degraded"
    elif is_rebuilding:
        status, label = "rebuilding", "Rebuilding"
    elif mismatch_cnt > 0 or err_members:
        status, label = "warning", "Warning"
    else:
        status = "healthy"
        label = "Healthy (No Redundancy)" if raid_level == "raid0" else "Healthy"

    return {
        "health_status": status,
        "health_label": label,
        "health_reasons": reasons,
        "faulty_members": faulty_members,
    }


def classify_lvm_raid_health(
    lv: Mapping[str, Any],
    pvs: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Classify an LVM RAID / striped LV into Healthy / Degraded / Rebuilding / Warning."""
    raid_type = str(lv.get("raid_type") or "").lower()
    raw_health = str(lv.get("raid_health") or "").strip().lower()
    sync_action = str(lv.get("raid_sync_action") or "").strip().lower()
    sync_pct = lv.get("raid_sync_percent")
    mismatches = _parse_int_safe(lv.get("raid_mismatches")) or 0
    lv_attr = str(lv.get("lv_attr") or "")
    vg_name = str(lv.get("vg_name") or "")
    raid_members = list(lv.get("raid_members") or [])

    faulty_devs: list[str] = []
    for rm in raid_members:
        if rm.get("is_faulty"):
            cleaned_devs: list[str] = []
            for raw_d in (rm.get("devices") or []):
                for tok in str(raw_d or "").split(","):
                    cleaned = re.sub(r"\([^)]*\)$", "", tok.strip()).strip()
                    if cleaned and cleaned not in cleaned_devs:
                        cleaned_devs.append(cleaned)
            if cleaned_devs:
                for cd in cleaned_devs:
                    if cd not in faulty_devs:
                        faulty_devs.append(cd)
            else:
                sub_lv_name = str(rm.get("sub_lv") or "unknown")
                if sub_lv_name not in faulty_devs:
                    faulty_devs.append(sub_lv_name)

    missing_pvs: list[str] = []
    if pvs:
        for pv in pvs:
            if str(pv.get("vg_name") or "") == vg_name:
                pattr = str(pv.get("pv_attr") or "")
                if len(pattr) >= 3 and pattr[2] == "m":
                    missing_pvs.append(str(pv.get("pv_name") or "unknown"))

    reasons: list[str] = []
    if raw_health and raw_health not in {"ok", "healthy"}:
        reasons.append(f"LVM health: {raw_health}")
    if len(lv_attr) >= 9 and lv_attr[8] == "p":
        reasons.append("Partial LV (one or more PVs missing)")
    if faulty_devs:
        reasons.append(f"Faulty RAID leg(s): {', '.join(faulty_devs)}")
    if missing_pvs:
        reasons.append(f"Missing PV(s) in VG: {', '.join(missing_pvs)}")
    if mismatches > 0:
        reasons.append(f"{mismatches} RAID mismatch(es)")

    is_rebuilding = sync_action in {"recover", "resync", "repair", "reshape"}
    if is_rebuilding:
        pct_str = f" ({sync_pct:.1f}%)" if isinstance(sync_pct, (int, float)) else ""
        reasons.append(f"{sync_action} in progress{pct_str}")

    is_degraded = (
        raw_health in {"partial", "refresh needed", "mismatches exist"}
        or (len(lv_attr) >= 9 and lv_attr[8] == "p")
        or bool(faulty_devs)
        or bool(missing_pvs)
    )
    if is_degraded and raw_health != "mismatches exist":
        status = "rebuilding" if is_rebuilding else "degraded"
        label = "Degraded (Rebuilding)" if is_rebuilding else "Degraded"
    elif is_rebuilding:
        status, label = "rebuilding", "Rebuilding"
    elif mismatches > 0 or raw_health == "mismatches exist":
        status, label = "warning", "Warning"
    else:
        status = "healthy"
        label = (
            "Healthy (No Redundancy)"
            if raid_type in {"raid0", "raid0_meta", "striped"}
            else "Healthy"
        )

    return {
        "health_status": status,
        "health_label": label,
        "health_reasons": reasons,
        "faulty_members": faulty_devs or missing_pvs,
    }


# ---------------------------------------------------------------------------
# Predictive Disk Health (SMART / NVMe) with 30-Min & Boot-Aware Caching
# ---------------------------------------------------------------------------


def read_system_boot_id(
    boot_id_path: Path = Path("/proc/sys/kernel/random/boot_id"),
) -> str:
    """Return the kernel boot UUID (changes on every NAS reboot)."""
    return nc.read_text_safe(boot_id_path).strip() or "unknown-boot"


def parse_smartctl_json(
    raw_stdout: str,
    device: str,
    returncode: int = 0,
) -> dict[str, Any]:
    """
    Parse `smartctl -j -H -A -i <device>` JSON output into a normalized health record.

    Note: `smartctl` uses a bitmask exit code (e.g. bit 3 = disk failing, bit 4 = prefail),
    so non-zero exit codes often contain valid JSON with critical failure details.
    """
    base: dict[str, Any] = {
        "device": device,
        "model": "",
        "serial": "",
        "protocol": "unknown",
        "smart_supported": False,
        "smart_enabled": False,
        "smart_passed": None,
        "temperature_c": None,
        "power_on_hours": None,
        "health_status": "unavailable",
        "health_label": "Unavailable",
        "warnings": [],
        "indicators": {},
        "returncode": returncode,
        "error": "",
    }
    if not raw_stdout or not raw_stdout.strip():
        base["error"] = f"smartctl produced no output (exit {returncode})"
        return base

    try:
        data = json.loads(raw_stdout)
    except Exception as exc:
        base["error"] = f"Invalid smartctl JSON: {exc}"
        return base

    if not isinstance(data, dict):
        base["error"] = "Unexpected smartctl JSON root"
        return base

    dev_info = data.get("device") if isinstance(data.get("device"), dict) else {}
    proto = str(dev_info.get("protocol") or dev_info.get("type") or "unknown").lower()
    base["protocol"] = proto
    base["model"] = str(data.get("model_name") or data.get("scsi_model_name") or "").strip()
    base["serial"] = str(data.get("serial_number") or "").strip()

    smart_support = data.get("smart_support") if isinstance(data.get("smart_support"), dict) else {}
    base["smart_supported"] = bool(smart_support.get("available"))
    base["smart_enabled"] = bool(smart_support.get("enabled"))

    smart_status = data.get("smart_status") if isinstance(data.get("smart_status"), dict) else {}
    if "passed" in smart_status and smart_status["passed"] is not None:
        base["smart_passed"] = bool(smart_status["passed"])
        if not base["smart_supported"]:
            base["smart_supported"] = True
            base["smart_enabled"] = True

    temp_obj = data.get("temperature") if isinstance(data.get("temperature"), dict) else {}
    if isinstance(temp_obj.get("current"), (int, float)):
        base["temperature_c"] = int(temp_obj["current"])

    poh_obj = data.get("power_on_time") if isinstance(data.get("power_on_time"), dict) else {}
    if isinstance(poh_obj.get("hours"), (int, float)):
        base["power_on_hours"] = int(poh_obj["hours"])

    # Capture smartctl messages if device open failed
    sc_msgs = []
    sc_meta = data.get("smartctl") if isinstance(data.get("smartctl"), dict) else {}
    for msg in sc_meta.get("messages") or []:
        if isinstance(msg, dict) and msg.get("string"):
            sc_msgs.append(str(msg["string"]).strip())

    warnings: list[str] = []
    failing = False
    warning = False
    indicators: dict[str, int] = {}

    if base["smart_passed"] is False:
        failing = True
        warnings.append("SMART overall health assessment FAILED — replace disk immediately")

    # Parse SATA/ATA SMART attribute table
    ata_table = (
        data.get("ata_smart_attributes", {}).get("table")
        if isinstance(data.get("ata_smart_attributes"), dict)
        else None
    )
    if isinstance(ata_table, list):
        attr_by_id: dict[int, int] = {}
        for row in ata_table:
            if not isinstance(row, dict):
                continue
            aid = _parse_int_safe(row.get("id"))
            raw_obj = row.get("raw") if isinstance(row.get("raw"), dict) else {}
            raw_val = _parse_int_safe(raw_obj.get("value"))
            if aid is not None and raw_val is not None:
                attr_by_id[aid] = raw_val

        reallocated = attr_by_id.get(5, 0)
        uncorrect = attr_by_id.get(187, 0)
        cmd_timeout = attr_by_id.get(188, 0)
        pending = attr_by_id.get(197, 0)
        offline_unc = attr_by_id.get(198, 0)
        crc_err = attr_by_id.get(199, 0)

        # Keep lower 16 bits for multi-word raw values like Command_Timeout if huge
        if cmd_timeout > 0xFFFF:
            cmd_timeout = cmd_timeout & 0xFFFF

        indicators.update(
            {
                "reallocated_sectors": reallocated,
                "reported_uncorrect": uncorrect,
                "command_timeout": cmd_timeout,
                "current_pending_sectors": pending,
                "offline_uncorrectable": offline_unc,
                "udma_crc_errors": crc_err,
            }
        )

        if pending > 0:
            if pending >= 10 or offline_unc > 0:
                failing = True
            else:
                warning = True
            warnings.append(f"{pending} current pending sector(s) — unreadable sectors detected")
        if offline_unc > 0:
            failing = True
            warnings.append(f"{offline_unc} offline uncorrectable sector(s) — disk surface failing")
        if reallocated > 0:
            if reallocated >= 50:
                failing = True
            else:
                warning = True
            warnings.append(f"{reallocated} reallocated sector(s)")
        if uncorrect > 0:
            warning = True
            warnings.append(f"{uncorrect} reported uncorrectable error(s)")
        if crc_err > 0:
            warning = True
            warnings.append(f"{crc_err} UDMA CRC error(s) — check SATA cable/backplane")

    # Parse NVMe SMART health log
    nvme_log = data.get("nvme_smart_health_information_log")
    if isinstance(nvme_log, dict):
        crit_warn = _parse_int_safe(nvme_log.get("critical_warning")) or 0
        media_err = _parse_int_safe(nvme_log.get("media_errors")) or 0
        avail_spare = _parse_int_safe(nvme_log.get("available_spare"))
        spare_thresh = _parse_int_safe(nvme_log.get("available_spare_threshold"))
        pct_used = _parse_int_safe(nvme_log.get("percentage_used"))
        if base["temperature_c"] is None and isinstance(nvme_log.get("temperature"), (int, float)):
            base["temperature_c"] = int(nvme_log["temperature"])
        if base["power_on_hours"] is None and isinstance(nvme_log.get("power_on_hours"), (int, float)):
            base["power_on_hours"] = int(nvme_log["power_on_hours"])

        indicators["critical_warning"] = crit_warn
        indicators["media_errors"] = media_err
        if avail_spare is not None:
            indicators["available_spare"] = avail_spare
        if pct_used is not None:
            indicators["percentage_used"] = pct_used

        if crit_warn > 0:
            failing = True
            warnings.append(f"NVMe critical warning flag (0x{crit_warn:x}) — replace SSD")
        if media_err > 0:
            failing = True
            warnings.append(f"{media_err} NVMe media/integrity error(s)")
        if avail_spare is not None and spare_thresh is not None and avail_spare <= spare_thresh:
            failing = True
            warnings.append(f"NVMe available spare ({avail_spare}%) at/below threshold ({spare_thresh}%)")
        if pct_used is not None and pct_used >= 90:
            warning = True
            warnings.append(f"NVMe wear at {pct_used}%")

    # Temperature check
    temp_c = base["temperature_c"]
    if temp_c is not None:
        if temp_c >= 70:
            failing = True
            warnings.append(f"Critical drive temperature ({temp_c}°C)")
        elif temp_c >= 58:
            warning = True
            warnings.append(f"High drive temperature ({temp_c}°C)")

    base["indicators"] = indicators
    base["warnings"] = warnings

    if base["smart_passed"] is None and not indicators:
        base["health_status"] = "unavailable"
        base["health_label"] = "Unavailable"
        if sc_msgs:
            base["error"] = "; ".join(sc_msgs[:2])
    elif failing:
        base["health_status"] = "failing"
        base["health_label"] = "Failing"
    elif warning:
        base["health_status"] = "warning"
        base["health_label"] = "Warning"
    else:
        base["health_status"] = "healthy"
        base["health_label"] = "Healthy"

    return base


def query_disk_smart(device: str, timeout: int = 15) -> dict[str, Any]:
    """Run `smartctl -j -H -A -i <device>` and return parsed health metrics."""
    if not shutil.which("smartctl"):
        return {
            "device": device,
            "model": "",
            "serial": "",
            "protocol": "unknown",
            "smart_supported": False,
            "smart_enabled": False,
            "smart_passed": None,
            "temperature_c": None,
            "power_on_hours": None,
            "health_status": "unavailable",
            "health_label": "smartctl missing",
            "warnings": [],
            "indicators": {},
            "returncode": 127,
            "error": "smartmontools (smartctl) is not installed on this host.",
        }
    try:
        res = nc.run_capture(["smartctl", "-j", "-H", "-A", "-i", device], timeout=timeout)
    except subprocess.TimeoutExpired:
        return {
            "device": device,
            "model": "",
            "serial": "",
            "protocol": "unknown",
            "smart_supported": False,
            "smart_enabled": False,
            "smart_passed": None,
            "temperature_c": None,
            "power_on_hours": None,
            "health_status": "warning",
            "health_label": "SMART timeout",
            "warnings": [f"smartctl timed out after {timeout}s (disk may be unresponsive or sleeping)"],
            "indicators": {},
            "returncode": 124,
            "error": f"smartctl timed out after {timeout}s for {device}.",
        }
    except OSError as exc:
        return {
            "device": device,
            "model": "",
            "serial": "",
            "protocol": "unknown",
            "smart_supported": False,
            "smart_enabled": False,
            "smart_passed": None,
            "temperature_c": None,
            "power_on_hours": None,
            "health_status": "unavailable",
            "health_label": "SMART error",
            "warnings": [],
            "indicators": {},
            "returncode": 1,
            "error": f"smartctl invocation failed for {device}: {exc}",
        }
    return parse_smartctl_json(res.stdout, device, returncode=res.returncode)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                os.fchmod(fh.fileno(), 0o644)
                json.dump(payload, fh, indent=2)
                fh.write("\n")
            os.replace(tmp_name, path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    except OSError:
        # Non-fatal if cache directory is read-only (e.g. non-admin read)
        pass


def collect_smart_health_cached(
    disks: Sequence[Mapping[str, Any]],
    *,
    cache_file: Path = DEFAULT_SMART_CACHE_FILE,
    ttl_sec: int = DEFAULT_SMART_CACHE_TTL_SEC,
    force: bool = False,
    now: float | None = None,
    boot_id: str | None = None,
    smart_runner: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Collect SMART/NVMe health for all physical disks, polling at most once per `ttl_sec`
    (default 30 minutes) OR once after a NAS reboot (detected via kernel `boot_id`).
    """
    now_ts = float(time.time() if now is None else now)
    cur_boot_id = boot_id if boot_id is not None else read_system_boot_id()
    smartctl_avail = bool(shutil.which("smartctl")) if smart_runner is None else True
    disk_names = [
        str(d.get("name") or "").strip()
        for d in disks
        if str(d.get("name") or "").strip()
    ]

    cached_data: dict[str, Any] | None = None
    if not force and cache_file.exists():
        try:
            loaded = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cached_data = loaded
        except Exception:
            cached_data = None

    if cached_data is not None:
        c_boot = str(cached_data.get("boot_id") or "")
        c_checked = float(cached_data.get("checked_at") or 0.0)
        c_disks = cached_data.get("disks") if isinstance(cached_data.get("disks"), dict) else {}
        age = max(0.0, now_ts - c_checked)
        same_boot = (c_boot == cur_boot_id)
        all_present = all(dn in c_disks for dn in disk_names)
        if same_boot and age < ttl_sec and all_present:
            return {
                "checked_at": c_checked,
                "boot_id": cur_boot_id,
                "ttl_sec": ttl_sec,
                "cached": True,
                "boot_fresh": False,
                "age_sec": int(age),
                "next_check_in_sec": max(0, int(ttl_sec - age)),
                "smartctl_available": bool(cached_data.get("smartctl_available", smartctl_avail)),
                "disks": {dn: c_disks[dn] for dn in disk_names},
            }

    runner = smart_runner or query_disk_smart
    fresh_disks: dict[str, dict[str, Any]] = {}
    if smart_runner is None and len(disk_names) > 1:
        from concurrent.futures import ThreadPoolExecutor

        max_workers = min(6, len(disk_names))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {dn: pool.submit(runner, dn) for dn in disk_names}
            for dn in disk_names:
                fresh_disks[dn] = futures[dn].result()
    else:
        for dn in disk_names:
            fresh_disks[dn] = runner(dn)

    boot_fresh = (
        cached_data is None
        or str(cached_data.get("boot_id") or "") != cur_boot_id
    )
    payload = {
        "checked_at": now_ts,
        "boot_id": cur_boot_id,
        "ttl_sec": ttl_sec,
        "smartctl_available": smartctl_avail,
        "disks": fresh_disks,
    }
    _atomic_write_json(cache_file, payload)

    return {
        "checked_at": now_ts,
        "boot_id": cur_boot_id,
        "ttl_sec": ttl_sec,
        "cached": False,
        "boot_fresh": boot_fresh and not force,
        "age_sec": 0,
        "next_check_in_sec": int(ttl_sec),
        "smartctl_available": smartctl_avail,
        "disks": fresh_disks,
    }


def collect_storage_health(
    inv: Mapping[str, Any],
    *,
    cache_file: Path = DEFAULT_SMART_CACHE_FILE,
    ttl_sec: int = DEFAULT_SMART_CACHE_TTL_SEC,
    force_smart: bool = False,
    now: float | None = None,
    boot_id: str | None = None,
    smart_runner: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Combine real-time RAID health (MD RAID + LVM RAID) with 30-min/boot-cached
    SMART predictive disk health.
    """
    disks = list(inv.get("disks") or [])
    pvs = list(inv.get("pvs") or [])
    vgs = list(inv.get("vgs") or [])
    lvs = list(inv.get("lvs") or [])
    md_arrays = list(inv.get("md_arrays") or [])
    zfs_pools = list((inv.get("zfs") or {}).get("pools") or [])

    # 1. Unified RAID / ZFS Pool health list (MD RAID + LVM RAID + OpenZFS pools)
    raid_entries: list[dict[str, Any]] = []
    for zp in zfs_pools:
        all_members: list[dict[str, Any]] = []
        active_cnt = 0
        failed_cnt = 0
        spare_cnt = 0
        for vdev in zp.get("vdevs") or []:
            v_kind = str(vdev.get("kind") or "data")
            for mem in vdev.get("members") or []:
                st_u = str(mem.get("state") or "ONLINE").upper()
                is_f = st_u not in {"ONLINE", "AVAIL"}
                if v_kind == "spares":
                    spare_cnt += 1
                elif is_f:
                    failed_cnt += 1
                else:
                    active_cnt += 1
                all_members.append({
                    "device": str(mem.get("canonical_device") or mem.get("device") or ""),
                    "state": f"{st_u} ({v_kind})",
                    "is_spare": v_kind == "spares",
                    "is_faulty": is_f,
                    "errors": int(mem.get("read_errors") or 0)
                    + int(mem.get("write_errors") or 0)
                    + int(mem.get("cksum_errors") or 0),
                })
        raid_entries.append(
            {
                "kind": "zfs",
                "name": f"zpool:{zp.get('name')}",
                "vg_name": f"zfs:{zp.get('name')}",
                "raid_level": str(zp.get("topology") or "zfs"),
                "state": str(zp.get("health") or zp.get("state") or "UNKNOWN"),
                "active_devices": active_cnt,
                "raid_devices": active_cnt + failed_cnt,
                "failed_devices": failed_cnt,
                "spare_devices": spare_cnt,
                "mismatch_cnt": int(zp.get("total_cksum_errors") or 0),
                "sync_action": (
                    "resilver"
                    if zp.get("resilver_active")
                    else ("scrub" if zp.get("scrub_active") else "")
                ),
                "sync_percent": zp.get("scan_percent"),
                "members": all_members,
                "health_status": str(zp.get("health_status") or "healthy"),
                "health_label": str(zp.get("health_label") or "Healthy"),
                "health_reasons": list(zp.get("health_reasons") or []),
                "faulty_members": list(zp.get("faulty_members") or []),
            }
        )
    for md in md_arrays:
        h = classify_md_raid_health(md)
        raid_entries.append(
            {
                "kind": "mdraid",
                "name": str(md.get("name") or ""),
                "vg_name": str(md.get("vg_name") or ""),
                "raid_level": str(md.get("raid_level") or "md"),
                "state": str(md.get("state") or ""),
                "active_devices": int(md.get("active_devices") or 0),
                "raid_devices": int(md.get("raid_devices") or 0),
                "failed_devices": int(md.get("failed_devices") or 0),
                "spare_devices": int(md.get("spare_devices") or 0),
                "mismatch_cnt": md.get("mismatch_cnt"),
                "sync_action": str(md.get("sync_action") or ""),
                "sync_percent": md.get("sync_percent"),
                "members": list(md.get("members") or []),
                **h,
            }
        )

    for lv in lvs:
        if not lv.get("raid_type"):
            continue
        h = classify_lvm_raid_health(lv, pvs=pvs)
        rm = list(lv.get("raid_members") or [])
        total_legs = len(rm) or int(lv.get("stripes") or 0)
        faulty_legs = sum(1 for m in rm if m.get("is_faulty"))
        raid_entries.append(
            {
                "kind": "lvm-raid",
                "name": f"{lv.get('vg_name')}/{lv.get('lv_name')}",
                "vg_name": str(lv.get("vg_name") or ""),
                "raid_level": str(lv.get("raid_type") or ""),
                "state": str(lv.get("raid_health") or "ok"),
                "active_devices": max(0, total_legs - faulty_legs),
                "raid_devices": total_legs,
                "failed_devices": faulty_legs,
                "spare_devices": 0,
                "mismatch_cnt": lv.get("raid_mismatches"),
                "sync_action": str(lv.get("raid_sync_action") or ""),
                "sync_percent": lv.get("raid_sync_percent"),
                "members": rm,
                **h,
            }
        )

    # Compute overall RAID severity
    severity_rank = {"failed": 5, "inactive": 4, "degraded": 3, "rebuilding": 2, "warning": 1, "healthy": 0}
    if not raid_entries:
        overall_raid_status = "none"
        overall_raid_label = "No RAID Arrays"
    else:
        worst = max(raid_entries, key=lambda r: severity_rank.get(str(r.get("health_status")), 0))
        overall_raid_status = str(worst["health_status"])
        overall_raid_label = {
            "failed": "Failed",
            "inactive": "Inactive",
            "degraded": "Degraded",
            "rebuilding": "Rebuilding",
            "warning": "Warning",
            "healthy": "Healthy",
        }.get(overall_raid_status, overall_raid_status.title())

    # 2. Map physical disks to VG/ZFS/RAID roles
    vg_disks = resolve_vg_backing_disks(vgs, pvs, md_arrays, disks, zfs_pools=zfs_pools)
    roles_by_disk: dict[str, list[str]] = {}
    vgs_by_disk: dict[str, list[str]] = {}
    for item in vg_disks:
        dn = item["disk_name"]
        vg_n = item["vg_name"]
        vgs_by_disk.setdefault(dn, [])
        if vg_n not in vgs_by_disk[dn]:
            vgs_by_disk[dn].append(vg_n)
        role_txt = f"{vg_n} ({item['role']})"
        roles_by_disk.setdefault(dn, [])
        if role_txt not in roles_by_disk[dn]:
            roles_by_disk[dn].append(role_txt)

    # Also detect RAID faulty status per physical disk
    raid_faulty_by_disk: dict[str, list[str]] = {}
    for re_item in raid_entries:
        for fm in re_item.get("faulty_members") or []:
            fm_ids: set[str] = set()
            for tok in str(fm or "").split(","):
                cleaned_tok = re.sub(r"\([^)]*\)$", "", tok.strip()).strip()
                if cleaned_tok:
                    fm_ids |= nc.canonical_dev_identities(cleaned_tok)
            if not fm_ids:
                continue
            for d in disks:
                d_name = str(d.get("name") or "")
                d_ids = nc.canonical_dev_identities(d_name)
                for p in d.get("partitions") or []:
                    d_ids |= nc.canonical_dev_identities(str(p.get("name") or ""))
                if fm_ids & d_ids:
                    raid_faulty_by_disk.setdefault(d_name, []).append(
                        f"Faulty in {re_item['name']} ({re_item['raid_level'].upper()})"
                    )

    # 3. Cached SMART / NVMe predictive health
    smart_result = collect_smart_health_cached(
        disks,
        cache_file=cache_file,
        ttl_sec=ttl_sec,
        force=force_smart,
        now=now,
        boot_id=boot_id,
        smart_runner=smart_runner,
    )
    smart_map = smart_result.get("disks") or {}

    disk_health_rows: list[dict[str, Any]] = []
    failing_disks: list[str] = []
    for d in disks:
        d_name = str(d.get("name") or "")
        if not d_name:
            continue
        sm_info = dict(smart_map.get(d_name) or {})
        raid_faults = raid_faulty_by_disk.get(d_name, [])
        warnings = list(sm_info.get("warnings") or [])
        for rf in raid_faults:
            if rf not in warnings:
                warnings.insert(0, rf)

        status = str(sm_info.get("health_status") or "unavailable")
        label = str(sm_info.get("health_label") or "Unavailable")
        if raid_faults:
            status = "failing"
            label = "Failing (RAID Fault)"

        if status in {"failing", "warning"}:
            failing_disks.append(d_name)

        disk_health_rows.append(
            {
                "device": d_name,
                "kname": str(d.get("kname") or Path(d_name).name),
                "media": str(d.get("media") or "hdd"),
                "size_bytes": int(d.get("size_bytes") or 0),
                "model": str(sm_info.get("model") or d.get("model") or ""),
                "serial": str(sm_info.get("serial") or d.get("serial") or ""),
                "vgs": vgs_by_disk.get(d_name, []),
                "roles": roles_by_disk.get(d_name, []),
                "in_vg": bool(vgs_by_disk.get(d_name)),
                "protocol": str(sm_info.get("protocol") or "unknown"),
                "smart_supported": bool(sm_info.get("smart_supported")),
                "smart_passed": sm_info.get("smart_passed"),
                "temperature_c": sm_info.get("temperature_c"),
                "power_on_hours": sm_info.get("power_on_hours"),
                "health_status": status,
                "health_label": label,
                "warnings": warnings,
                "indicators": dict(sm_info.get("indicators") or {}),
                "error": str(sm_info.get("error") or ""),
            }
        )

    return {
        "overall_raid_status": overall_raid_status,
        "overall_raid_label": overall_raid_label,
        "raid_arrays": raid_entries,
        "disk_health": disk_health_rows,
        "failing_disks": failing_disks,
        "smart_cache": {
            "checked_at": smart_result.get("checked_at"),
            "boot_id": smart_result.get("boot_id"),
            "ttl_sec": smart_result.get("ttl_sec"),
            "cached": bool(smart_result.get("cached")),
            "boot_fresh": bool(smart_result.get("boot_fresh")),
            "age_sec": int(smart_result.get("age_sec") or 0),
            "next_check_in_sec": int(smart_result.get("next_check_in_sec") or 0),
            "smartctl_available": bool(smart_result.get("smartctl_available")),
        },
    }
