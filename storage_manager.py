#!/usr/bin/env python3
"""
Disk, Partition, LVM RAID, LVM Cache & Mount-Point Management (`storage_manager.py`)
====================================================================================
Backend storage primitives used by the Cockpit Disk Management UI (`nas_cockpit_api.py`):

  - Block device, partition, filesystem, and LVM (PV / VG / LV / RAID / Cache)
    discovery via `lsblk`, `pvs`, `vgs`, `lvs`, and `/proc/mounts`.
  - Strict safety checks preventing destructive operations on the OS/root/boot/swap
    disks, mounted filesystems, active device-mapper holders, or open LVs.
  - GPT / MBR partitioning and formatting (`ext4`, `ntfs` quick-format with
    Microsoft Basic Data GUID, including inside LVM thin LVs via `kpartx`).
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

from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any

if os.geteuid() == 0:
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import nas_common as nc
import update_all_games as uag

# GPT partition type GUIDs
GPT_GUID_MS_BASIC_DATA = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7"
GPT_GUID_LINUX_FS = "0FC63DAF-8483-4772-8E79-3D69D8477DE4"
GPT_GUID_LINUX_LVM = "E6D6D379-F507-44C2-A23C-238F2A3DF928"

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
    norm_str = os.path.normpath(cleaned)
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
    norm_str = os.path.normpath(cleaned)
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
        "wipefs",
        "partprobe",
        "kpartx",
        "pvs",
        "vgs",
        "lvs",
        "pvcreate",
        "vgcreate",
        "lvcreate",
        "lvconvert",
        "mkfs.ext4",
        "mkfs.ntfs",
        "thin_check",
        "cache_check",
    )
    return {name: bool(shutil.which(name)) for name in tools}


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


def _is_protected_mount(mnt: str) -> bool:
    if not mnt:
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


def _extract_cache_metrics(row: Mapping[str, Any]) -> dict[str, Any] | None:
    total_blocks = _parse_int_safe(row.get("cache_total_blocks"))
    used_blocks = _parse_int_safe(row.get("cache_used_blocks"))
    dirty_blocks = _parse_int_safe(row.get("cache_dirty_blocks"))
    read_hits = _parse_int_safe(row.get("cache_read_hits"))
    read_misses = _parse_int_safe(row.get("cache_read_misses"))
    write_hits = _parse_int_safe(row.get("cache_write_hits"))
    write_misses = _parse_int_safe(row.get("cache_write_misses"))
    cache_mode = str(row.get("cache_mode") or "").strip()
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

    return {
        "type": "writecache" if segtype == "writecache" else "cache",
        "mode": cache_mode or ("writeback" if segtype == "writecache" else "writethrough"),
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
                "raid_mismatch_count,lv_health_status,stripes,stripe_size,"
                "cache_mode,cache_total_blocks,cache_used_blocks,cache_dirty_blocks,"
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
                raid_health = str(sub.get("lv_health_status") or "").strip() or raid_health
                raid_sync_pct = _parse_float_safe(sub.get("copy_percent")) or raid_sync_pct
                raid_sync_action = str(sub.get("raid_sync_action") or "").strip() or raid_sync_action
                raid_mismatches = (
                    _parse_int_safe(sub.get("raid_mismatch_count"))
                    if raid_mismatches is None
                    else raid_mismatches
                )
                stripes = _parse_int_safe(sub.get("stripes")) or stripes

        cache_pool_lv = ""
        if cache_info is not None:
            if is_thinpool:
                tdata_sub = internal_by_key.get((vg_name, f"{raw_name}_tdata"))
                if tdata_sub is not None:
                    cache_pool_lv = str(tdata_sub.get("pool_lv") or "").strip().strip("[]")
            if not cache_pool_lv:
                cache_pool_lv = pool_lv if primary_seg in {"cache", "writecache"} else ""
            cache_info["cache_lv"] = cache_pool_lv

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
                "pool_lv": pool_lv if is_thin else "",
                "origin": origin if not origin.endswith("_corig") else "",
                "is_active": is_active,
                "is_open": is_open,
                "data_percent": _parse_float_safe(item.get("data_percent")),
                "metadata_percent": _parse_float_safe(item.get("metadata_percent")),
                "cached": cache_info is not None,
                "cache": cache_info,
                "devices": ", ".join(item.get("_devices_list") or []),
            }
        )
    return visible


def query_block_devices(pvs: Sequence[Mapping[str, Any]] | None = None) -> list[dict[str, Any]]:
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
                "FSTYPE,LABEL,UUID,PARTTYPE,PARTLABEL,MOUNTPOINT,MOUNTPOINTS"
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
        matched_pv = _match_pv(dev_name) if dev_name else None
        vgs: list[str] = []
        if matched_pv and matched_pv.get("vg_name"):
            vgs.append(str(matched_pv["vg_name"]))
        has_holders = node_type not in {"disk", "part"}

        for child in node.get("children") or []:
            if not isinstance(child, Mapping):
                continue
            sub = _inspect_subtree(child)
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
        }

    disks: list[dict[str, Any]] = []
    for raw_disk in raw_devs:
        if not isinstance(raw_disk, Mapping):
            continue
        dtype = str(raw_disk.get("type") or "").strip().lower()
        dname = str(raw_disk.get("name") or "").strip()
        base = Path(dname).name.lower()
        if dtype != "disk" or not dname or base.startswith(_SKIP_DISK_PREFIXES):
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
            if cro:
                c_reasons.append("Read-only")

            holders_names = [
                str(gc.get("name") or "").strip()
                for gc in (child.get("children") or [])
                if isinstance(gc, Mapping) and gc.get("name")
            ]

            partitions.append(
                {
                    "name": cname,
                    "kname": str(child.get("kname") or ""),
                    "size_bytes": _parse_int_safe(child.get("size")) or 0,
                    "fstype": str(child.get("fstype") or "").strip(),
                    "label": str(child.get("label") or "").strip(),
                    "partlabel": str(child.get("partlabel") or "").strip(),
                    "parttype": str(child.get("parttype") or "").strip(),
                    "uuid": str(child.get("uuid") or "").strip(),
                    "mounts": csub["mounts"],
                    "holders": holders_names,
                    "is_pv": cpv is not None,
                    "vg_name": str(cpv.get("vg_name") or "") if cpv else "",
                    "media": media,
                    "protected": bool(csub["system_mounts"]) or is_system,
                    "in_use": bool(c_reasons),
                    "reasons": c_reasons,
                    "can_format": not bool(c_reasons) and not is_system,
                    "can_pvcreate": not bool(c_reasons) and not is_system,
                }
            )

        disk_pv = disk_sub["pv"]
        disks.append(
            {
                "name": dname,
                "kname": str(raw_disk.get("kname") or ""),
                "size_bytes": _parse_int_safe(raw_disk.get("size")) or 0,
                "model": str(raw_disk.get("model") or "").strip(),
                "serial": str(raw_disk.get("serial") or "").strip(),
                "tran": str(raw_disk.get("tran") or "").strip(),
                "media": media,
                "rotational": media == "hdd",
                "removable": _parse_bool_lsblk(raw_disk.get("rm")),
                "readonly": ro,
                "fstype": str(raw_disk.get("fstype") or "").strip(),
                "label": str(raw_disk.get("label") or "").strip(),
                "uuid": str(raw_disk.get("uuid") or "").strip(),
                "mounts": disk_sub["mounts"],
                "is_pv": disk_pv is not None,
                "vg_name": str(disk_pv.get("vg_name") or "") if disk_pv else "",
                "vgs": disk_sub["vgs"],
                "protected": is_system,
                "in_use": in_use,
                "reasons": reasons,
                "can_partition": not in_use and not is_system,
                "can_pvcreate": not in_use and not is_system and len(partitions) == 0,
                "partitions": partitions,
            }
        )

    return disks


def parse_proc_mounts(proc_mounts_path: Path = Path("/proc/mounts")) -> list[dict[str, str]]:
    txt = nc.read_text_safe(proc_mounts_path)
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


def collect_storage_inventory(
    *,
    env_file: Path | None = None,
    watcher_config: Path | None = None,
    fstab_path: Path = Path("/etc/fstab"),
) -> dict[str, Any]:
    """Return full block-device, LVM, cache, RAID, and configured path inventory."""
    tools = detect_host_tools()
    pvs = query_pvs()
    vgs = query_vgs()
    lvs = query_lvs()
    disks = query_block_devices(pvs=pvs)

    # Enrich PVs with media type (nvme/ssd/hdd) and model from lsblk
    media_by_canon: dict[str, tuple[str, str]] = {}
    for d in disks:
        d_media = str(d.get("media") or "hdd")
        d_model = str(d.get("model") or "")
        for alias in nc.canonical_dev_identities(d["name"]):
            media_by_canon[alias] = (d_media, d_model)
        for part in d.get("partitions") or []:
            for alias in nc.canonical_dev_identities(part["name"]):
                media_by_canon[alias] = (d_media, d_model)

    for pv in pvs:
        pv_media = "unknown"
        pv_model = ""
        for alias in nc.canonical_dev_identities(pv["pv_name"]):
            if alias in media_by_canon:
                pv_media, pv_model = media_by_canon[alias]
                break
        pv["media"] = pv_media
        pv["is_fast"] = pv_media in {"nvme", "ssd"}
        pv["model"] = pv_model

    # Summarize PV media breakdown per VG
    pvs_by_vg: dict[str, list[dict[str, Any]]] = {}
    for pv in pvs:
        if pv.get("vg_name"):
            pvs_by_vg.setdefault(pv["vg_name"], []).append(pv)
    for vg in vgs:
        vg_pvs = pvs_by_vg.get(vg["vg_name"], [])
        vg["fast_pv_count"] = sum(1 for item in vg_pvs if item.get("is_fast"))
        vg["hdd_pv_count"] = sum(1 for item in vg_pvs if item.get("media") == "hdd")
        vg["pv_names"] = [item["pv_name"] for item in vg_pvs]

    target_env = nc.get_dotenv_path(env_file)
    dotenv_vals = nc.parse_env_file(target_env) if target_env else {}
    watcher_vals = nc.parse_env_file(watcher_config) if watcher_config and watcher_config.is_file() else {}

    vg_cfg = nc.resolve_default_vg(env_file=env_file)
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

    proc_mounts = parse_proc_mounts()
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
                f"filesystem ({staging_mount_info.get('fstype')}); use ext4/xfs to avoid SteamCMD NTFS scan stalls."
            )
        free_b = staging_mount_info.get("free_bytes")
        if isinstance(free_b, int) and free_b < 20 * 1024**3:
            path_warnings.append(
                f"STEAM_DOWNLOAD_STAGING ({staging_cfg}) has less than 20 GiB free "
                f"({free_b / (1024**3):.1f} GiB available)."
            )

    return {
        "tools": tools,
        "supported_raid_types": [
            {"type": k, **v} for k, v in SUPPORTED_RAID_TYPES.items()
        ],
        "disks": disks,
        "pvs": pvs,
        "vgs": vgs,
        "lvs": lvs,
        "paths": {
            "env_file": str(target_env) if target_env else "",
            "env_file_exists": bool(target_env and target_env.is_file()),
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


def verify_device_safe_for_destructive_op(
    dev_path: str,
    *,
    allow_lvm_lv: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
    lvs: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Confirm `dev_path` is NOT an OS/protected disk/partition, has NO active mounts,
    and is not open/held by active consumers before partitioning, wiping, or formatting.
    """
    cleaned = validate_dev_path(dev_path)
    target_ids = nc.canonical_dev_identities(cleaned)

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
                if part.get("protected") or d.get("protected"):
                    raise StorageError(
                        "PROTECTED_DEVICE",
                        f"Refusing destructive operation on partition {part['name']} on protected disk {d['name']}.",
                        "; ".join(part.get("reasons") or d.get("reasons") or []),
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
        for lv in lv_list:
            lv_ids = nc.clone_dev_identities(lv["vg_name"], lv["lv_name"])
            if target_ids & lv_ids:
                if lv.get("role") == "thin-pool":
                    raise StorageError(
                        "VALIDATION_ERROR",
                        f"Cannot format thin-pool metadata container {lv['vg_name']}/{lv['lv_name']} directly.",
                        "Create or select a thin LV inside the pool instead.",
                    )
                mounted_kids = nc.find_mounted_children(lv["dev_path"])
                if mounted_kids:
                    desc = ", ".join(f"{dev}->{mp}" for dev, mp in mounted_kids)
                    raise StorageError(
                        "DEVICE_BUSY",
                        f"Logical volume {lv['vg_name']}/{lv['lv_name']} is currently mounted ({desc}).",
                    )
                if lv.get("is_open"):
                    raise StorageError(
                        "DEVICE_BUSY",
                        f"Logical volume {lv['vg_name']}/{lv['lv_name']} is currently open (attr={lv.get('lv_attr')}).",
                        "Stop any VM, iSCSI export, or maintenance mount using this volume first.",
                    )
                return {"kind": "lv", "device": lv["dev_path"], "info": dict(lv)}

    raise StorageError(
        "DEVICE_NOT_FOUND",
        f"Block device {cleaned} was not found among eligible physical disks/partitions"
        + (" or LVM logical volumes." if allow_lvm_lv else "."),
    )


# ---------------------------------------------------------------------------
# Partitioning & Formatting (GPT / MBR + NTFS / ext4 / LVM)
# ---------------------------------------------------------------------------


def _first_partition_for_disk(disk_dev: str) -> str:
    """Predict `/dev/sdX1` vs `/dev/nvme0n1p1` / `/dev/mmcblk0p1` partition node."""
    base = Path(disk_dev).name
    sep = "p" if base and base[-1].isdigit() else ""
    return f"{disk_dev}{sep}1"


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


def partition_and_format_device(
    device: str,
    *,
    scheme: str = "gpt-ntfs",
    label: str = "",
    init_game_dirs: bool = False,
    run_as_user: str = "",
    dry_run: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
    lvs: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Create a partition scheme and/or format `device` safely.

    Supported `scheme` presets:
      - `'gpt-ntfs'` : GPT table + 1 MiB-aligned Microsoft Basic Data partition + `mkfs.ntfs -Q`
                       (works on both physical disks and LVM LVs via `kpartx`!).
      - `'gpt-ext4'` : GPT table + 1 MiB-aligned Linux filesystem partition + `mkfs.ext4 -F`.
      - `'gpt-lvm'`  : GPT table + 1 MiB-aligned Linux LVM partition + `pvcreate -y`.
      - `'raw-ntfs'` : Direct `mkfs.ntfs -Q` on an existing partition or LV (no partition table).
      - `'raw-ext4'` : Direct `mkfs.ext4 -F` on an existing partition or LV (no partition table).
    """
    valid_schemes = ("gpt-ntfs", "gpt-ext4", "gpt-lvm", "raw-ntfs", "raw-ext4")
    norm_scheme = (scheme or "").strip().lower()
    if norm_scheme not in valid_schemes:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Unsupported partition/format scheme {scheme!r}. Valid: {', '.join(valid_schemes)}.",
        )

    target = verify_device_safe_for_destructive_op(
        device, allow_lvm_lv=True, disks=disks, lvs=lvs
    )
    kind = target["kind"]  # "disk" | "part" | "lv"
    dev_path = target["device"]
    fs_label = validate_fs_label(label)

    if norm_scheme.startswith("gpt-") and kind == "part":
        raise StorageError(
            "VALIDATION_ERROR",
            f"Cannot write a nested GPT partition table onto partition {dev_path}; use 'raw-ntfs' or 'raw-ext4', or select the whole disk.",
        )

    needs_ntfs = norm_scheme in {"gpt-ntfs", "raw-ntfs"}
    needs_ext4 = norm_scheme in {"gpt-ext4", "raw-ext4"}
    needs_lvm = norm_scheme == "gpt-lvm"

    if not dry_run:
        if norm_scheme.startswith("gpt-"):
            _require_tool("sfdisk", "fdisk")
            if kind == "lv":
                _require_tool("kpartx", "kpartx")
        if needs_ntfs:
            _require_tool("mkfs.ntfs", "ntfs-3g")
        if needs_ext4:
            _require_tool("mkfs.ext4", "e2fsprogs")
        if needs_lvm:
            _require_tool("pvcreate", "lvm2")

    commands: list[str] = []
    sfdisk_script = ""
    if norm_scheme == "gpt-ntfs":
        sfdisk_script = f"label: gpt\nstart=2048, type={GPT_GUID_MS_BASIC_DATA}\n"
    elif norm_scheme == "gpt-ext4":
        sfdisk_script = f"label: gpt\nstart=2048, type={GPT_GUID_LINUX_FS}\n"
    elif norm_scheme == "gpt-lvm":
        sfdisk_script = f"label: gpt\nstart=2048, type={GPT_GUID_LINUX_LVM}\n"

    if shutil.which("wipefs") or dry_run:
        commands.append(format_cmd(["wipefs", "-a", dev_path]))

    if norm_scheme.startswith("gpt-"):
        part_guid = sfdisk_script.splitlines()[1]
        commands.append(
            f"printf 'label: gpt\\n{part_guid}\\n' | {format_cmd(['sfdisk', '--wipe', 'always', dev_path])}"
        )
        if kind == "lv":
            vg_name = target["info"]["vg_name"]
            lv_name = target["info"]["lv_name"]
            part_dev_preview = f"{nc.lv_mapper_path(vg_name, lv_name)}p1"
            commands.append(format_cmd(["kpartx", "-avs", dev_path]))
        else:
            part_dev_preview = _first_partition_for_disk(dev_path)
            if shutil.which("partprobe") or dry_run:
                commands.append(format_cmd(["partprobe", dev_path]))
    else:
        part_dev_preview = dev_path

    if needs_ntfs:
        mkfs_cmd = ["mkfs.ntfs", "-Q", "-F"]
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

    if norm_scheme.startswith("gpt-") and kind == "lv":
        commands.append(format_cmd(["kpartx", "-dvs", dev_path]))

    if dry_run:
        return {
            "dry_run": True,
            "device": dev_path,
            "kind": kind,
            "scheme": norm_scheme,
            "formatted_device": part_dev_preview,
            "commands": commands,
            "detail": f"Dry-run preview for {norm_scheme} on {dev_path}.",
        }

    # Execute destructive sequence safely
    if shutil.which("wipefs"):
        _run_checked(["wipefs", "-a", dev_path], error_code="WIPEFS_FAILED")

    kpartx_mapped = False
    formatted_dev = dev_path
    try:
        if norm_scheme.startswith("gpt-"):
            _run_checked(
                ["sfdisk", "--wipe", "always", dev_path],
                stdin_text=sfdisk_script,
                error_code="PARTITION_FAILED",
            )
            nc.udev_settle()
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
            else:
                if shutil.which("partprobe"):
                    nc.run_capture(["partprobe", dev_path], timeout=30)
                nc.udev_settle()
                formatted_dev = _discover_first_partition_node(dev_path)

        if needs_ntfs:
            mkfs_cmd = ["mkfs.ntfs", "-Q", "-F"]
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
        "commands": commands,
        "detail": f"Configured {dev_path} with {norm_scheme} ({formatted_dev}).",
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

    with tempfile.TemporaryDirectory(prefix="nas-ntfs-init-") as tmp_mnt:
        _run_checked(
            ["mount", "-t", fs_driver, "-o", opts, ntfs_dev, tmp_mnt],
            timeout=60,
            error_code="MOUNT_ERROR",
        )
        try:
            base = Path(tmp_mnt)
            for sub in (
                nc.resolve_default_steam_subdir(),
                nc.resolve_default_hoyo_subdir(),
            ):
                (base / sub).mkdir(parents=True, exist_ok=True)
            nc.run_capture(["sync"], timeout=30)
        finally:
            nc.run_capture(["umount", tmp_mnt], timeout=60)


# ---------------------------------------------------------------------------
# LVM PV / VG / RAID LV / Thin Pool / Cache Operations
# ---------------------------------------------------------------------------


def manage_volume_group(
    vg_name: str,
    devices: Sequence[str],
    *,
    action: str = "create",
    dry_run: bool = False,
    disks: Sequence[Mapping[str, Any]] | None = None,
    pvs: Sequence[Mapping[str, Any]] | None = None,
    vgs: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create a new LVM Volume Group or extend an existing VG with unused disks/partitions."""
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
        raise StorageError("VALIDATION_ERROR", "Select at least one physical disk or partition.")

    vg_list = list(vgs) if vgs is not None else query_vgs()
    existing_vgs = {v["vg_name"] for v in vg_list}
    if norm_action == "create" and norm_vg in existing_vgs:
        raise StorageError("VALIDATION_ERROR", f"Volume Group {norm_vg!r} already exists.")
    if norm_action == "extend" and norm_vg not in existing_vgs:
        raise StorageError("VALIDATION_ERROR", f"Volume Group {norm_vg!r} does not exist.")

    pv_list = list(pvs) if pvs is not None else query_pvs()
    disk_list = list(disks) if disks is not None else query_block_devices(pvs=pv_list)

    pv_by_canon: dict[str, Mapping[str, Any]] = {}
    for pv in pv_list:
        for alias in nc.canonical_dev_identities(pv["pv_name"]):
            pv_by_canon[alias] = pv

    needs_pvcreate: list[str] = []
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
            verify_device_safe_for_destructive_op(dev, allow_lvm_lv=False, disks=disk_list)
            needs_pvcreate.append(dev)

    if not dry_run:
        _require_tool("pvcreate", "lvm2")
        _require_tool("vgcreate" if norm_action == "create" else "vgextend", "lvm2")

    commands: list[str] = []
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
            "commands": commands,
            "detail": f"Dry-run preview to {norm_action} VG {norm_vg}.",
        }

    for dev in needs_pvcreate:
        _run_checked(["pvcreate", "-y", dev], error_code="PVCREATE_FAILED")
    _run_checked(vg_cmd, error_code="VG_OP_FAILED")
    nc.udev_settle()
    return {
        "dry_run": False,
        "action": norm_action,
        "vg": norm_vg,
        "devices": cleaned_devs,
        "commands": commands,
        "detail": f"{'Created' if norm_action == 'create' else 'Extended'} Volume Group {norm_vg} ({', '.join(cleaned_devs)}).",
    }


def _build_raid_type_args(
    raid_type: str,
    available_pv_count: int,
    *,
    stripes: int | None = None,
    stripe_size_kb: int | None = None,
) -> list[str]:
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
        return []

    args = ["--type", norm_raid]
    if norm_raid in {"striped", "raid0", "raid0_meta"}:
        eff_stripes = stripes if stripes is not None else available_pv_count
        if eff_stripes < 2 or eff_stripes > available_pv_count:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Stripe count for {norm_raid} must be between 2 and {available_pv_count} (got {eff_stripes}).",
            )
        args.extend(["-i", str(eff_stripes)])
    elif norm_raid == "raid1":
        args.extend(["-m", "1"])
    elif norm_raid == "raid5":
        eff_stripes = stripes if stripes is not None else (available_pv_count - 1)
        if eff_stripes < 2 or (eff_stripes + 1) > available_pv_count:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Data stripes for raid5 must be between 2 and {available_pv_count - 1} (got {eff_stripes}).",
            )
        args.extend(["-i", str(eff_stripes)])
    elif norm_raid == "raid6":
        eff_stripes = stripes if stripes is not None else (available_pv_count - 2)
        if eff_stripes < 3 or (eff_stripes + 2) > available_pv_count:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Data stripes for raid6 must be between 3 and {available_pv_count - 2} (got {eff_stripes}).",
            )
        args.extend(["-i", str(eff_stripes)])
    elif norm_raid == "raid10":
        eff_stripes = stripes if stripes is not None else (available_pv_count // 2)
        if eff_stripes < 2 or (eff_stripes * 2) > available_pv_count:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Stripes for raid10 (with 2-way mirrors) must be between 2 and {available_pv_count // 2} (got {eff_stripes}).",
            )
        args.extend(["-i", str(eff_stripes), "-m", "1"])

    if stripe_size_kb is not None and norm_raid != "raid1":
        if stripe_size_kb < 4 or stripe_size_kb > 4096 or (stripe_size_kb & (stripe_size_kb - 1)) != 0:
            raise StorageError(
                "VALIDATION_ERROR",
                f"Stripe size must be a power of 2 between 4 and 4096 KiB (got {stripe_size_kb}).",
            )
        args.extend(["-I", f"{stripe_size_kb}k"])

    return args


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
    if norm_fs not in {"none", "gpt-ntfs", "ext4", "ntfs"}:
        raise StorageError(
            "VALIDATION_ERROR",
            f"Unsupported filesystem option {filesystem!r} (expected 'none', 'gpt-ntfs', 'ext4', or 'ntfs').",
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
            raid_args = _build_raid_type_args(
                norm_raid,
                eff_pv_count,
                stripes=stripes,
                stripe_size_kb=stripe_size_kb,
            )
            meta_lv = f"{norm_lv}_meta"
            if meta_lv in existing_lvs:
                raise StorageError(
                    "VALIDATION_ERROR",
                    f"Temporary metadata LV {norm_vg}/{meta_lv} already exists.",
                )
            redundant_meta = norm_raid in {"raid1", "raid5", "raid6", "raid10"} and eff_pv_count >= 2
            meta_raid_args = ["--type", "raid1", "-m", "1"] if redundant_meta else []
            create_cmds = [
                [
                    "lvcreate",
                    "-y",
                    *raid_args,
                    *size_args,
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
        raid_args = _build_raid_type_args(
            raid_type,
            eff_pv_count,
            stripes=stripes,
            stripe_size_kb=stripe_size_kb,
        )
        size_args = build_lvcreate_size_args(size, virtual=False, label="LV size")
        create_cmds = [
            [
                "lvcreate",
                "-y",
                *raid_args,
                *size_args,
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
    try:
        for c in create_cmds:
            _run_checked(c, timeout=180, error_code="LVCREATE_FAILED")
            if c[0] == "lvcreate" and "-n" in c:
                executed_lvs.append(c[c.index("-n") + 1])
        nc.udev_settle()
    except BaseException:
        # Clean up partial multi-step RAID thinpool creation if step 2 or 3 fails
        if len(create_cmds) > 1:
            for created_name in reversed(executed_lvs):
                nc.run_capture(["lvremove", "-y", f"{norm_vg}/{created_name}"], timeout=30)
        raise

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
    dry_run: bool = False,
    lvs: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Safely remove an unused, closed LVM Logical Volume."""
    norm_vg = validate_lvm_name(vg_name, "Volume Group")
    norm_lv = validate_lvm_name(lv_name, "Logical Volume")

    if norm_lv in set(protected_lvs):
        raise StorageError(
            "PROTECTED_LV",
            f"Refusing to delete active configured volume {norm_vg}/{norm_lv}.",
            "Remove it from served clones or switch configured NAS paths before deleting.",
        )

    lv_list = list(lvs) if lvs is not None else query_lvs()
    entry = next(
        (item for item in lv_list if item["vg_name"] == norm_vg and item["lv_name"] == norm_lv),
        None,
    )
    if entry is None:
        raise StorageError("LV_NOT_FOUND", f"Logical Volume {norm_vg}/{norm_lv} was not found.")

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
        desc = ", ".join(f"{dev}->{mp}" for dev, mp in mounted_kids)
        raise StorageError(
            "DEVICE_BUSY",
            f"Logical Volume {norm_vg}/{norm_lv} is currently mounted ({desc}).",
        )
    if entry.get("is_open"):
        raise StorageError(
            "DEVICE_BUSY",
            f"Logical Volume {norm_vg}/{norm_lv} is currently open (attr={entry.get('lv_attr')}).",
        )

    cmd = ["lvremove", "-y", f"{norm_vg}/{norm_lv}"]
    commands = [format_cmd(cmd)]
    if dry_run:
        return {
            "dry_run": True,
            "vg": norm_vg,
            "lv": norm_lv,
            "commands": commands,
            "detail": f"Dry-run preview to remove {norm_vg}/{norm_lv}.",
        }

    _require_tool("lvremove", "lvm2")
    _run_checked(cmd, timeout=60, error_code="LVREMOVE_FAILED")
    nc.udev_settle()
    return {
        "dry_run": False,
        "vg": norm_vg,
        "lv": norm_lv,
        "commands": commands,
        "detail": f"Removed Logical Volume {norm_vg}/{norm_lv}.",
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
    auto_extend_vg: bool = True,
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

    if matched_pv is not None:
        fast_pv_arg = matched_pv["pv_name"]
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
        verify_device_safe_for_destructive_op(fast_dev, allow_lvm_lv=False, disks=disk_list)
        needs_pvcreate = True
        needs_vgextend = True

    if needs_pvcreate:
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

    if dry_run:
        return {
            "dry_run": True,
            "vg": norm_vg,
            "target_lv": norm_target,
            "cache_lv": eff_cache_lv,
            "fast_device": fast_pv_arg,
            "cache_type": norm_type,
            "cache_mode": norm_mode if norm_type == "cache" else "writeback",
            "commands": commands,
            "detail": f"Dry-run preview to attach {norm_type} ({eff_cache_lv} on {fast_pv_arg}) to {norm_vg}/{norm_target}.",
        }

    _require_tool("lvcreate", "lvm2")
    _require_tool("lvconvert", "lvm2")
    if norm_type == "cache" and not shutil.which("cache_check"):
        raise StorageError(
            "TOOL_MISSING",
            "LVM cache metadata tool 'cache_check' is missing. Install package 'thin-provisioning-tools'.",
        )

    if needs_pvcreate:
        _run_checked(["pvcreate", "-y", fast_dev], error_code="PVCREATE_FAILED")
    if needs_vgextend:
        _run_checked(["vgextend", "-y", norm_vg, fast_dev], error_code="VGEXTEND_FAILED")

    _run_checked(create_cache_cmd, timeout=120, error_code="LVCREATE_FAILED")
    try:
        _run_checked(convert_cmd, timeout=180, error_code="LVCONVERT_CACHE_FAILED")
    except BaseException:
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
        "commands": commands,
        "detail": f"Attached {norm_type} ({norm_mode if norm_type == 'cache' else 'writeback'}) using {fast_pv_arg} to {norm_vg}/{norm_target}.",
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
    new_line = f"{spec}\t{norm_mp}\t{fstype}\t{options}\t0\t2"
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
    if any(ch in eff_fs for ch in (" ", "\t", "\n", ",", ";")):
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
            pw = pwd.getpwnam(chown_user)
            os.chown(mp, pw.pw_uid, pw.pw_gid)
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


def save_storage_paths_config(
    env_file: Path,
    *,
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
    Validate and persist NAS mount points, LVM volume identifiers, and subdirectories
    into `.env` atomically.
    """
    updates: dict[str, str | None] = {}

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
