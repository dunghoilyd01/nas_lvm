#!/usr/bin/env python3
"""
OpenZFS Storage Backend & Management Engine (`zfs_backend.py`)
==============================================================
First-class OpenZFS support for NAS Game Updater:
  - Pool discovery, health, scrub/trim/resilver tracking, creation (Stripe,
    Mirror / Striped Mirrors, RAIDZ1/2/3, mixed vdevs, mdadm+ZFS), vdev
    add/remove (L2ARC cache, SLOG log, special metadata, spare), replace,
    offline/online, export/import, and safe destruction.
  - ZVOL & ZFS filesystem dataset lifecycle: thin/sparse ZVOL creation
    (`volblocksize=64k`, `compression=lz4`, `volmode=full|dev`, `sync`,
    `primarycache`, `secondarycache`, `logbias`), live property tuning,
    resizing, NTFS/ext4 formatting (with 64K NTFS cluster alignment),
    native ZFS `STEAM_DOWNLOAD_STAGING` datasets, and safe destruction.
  - Immutable snapshot & clone lifecycle: `@gen_<N>` generation snapshots,
    atomic `@pre-update-*` / `@pre-merge-*` rollback snapshots, instant
    snapshot rollback, clone creation (`volmode=dev`, `sync=disabled`),
    O(1) `written == 0` dirty-clone detection, and automatic snapshot GC.
  - Live ARC & L2ARC telemetry (`/proc/spl/kstat/zfs/arcstats`), live kernel
    parameter tuning (`/sys/module/zfs/parameters/*`) + persistent
    `/etc/modprobe.d/zfs-nas-updater.conf`, Gaming NAS RAM presets, and
    dynamic pre-VM / post-VM `zfs_arc_max` shrink & restore.
  - Guided one-shot ZFS Gaming NAS stack wizard (`setup_zfs_nas_stack`).

Every mutating operation supports `dry_run=True` and returns planned shell
commands (`commands: list[str]`) without modifying host state.
"""

from __future__ import annotations

from datetime import datetime
import errno
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import sys
import tempfile
import time
from typing import Any, Mapping, Sequence

# Avoid writing root-owned __pycache__/*.pyc inside the user's repo when invoked via sudo/systemd
if os.geteuid() == 0:
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import nas_common as nc

# ---------------------------------------------------------------------------
# Constants & Supported Values
# ---------------------------------------------------------------------------

DEFAULT_MODPROBE_CONF = Path("/etc/modprobe.d/zfs-nas-updater.conf")
DEFAULT_ZFS_PARAMS_DIR = Path("/sys/module/zfs/parameters")
DEFAULT_ARCSTATS_PATH = Path("/proc/spl/kstat/zfs/arcstats")
DEFAULT_MEMINFO_PATH = Path("/proc/meminfo")
DEFAULT_DYNAMIC_ARC_STATE = Path("/run/lock/nas-game-updater.zfs-arc.json")
DEFAULT_CONFIGFS_ROOT = Path("/sys/kernel/config/target")

SUPPORTED_ZFS_RAID_TYPES: dict[str, dict[str, Any]] = {
    "stripe": {
        "min_devices": 1,
        "label": "Stripe (RAID 0 — max speed/space, no redundancy)",
        "vdev_keyword": "",
    },
    "mirror": {
        "min_devices": 2,
        "label": "Mirror / Striped Mirrors (RAID 1 / RAID 10 — best ZVOL IOPS, even disks)",
        "vdev_keyword": "mirror",
    },
    "raidz1": {
        "min_devices": 3,
        "label": "RAIDZ1 (RAID 5 — 1-disk redundancy, use volblocksize=64k)",
        "vdev_keyword": "raidz1",
    },
    "raidz2": {
        "min_devices": 4,
        "label": "RAIDZ2 (RAID 6 — 2-disk redundancy)",
        "vdev_keyword": "raidz2",
    },
    "raidz3": {
        "min_devices": 5,
        "label": "RAIDZ3 (3-disk redundancy)",
        "vdev_keyword": "raidz3",
    },
}

SUPPORTED_ZFS_COMPRESSIONS: tuple[str, ...] = (
    "lz4",
    "off",
    "on",
    "zstd-fast-1",
    "zstd-1",
    "zstd-3",
    "zstd",
    "zle",
    "gzip-1",
    "gzip",
)
_ZFS_COMPRESSION_RE = re.compile(
    r"^(?:off|on|lz4|lzjb|zle|zstd|zstd-(?:[1-9]|1[0-9])|zstd-fast-(?:[1-9]\d{0,2}|1000)|gzip|gzip-[1-9])$"
)

SUPPORTED_ZFS_VOLBLOCKSIZES: tuple[str, ...] = ("8k", "16k", "32k", "64k", "128k")
SUPPORTED_ZFS_RECORDSIZES: tuple[str, ...] = ("4k", "8k", "16k", "32k", "64k", "128k", "256k", "512k", "1m")
SUPPORTED_ZFS_SYNC_MODES: tuple[str, ...] = ("standard", "disabled", "always")
SUPPORTED_ZFS_VOLMODES: tuple[str, ...] = ("full", "dev", "default", "none")
SUPPORTED_ZFS_CACHE_MODES: tuple[str, ...] = ("all", "metadata", "none")
SUPPORTED_ZFS_LOGBIAS: tuple[str, ...] = ("latency", "throughput")
SUPPORTED_ZFS_ASHIFTS: tuple[int, ...] = (9, 12, 13)
SUPPORTED_ZFS_CASESENSITIVITY: tuple[str, ...] = ("sensitive", "insensitive", "mixed")
SUPPORTED_ZFS_ATIME: tuple[str, ...] = ("off", "on")

_POOL_RESERVED_NAMES = frozenset({
    "mirror",
    "raidz",
    "raidz1",
    "raidz2",
    "raidz3",
    "draid",
    "draid1",
    "draid2",
    "draid3",
    "spare",
    "spares",
    "log",
    "logs",
    "cache",
    "special",
    "dedup",
})
_POOL_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,63}$")
_DATASET_COMPONENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,126}$")
_SNAP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,126}$")
_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([bBkKmMgGtTpPeE])?(?:i?[bB])?\s*$")
_MODPROBE_PARAM_NAMES = (
    "zfs_arc_max",
    "zfs_arc_min",
    "zfs_compressed_arc_enabled",
    "l2arc_noprefetch",
    "l2arc_write_max",
    "l2arc_write_boost",
    "l2arc_headroom",
    "l2arc_feed_again",
    "l2arc_rebuild_enabled",
    "zfs_txg_timeout",
    "zfs_dirty_data_max",
)

_ZPOOL_LIST_FIELDS = (
    "name,size,alloc,free,cap,frag,dedupratio,health,ashift,autotrim,altroot,guid"
)
_ZPOOL_LIST_FIELDS_FALLBACK = "name,size,alloc,free,cap,frag,dedupratio,health,altroot,guid"

_ZFS_LIST_FIELDS = (
    "name,type,used,avail,refer,volsize,written,origin,guid,createtxg,"
    "mountpoint,mounted,compression,compressratio,volblocksize,volmode,"
    "sync,atime,primarycache,secondarycache,recordsize,casesensitivity,"
    "quota,refreservation,logbias,copies,clones"
)
_ZFS_ZVOL_FIELDS = (
    "name,guid,origin,written,volsize,used,refer,compression,compressratio,"
    "volblocksize,volmode,sync,createtxg,primarycache,secondarycache"
)

_VDEV_SECTION_HEADERS = frozenset({"cache", "logs", "special", "spares", "dedup"})
_VDEV_GROUP_PREFIXES = ("mirror-", "raidz1-", "raidz2-", "raidz3-", "raidz-", "draid")
_PROTECTED_SYSTEM_MOUNTS = frozenset({
    "/",
    "/boot",
    "/boot/efi",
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
})


class ZfsError(RuntimeError):
    """Structured ZFS validation or execution error (compatible with StorageError)."""

    def __init__(self, code: str, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


# ---------------------------------------------------------------------------
# Formatting & Validation Helpers
# ---------------------------------------------------------------------------


def format_cmd(cmd: Sequence[str]) -> str:
    return " ".join(shlex.quote(str(part)) for part in cmd)


def parse_size_bytes(raw: str | int | float, *, allow_zero: bool = False) -> int:
    if isinstance(raw, (int, float)):
        val = int(raw)
        if val < 0 or (val == 0 and not allow_zero):
            raise ZfsError("VALIDATION_ERROR", f"Invalid byte size: {raw!r}.")
        return val
    text = str(raw or "").strip()
    m = _SIZE_RE.match(text)
    if not m:
        raise ZfsError(
            "VALIDATION_ERROR",
            f"Invalid size {raw!r}.",
            "Use a size such as 64K, 128M, 500G, or 2T.",
        )
    num = float(m.group(1))
    unit = (m.group(2) or "b").lower()
    mult = {
        "b": 1,
        "k": 1024,
        "m": 1024 ** 2,
        "g": 1024 ** 3,
        "t": 1024 ** 4,
        "p": 1024 ** 5,
        "e": 1024 ** 6,
    }[unit]
    val = int(round(num * mult))
    if val < 0 or (val == 0 and not allow_zero):
        raise ZfsError("VALIDATION_ERROR", f"Size must be greater than zero: {raw!r}.")
    return val


def normalize_size_str(raw: str) -> str:
    """Validate and normalize a ZFS size string (e.g. '2T', '64k', '120G')."""
    text = str(raw or "").strip()
    m = _SIZE_RE.match(text)
    if not m:
        raise ZfsError(
            "VALIDATION_ERROR",
            f"Invalid ZFS size {raw!r}.",
            "Use a size such as 64K, 512M, 120G, or 2T.",
        )
    num_s = m.group(1)
    unit = (m.group(2) or "").upper()
    val = parse_size_bytes(text)
    if val <= 0:
        raise ZfsError("VALIDATION_ERROR", f"Size must be greater than zero: {raw!r}.")
    if "." in num_s:
        return str(val)
    return f"{int(num_s)}{unit}" if unit else str(int(num_s))


def validate_pool_name(raw: str, label: str = "ZFS pool name") -> str:
    cleaned = (raw or "").strip()
    if not cleaned or not _POOL_NAME_RE.match(cleaned):
        raise ZfsError(
            "VALIDATION_ERROR",
            f"Invalid {label}: {raw!r}.",
            "Must start with a letter and contain only [A-Za-z0-9_.:-] (1-64 chars).",
        )
    if cleaned.lower() in _POOL_RESERVED_NAMES or cleaned.startswith(("c0", "c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8", "c9")) and cleaned[1:].isdigit():
        raise ZfsError("VALIDATION_ERROR", f"Reserved {label}: {cleaned!r}.")
    return cleaned


def validate_dataset_name(raw: str, label: str = "ZFS dataset") -> str:
    cleaned = (raw or "").strip().strip("/")
    if not cleaned or "@" in cleaned or "#" in cleaned or ".." in cleaned:
        raise ZfsError("VALIDATION_ERROR", f"Invalid {label}: {raw!r}.")
    parts = cleaned.split("/")
    validate_pool_name(parts[0], label="ZFS pool name")
    for part in parts[1:]:
        if not _DATASET_COMPONENT_RE.match(part) or part in {".", ".."}:
            raise ZfsError(
                "VALIDATION_ERROR",
                f"Invalid component {part!r} in {label} {raw!r}.",
                "Each dataset path component must match [A-Za-z0-9][A-Za-z0-9_.:-]*.",
            )
    return "/".join(parts)


def validate_parent_dataset(raw: str) -> str:
    """Validate optional parent dataset path (empty string allowed)."""
    cleaned = (raw or "").strip().strip("/")
    if not cleaned:
        return ""
    if "@" in cleaned or "#" in cleaned or ".." in cleaned:
        raise ZfsError("VALIDATION_ERROR", f"Invalid ZFS parent dataset: {raw!r}.")
    for part in cleaned.split("/"):
        if not _DATASET_COMPONENT_RE.match(part) or part in {".", ".."}:
            raise ZfsError(
                "VALIDATION_ERROR",
                f"Invalid ZFS parent dataset component {part!r}.",
            )
    return cleaned


def validate_snapshot_name(raw: str, label: str = "snapshot name") -> str:
    cleaned = (raw or "").strip()
    if cleaned.startswith("@"):
        cleaned = cleaned[1:]
    if not cleaned or not _SNAP_NAME_RE.match(cleaned):
        raise ZfsError(
            "VALIDATION_ERROR",
            f"Invalid {label}: {raw!r}.",
            "Use [A-Za-z0-9][A-Za-z0-9_.:-]* (no spaces or '/').",
        )
    return cleaned


def validate_full_snapshot_name(raw: str) -> tuple[str, str]:
    cleaned = (raw or "").strip()
    if "@" not in cleaned:
        raise ZfsError("VALIDATION_ERROR", f"Expected '<dataset>@<snapshot>', got {raw!r}.")
    ds, snap = cleaned.split("@", 1)
    return validate_dataset_name(ds), validate_snapshot_name(snap)


def validate_zfs_compression(raw: str) -> str:
    cleaned = (raw or "").strip().lower()
    if not cleaned or not _ZFS_COMPRESSION_RE.match(cleaned):
        raise ZfsError(
            "VALIDATION_ERROR",
            f"Unsupported ZFS compression algorithm: {raw!r}.",
            f"Supported examples: {', '.join(SUPPORTED_ZFS_COMPRESSIONS)}, zstd-1..19, zstd-fast-1..1000, gzip-1..9.",
        )
    return cleaned


def validate_volblocksize(raw: str) -> str:
    cleaned = (raw or "").strip().lower()
    if cleaned.endswith("ib"):
        cleaned = cleaned[:-2]
    elif cleaned.endswith("b") and len(cleaned) > 1:
        cleaned = cleaned[:-1]
    if cleaned not in SUPPORTED_ZFS_VOLBLOCKSIZES:
        raise ZfsError(
            "VALIDATION_ERROR",
            f"Unsupported ZVOL volblocksize: {raw!r}.",
            f"Choose one of: {', '.join(SUPPORTED_ZFS_VOLBLOCKSIZES)} (64k recommended for gaming NAS ZVOLs).",
        )
    return cleaned


def validate_recordsize(raw: str) -> str:
    cleaned = (raw or "").strip().lower()
    if cleaned.endswith("ib"):
        cleaned = cleaned[:-2]
    elif cleaned.endswith("b") and len(cleaned) > 1:
        cleaned = cleaned[:-1]
    if cleaned not in SUPPORTED_ZFS_RECORDSIZES:
        raise ZfsError(
            "VALIDATION_ERROR",
            f"Unsupported ZFS recordsize: {raw!r}.",
            f"Choose one of: {', '.join(SUPPORTED_ZFS_RECORDSIZES)}.",
        )
    return cleaned


def validate_sync(raw: str) -> str:
    cleaned = (raw or "").strip().lower()
    if cleaned not in SUPPORTED_ZFS_SYNC_MODES:
        raise ZfsError(
            "VALIDATION_ERROR",
            f"Unsupported ZFS sync mode: {raw!r}.",
            f"Choose one of: {', '.join(SUPPORTED_ZFS_SYNC_MODES)}.",
        )
    return cleaned


def validate_volmode(raw: str) -> str:
    cleaned = (raw or "").strip().lower()
    if cleaned not in SUPPORTED_ZFS_VOLMODES:
        raise ZfsError(
            "VALIDATION_ERROR",
            f"Unsupported ZVOL volmode: {raw!r}.",
            f"Choose one of: {', '.join(SUPPORTED_ZFS_VOLMODES)} (full for master, dev for iSCSI clones).",
        )
    return cleaned


def validate_cache_mode(raw: str, label: str = "cache mode") -> str:
    cleaned = (raw or "").strip().lower()
    if cleaned not in SUPPORTED_ZFS_CACHE_MODES:
        raise ZfsError(
            "VALIDATION_ERROR",
            f"Unsupported ZFS {label}: {raw!r}.",
            f"Choose one of: {', '.join(SUPPORTED_ZFS_CACHE_MODES)}.",
        )
    return cleaned


def validate_logbias(raw: str) -> str:
    cleaned = (raw or "").strip().lower()
    if cleaned not in SUPPORTED_ZFS_LOGBIAS:
        raise ZfsError(
            "VALIDATION_ERROR",
            f"Unsupported ZFS logbias: {raw!r}.",
            f"Choose one of: {', '.join(SUPPORTED_ZFS_LOGBIAS)}.",
        )
    return cleaned


def validate_ashift(raw: int | str) -> int:
    try:
        val = int(raw)
    except (TypeError, ValueError) as exc:
        raise ZfsError("VALIDATION_ERROR", f"Invalid ashift value: {raw!r}.") from exc
    if val not in SUPPORTED_ZFS_ASHIFTS:
        raise ZfsError(
            "VALIDATION_ERROR",
            f"Unsupported ashift={val}.",
            f"Supported values: {', '.join(str(x) for x in SUPPORTED_ZFS_ASHIFTS)} (12 = 4K sectors, recommended).",
        )
    return val


def validate_dev_path(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned or not cleaned.startswith("/dev/") or ".." in cleaned or any(ch.isspace() for ch in cleaned):
        raise ZfsError("VALIDATION_ERROR", f"Invalid block device path: {raw!r}.")
    return cleaned


def zvol_dataset_name(container: str, vol_name: str) -> str:
    c = (container or "").strip().strip("/")
    v = (vol_name or "").strip().strip("/")
    if not c:
        return v
    if v == c or v.startswith(f"{c}/"):
        return v
    return f"{c}/{v}"


def zvol_dev_path(dataset: str) -> str:
    ds = (dataset or "").strip().strip("/")
    return f"/dev/zvol/{ds}"


def pool_from_dataset(dataset: str) -> str:
    ds = (dataset or "").strip().strip("/")
    return ds.split("/", 1)[0] if ds else ""


def _safe_int(raw: str | None) -> int | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s in {"-", "none", "N/A"}:
        return None
    try:
        return int(s)
    except ValueError:
        try:
            return int(float(s))
        except ValueError:
            return None


def _safe_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip().rstrip("%x")
    if not s or s in {"-", "none", "N/A"}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _run_zfs_cmd(
    cmd: list[str],
    *,
    timeout: int = 120,
    error_code: str = "ZFS_CMD_FAILED",
) -> str:
    res = nc.run_capture(cmd, timeout=timeout)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise ZfsError(
            error_code,
            f"Command failed ({res.returncode}): {format_cmd(cmd)}",
            detail,
        )
    return res.stdout


def _require_tool(binary: str) -> None:
    if not shutil.which(binary):
        raise ZfsError(
            "TOOL_MISSING",
            f"Required OpenZFS tool '{binary}' is not installed.",
            "Install OpenZFS utilities on Ubuntu/Debian with: sudo apt install -y zfsutils-linux",
        )


def _atomic_write_text(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ZfsError("VALIDATION_ERROR", f"Refusing to write symlink path {path}.")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _is_protected_mount(mp: str) -> bool:
    norm = (mp or "").strip()
    if not norm or norm in {"none", "legacy", "-"}:
        return False
    if norm in _PROTECTED_SYSTEM_MOUNTS:
        return True
    for prefix in ("/boot/", "/usr/", "/etc/", "/proc/", "/sys/", "/dev/", "/snap/"):
        if norm.startswith(prefix):
            return True
    if norm.startswith("/var/") and not norm.startswith("/var/lib/incus/storage-pools/"):
        return True
    return False


# ---------------------------------------------------------------------------
# Tool & Kernel Detection
# ---------------------------------------------------------------------------


def detect_zfs_tools(
    *,
    params_dir: Path = DEFAULT_ZFS_PARAMS_DIR,
    arcstats_path: Path = DEFAULT_ARCSTATS_PATH,
) -> dict[str, bool]:
    zpool_bin = bool(shutil.which("zpool"))
    zfs_bin = bool(shutil.which("zfs"))
    module_loaded = params_dir.is_dir() or arcstats_path.is_file()
    return {
        "zpool": zpool_bin,
        "zfs": zfs_bin,
        "zfs_module_loaded": module_loaded,
        "zfs_available": zpool_bin and zfs_bin,
    }


# ---------------------------------------------------------------------------
# Pool & Dataset Discovery
# ---------------------------------------------------------------------------


def parse_zpool_list(output: str, *, has_ashift_autotrim: bool = True) -> list[dict[str, Any]]:
    pools: list[dict[str, Any]] = []
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("\t")
        if has_ashift_autotrim and len(parts) >= 12:
            name, size_s, alloc_s, free_s, cap_s, frag_s, dedup_s, health, ashift_s, autotrim, altroot, guid = parts[:12]
        elif len(parts) >= 10:
            name, size_s, alloc_s, free_s, cap_s, frag_s, dedup_s, health, altroot, guid = parts[:10]
            ashift_s = ""
            autotrim = ""
        else:
            continue
        size_b = _safe_int(size_s) or 0
        alloc_b = _safe_int(alloc_s) or 0
        free_b = _safe_int(free_s) or 0
        cap_pct = _safe_float(cap_s)
        if cap_pct is None and size_b > 0:
            cap_pct = round((alloc_b / size_b) * 100.0, 2)
        frag_pct = _safe_float(frag_s)
        pools.append({
            "name": name.strip(),
            "size_bytes": size_b,
            "alloc_bytes": alloc_b,
            "free_bytes": free_b,
            "cap_percent": cap_pct if cap_pct is not None else 0.0,
            "frag_percent": frag_pct,
            "dedup_ratio": dedup_s.strip(),
            "health": health.strip().upper() or "UNKNOWN",
            "ashift": _safe_int(ashift_s),
            "autotrim": (autotrim or "").strip().lower() or "off",
            "autoexpand": "off",
            "failmode": "wait",
            "comment": "",
            "altroot": "" if altroot.strip() == "-" else altroot.strip(),
            "guid": guid.strip(),
        })
    return pools


def _canonicalize_member_dev(raw_name: str) -> str:
    s = (raw_name or "").strip()
    if not s:
        return ""
    if s.startswith("/dev/"):
        try:
            return os.path.realpath(s)
        except OSError:
            return s
    cand = f"/dev/{s}"
    if os.path.exists(cand):
        try:
            return os.path.realpath(cand)
        except OSError:
            return cand
    return s


def parse_zpool_status(output: str) -> dict[str, dict[str, Any]]:
    """Parse `zpool status -p -P` output into structured per-pool vdev & health trees."""
    pools: dict[str, dict[str, Any]] = {}
    cur: dict[str, Any] | None = None
    in_config = False
    section = "data"  # data | cache | logs | special | spares | dedup
    cur_vdev: dict[str, Any] | None = None
    pool_indent: int | None = None

    def _finish_pool() -> None:
        if cur is None:
            return
        data_devs: list[str] = []
        cache_devs: list[str] = []
        log_devs: list[str] = []
        special_devs: list[str] = []
        spare_devs: list[str] = []
        dedup_devs: list[str] = []
        all_devs: list[str] = []
        faulty: list[str] = []
        r_err = w_err = c_err = 0

        for vdev in cur["vdevs"]:
            members = list(vdev.get("members") or [])
            if not members:
                # Fallback for unusual direct vdev rows with no leaf member parsed
                r_err += int(vdev.get("read_errors", 0) or 0)
                w_err += int(vdev.get("write_errors", 0) or 0)
                c_err += int(vdev.get("cksum_errors", 0) or 0)
            for m in members:
                dev = m["canonical_device"] or m["device"]
                m_state = (m.get("state") or "").upper()
                r_err += int(m.get("read_errors", 0) or 0)
                w_err += int(m.get("write_errors", 0) or 0)
                c_err += int(m.get("cksum_errors", 0) or 0)
                if m_state and m_state not in {"ONLINE", "AVAIL"}:
                    faulty.append(f"{m['device']} ({m_state})")
                if dev:
                    if dev not in all_devs:
                        all_devs.append(dev)
                    kind = vdev["kind"]
                    bucket = {
                        "data": data_devs,
                        "cache": cache_devs,
                        "logs": log_devs,
                        "special": special_devs,
                        "spares": spare_devs,
                        "dedup": dedup_devs,
                    }.get(kind, data_devs)
                    if dev not in bucket:
                        bucket.append(dev)

        cur["data_devices"] = data_devs
        cur["cache_devices"] = cache_devs
        cur["log_devices"] = log_devs
        cur["special_devices"] = special_devs
        cur["spare_devices"] = spare_devs
        cur["dedup_devices"] = dedup_devs
        cur["all_devices"] = all_devs
        cur["total_read_errors"] = r_err
        cur["total_write_errors"] = w_err
        cur["total_cksum_errors"] = c_err
        cur["has_errors"] = bool(r_err or w_err or c_err or faulty)
        cur["faulty_members"] = faulty
        cur["uses_md_member"] = any(
            Path(d).name.startswith("md") or d.startswith("/dev/md")
            for d in all_devs
        )

    for raw_line in (output or "").splitlines():
        stripped = raw_line.strip()
        if raw_line.startswith("  pool:") or raw_line.startswith("pool:"):
            _finish_pool()
            pname = raw_line.split(":", 1)[1].strip()
            cur = {
                "name": pname,
                "state": "UNKNOWN",
                "status_msg": "",
                "action_msg": "",
                "scan": "",
                "scrub_active": False,
                "resilver_active": False,
                "scan_percent": None,
                "errors": "",
                "vdevs": [],
            }
            pools[pname] = cur
            in_config = False
            section = "data"
            cur_vdev = None
            pool_indent = None
            continue

        if cur is None:
            continue

        if raw_line.startswith(" state:") or raw_line.startswith("state:"):
            cur["state"] = raw_line.split(":", 1)[1].strip().upper()
            in_config = False
            continue
        if raw_line.startswith("status:"):
            cur["status_msg"] = raw_line.split(":", 1)[1].strip()
            in_config = False
            continue
        if raw_line.startswith("action:"):
            cur["action_msg"] = raw_line.split(":", 1)[1].strip()
            in_config = False
            continue
        if raw_line.startswith("  scan:") or raw_line.startswith("scan:"):
            scan_text = raw_line.split(":", 1)[1].strip()
            cur["scan"] = scan_text
            low = scan_text.lower()
            cur["scrub_active"] = "scrub in progress" in low
            cur["resilver_active"] = "resilver in progress" in low
            in_config = False
            continue
        if raw_line.startswith("config:"):
            in_config = True
            section = "data"
            cur_vdev = None
            pool_indent = None
            continue
        if raw_line.startswith("errors:"):
            cur["errors"] = raw_line.split(":", 1)[1].strip()
            in_config = False
            continue

        # Multi-line scan details (progress %)
        if not in_config and cur["scan"] and raw_line.startswith(" ") and stripped:
            if cur["scrub_active"] or cur["resilver_active"]:
                cur["scan"] = f"{cur['scan']} {stripped}"
                m_pct = re.search(r"(\d+(?:\.\d+)?)%\s+done", stripped)
                if m_pct:
                    cur["scan_percent"] = float(m_pct.group(1))
            continue

        if not in_config or not stripped:
            continue

        if stripped.startswith("NAME") and "STATE" in stripped:
            continue

        # Expand tabs to spaces (zpool status uses 1 leading tab + spaces)
        expanded = raw_line.replace("\t", "        ")
        indent = len(expanded) - len(expanded.lstrip(" "))
        tokens = stripped.split()
        if not tokens:
            continue
        name_tok = tokens[0]
        state_tok = tokens[1].upper() if len(tokens) >= 2 else ""
        r_tok = _safe_int(tokens[2]) if len(tokens) >= 3 else 0
        w_tok = _safe_int(tokens[3]) if len(tokens) >= 4 else 0
        c_tok = _safe_int(tokens[4]) if len(tokens) >= 5 else 0
        note = " ".join(tokens[5:]) if len(tokens) > 5 else ""

        # Root pool row
        if name_tok == cur["name"] and pool_indent is None:
            pool_indent = indent
            continue

        # Special top-level section header (cache, logs, special, spares, dedup)
        if name_tok.lower() in _VDEV_SECTION_HEADERS and len(tokens) == 1:
            section = name_tok.lower()
            cur_vdev = None
            continue

        # Group vdev row (mirror-0, raidz1-0, raidz2-0, draid1:...)
        if any(name_tok.startswith(pref) for pref in _VDEV_GROUP_PREFIXES):
            vtype = name_tok.split("-", 1)[0].split(":", 1)[0].lower()
            if vtype == "raidz":
                vtype = "raidz1"
            cur_vdev = {
                "kind": section,
                "vdev_type": vtype,
                "name": name_tok,
                "state": state_tok or "ONLINE",
                "read_errors": r_tok or 0,
                "write_errors": w_tok or 0,
                "cksum_errors": c_tok or 0,
                "members": [],
                "_indent": indent,
            }
            cur["vdevs"].append(cur_vdev)
            continue

        # Leaf member device row
        member_entry = {
            "device": name_tok,
            "canonical_device": _canonicalize_member_dev(name_tok),
            "state": state_tok or "ONLINE",
            "read_errors": r_tok or 0,
            "write_errors": w_tok or 0,
            "cksum_errors": c_tok or 0,
            "note": note,
        }
        if cur_vdev is not None and indent > int(cur_vdev.get("_indent", -1)):
            cur_vdev["members"].append(member_entry)
        else:
            # Direct single-disk vdev (stripe data disk, single L2ARC cache, single SLOG, spare)
            cur_vdev = None
            cur["vdevs"].append({
                "kind": section,
                "vdev_type": "stripe" if section == "data" else section,
                "name": name_tok,
                "state": state_tok or "ONLINE",
                "read_errors": 0,
                "write_errors": 0,
                "cksum_errors": 0,
                "members": [member_entry],
                "_indent": indent,
            })

    _finish_pool()
    # Strip internal _indent keys
    for p in pools.values():
        for v in p["vdevs"]:
            v.pop("_indent", None)
    return pools


def classify_zpool_health(pool: Mapping[str, Any]) -> dict[str, Any]:
    state = str(pool.get("health") or pool.get("state") or "UNKNOWN").upper()
    cap = float(pool.get("cap_percent") or 0.0)
    scrub_active = bool(pool.get("scrub_active"))
    resilver_active = bool(pool.get("resilver_active"))
    r_err = int(pool.get("total_read_errors") or 0)
    w_err = int(pool.get("total_write_errors") or 0)
    c_err = int(pool.get("total_cksum_errors") or 0)
    faulty = list(pool.get("faulty_members") or [])
    reasons: list[str] = []

    if state in {"FAULTED", "UNAVAIL", "SUSPENDED", "REMOVED"}:
        reasons.append(f"ZFS pool state is {state}")
        return {
            "health_status": "failed",
            "health_label": f"Failed ({state})",
            "health_reasons": reasons,
            "faulty_members": faulty,
        }
    if state == "DEGRADED":
        reasons.append("ZFS pool is DEGRADED (one or more vdevs/devices faulted or missing)")
        if faulty:
            reasons.append(f"Faulty devices: {', '.join(faulty)}")
        return {
            "health_status": "degraded",
            "health_label": "Degraded",
            "health_reasons": reasons,
            "faulty_members": faulty,
        }
    if resilver_active:
        pct = pool.get("scan_percent")
        pct_s = f" ({pct:.1f}%)" if isinstance(pct, (int, float)) else ""
        reasons.append(f"Resilver in progress{pct_s}")
        return {
            "health_status": "rebuilding",
            "health_label": f"Resilvering{pct_s}",
            "health_reasons": reasons,
            "faulty_members": faulty,
        }
    if r_err or w_err or c_err:
        reasons.append(f"I/O or checksum errors detected (READ={r_err}, WRITE={w_err}, CKSUM={c_err})")
        return {
            "health_status": "warning",
            "health_label": "Warning (Errors)",
            "health_reasons": reasons,
            "faulty_members": faulty,
        }
    if cap >= 85.0:
        reasons.append(f"Pool capacity is {cap:.1f}% (>= 85% ZFS CoW degradation threshold)")
        return {
            "health_status": "warning",
            "health_label": f"Warning ({cap:.0f}% Full)",
            "health_reasons": reasons,
            "faulty_members": faulty,
        }
    if scrub_active:
        pct = pool.get("scan_percent")
        pct_s = f" ({pct:.1f}%)" if isinstance(pct, (int, float)) else ""
        reasons.append(f"Scrub in progress{pct_s}")
        return {
            "health_status": "healthy",
            "health_label": f"Healthy (Scrubbing{pct_s})",
            "health_reasons": reasons,
            "faulty_members": faulty,
        }
    # Check if stripe-only (no redundancy)
    data_vdevs = [v for v in (pool.get("vdevs") or []) if v.get("kind") == "data"]
    if data_vdevs and all(v.get("vdev_type") == "stripe" for v in data_vdevs):
        return {
            "health_status": "healthy",
            "health_label": "Healthy (No Redundancy)",
            "health_reasons": [],
            "faulty_members": faulty,
        }
    return {
        "health_status": "healthy",
        "health_label": "Healthy",
        "health_reasons": [],
        "faulty_members": faulty,
    }


def _describe_pool_topology(vdevs: Sequence[Mapping[str, Any]]) -> str:
    data_vdevs = [v for v in vdevs if v.get("kind") == "data"]
    if not data_vdevs:
        return "unknown"
    types: list[str] = []
    for v in data_vdevs:
        vt = str(v.get("vdev_type") or "stripe")
        cnt = len(v.get("members") or [])
        if vt == "stripe":
            types.append("stripe")
        else:
            types.append(f"{vt}({cnt})")
    if all(t == "stripe" for t in types):
        return f"stripe ({len(types)} disk{'s' if len(types) != 1 else ''})"
    if len(types) > 1 and len(set(types)) == 1:
        return f"{len(types)}x {types[0]}"
    return " + ".join(types)


def query_zpools() -> list[dict[str, Any]]:
    """Query all imported ZFS pools with properties, vdev trees, and health classification."""
    if not shutil.which("zpool"):
        return []
    res = nc.run_capture(["zpool", "list", "-Hp", "-o", _ZPOOL_LIST_FIELDS], timeout=20)
    has_ext = True
    if res.returncode != 0:
        res = nc.run_capture(["zpool", "list", "-Hp", "-o", _ZPOOL_LIST_FIELDS_FALLBACK], timeout=20)
        has_ext = False
        if res.returncode != 0:
            return []
    pools = parse_zpool_list(res.stdout, has_ashift_autotrim=has_ext)
    if not pools:
        return []

    st_res = nc.run_capture(["zpool", "status", "-p", "-P"], timeout=20)
    status_map = parse_zpool_status(st_res.stdout) if st_res.returncode == 0 else {}

    # Query extra pool properties (ashift, autotrim, autoexpand, failmode, comment)
    prop_res = nc.run_capture(
        ["zpool", "get", "-Hp", "-o", "name,property,value", "ashift,autotrim,autoexpand,failmode,comment"],
        timeout=20,
    )
    extra_props: dict[str, dict[str, str]] = {}
    if prop_res.returncode == 0:
        for line in prop_res.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                extra_props.setdefault(parts[0].strip(), {})[parts[1].strip()] = parts[2].strip()

    for pool in pools:
        pname = pool["name"]
        ep = extra_props.get(pname, {})
        if ep.get("ashift") and pool.get("ashift") is None:
            pool["ashift"] = _safe_int(ep.get("ashift"))
        if ep.get("autotrim"):
            pool["autotrim"] = ep["autotrim"].lower()
        if ep.get("autoexpand"):
            pool["autoexpand"] = ep["autoexpand"].lower()
        if ep.get("failmode"):
            pool["failmode"] = ep["failmode"].lower()
        if ep.get("comment") and ep["comment"] != "-":
            pool["comment"] = ep["comment"]

        st = status_map.get(pname)
        if st:
            pool["state"] = st["state"]
            pool["status_msg"] = st["status_msg"]
            pool["action_msg"] = st["action_msg"]
            pool["scan"] = st["scan"]
            pool["scrub_active"] = st["scrub_active"]
            pool["resilver_active"] = st["resilver_active"]
            pool["scan_percent"] = st["scan_percent"]
            pool["errors"] = st["errors"]
            pool["vdevs"] = st["vdevs"]
            pool["data_devices"] = st["data_devices"]
            pool["cache_devices"] = st["cache_devices"]
            pool["log_devices"] = st["log_devices"]
            pool["special_devices"] = st["special_devices"]
            pool["spare_devices"] = st["spare_devices"]
            pool["dedup_devices"] = st.get("dedup_devices", [])
            pool["all_devices"] = st["all_devices"]
            pool["total_read_errors"] = st["total_read_errors"]
            pool["total_write_errors"] = st["total_write_errors"]
            pool["total_cksum_errors"] = st["total_cksum_errors"]
            pool["has_errors"] = st["has_errors"]
            pool["faulty_members"] = st["faulty_members"]
            pool["uses_md_member"] = st["uses_md_member"]
            pool["topology"] = _describe_pool_topology(st["vdevs"])
        else:
            pool.setdefault("vdevs", [])
            pool.setdefault("data_devices", [])
            pool.setdefault("cache_devices", [])
            pool.setdefault("log_devices", [])
            pool.setdefault("special_devices", [])
            pool.setdefault("spare_devices", [])
            pool.setdefault("dedup_devices", [])
            pool.setdefault("all_devices", [])
            pool.setdefault("faulty_members", [])
            pool.setdefault("uses_md_member", False)
            pool.setdefault("topology", "unknown")
        pool.update(classify_zpool_health(pool))
    return pools


def parse_zfs_list(output: str) -> dict[str, list[dict[str, Any]]]:
    datasets: list[dict[str, Any]] = []
    zvols: list[dict[str, Any]] = []
    snapshots: list[dict[str, Any]] = []
    snap_clones: dict[str, list[str]] = {}

    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) < 26:
            continue
        (
            name,
            dtype,
            used_s,
            avail_s,
            refer_s,
            volsize_s,
            written_s,
            origin_s,
            guid_s,
            createtxg_s,
            mountpoint_s,
            mounted_s,
            compression_s,
            compressratio_s,
            volblocksize_s,
            volmode_s,
            sync_s,
            atime_s,
            primarycache_s,
            secondarycache_s,
            recordsize_s,
            casesensitivity_s,
            quota_s,
            refreservation_s,
            logbias_s,
            copies_s,
        ) = parts[:26]
        clones_s = parts[26].strip() if len(parts) >= 27 else ""

        origin = "" if origin_s in {"-", ""} else origin_s
        pool_name = pool_from_dataset(name.split("@", 1)[0])
        leaf = name.split("@", 1)[0].rsplit("/", 1)[-1]
        base_entry: dict[str, Any] = {
            "name": name,
            "pool": pool_name,
            "leaf": leaf,
            "type": dtype,
            "used_bytes": _safe_int(used_s) or 0,
            "avail_bytes": _safe_int(avail_s) or 0,
            "refer_bytes": _safe_int(refer_s) or 0,
            "written_bytes": _safe_int(written_s),
            "origin": origin,
            "guid": "" if guid_s == "-" else guid_s,
            "createtxg": _safe_int(createtxg_s),
            "compression": "" if compression_s == "-" else compression_s,
            "compressratio": "" if compressratio_s == "-" else compressratio_s,
            "sync": "" if sync_s == "-" else sync_s,
            "primarycache": "" if primarycache_s == "-" else primarycache_s,
            "secondarycache": "" if secondarycache_s == "-" else secondarycache_s,
            "logbias": "" if logbias_s == "-" else logbias_s,
            "copies": _safe_int(copies_s) or 1,
        }

        if origin:
            snap_clones.setdefault(origin, []).append(name)

        if dtype == "volume":
            volsize_b = _safe_int(volsize_s) or 0
            refres_b = _safe_int(refreservation_s) or 0
            dev = zvol_dev_path(name)
            entry = {
                **base_entry,
                "volsize_bytes": volsize_b,
                "volblocksize_bytes": _safe_int(volblocksize_s),
                "volmode": "" if volmode_s == "-" else volmode_s,
                "refreservation_bytes": refres_b,
                "sparse": refres_b == 0 or (volsize_b > 0 and refres_b < volsize_b),
                "dev_path": dev,
                "is_clone": bool(origin),
            }
            zvols.append(entry)
        elif dtype == "filesystem":
            mp = "" if mountpoint_s in {"-", "none", "legacy"} else mountpoint_s
            entry = {
                **base_entry,
                "mountpoint": mountpoint_s,
                "resolved_mountpoint": mp,
                "mounted": mounted_s.lower() == "yes",
                "atime": "" if atime_s == "-" else atime_s,
                "recordsize_bytes": _safe_int(recordsize_s),
                "casesensitivity": "" if casesensitivity_s == "-" else casesensitivity_s,
                "quota_bytes": _safe_int(quota_s) or 0,
                "protected": _is_protected_mount(mp),
            }
            datasets.append(entry)
        elif dtype == "snapshot":
            ds_part, snap_part = name.split("@", 1) if "@" in name else (name, "")
            if clones_s and clones_s != "-":
                for cl in clones_s.split(","):
                    cl_clean = cl.strip()
                    if cl_clean and cl_clean != "-":
                        snap_clones.setdefault(name, []).append(cl_clean)
            entry = {
                **base_entry,
                "dataset": ds_part,
                "snapshot": snap_part,
                "clones": [],
            }
            snapshots.append(entry)

    for snap in snapshots:
        snap["clones"] = sorted(set(snap_clones.get(snap["name"], [])))

    return {"datasets": datasets, "zvols": zvols, "snapshots": snapshots}


def query_zfs_datasets(
    pool_filter: str = "", *, strict: bool = False
) -> dict[str, list[dict[str, Any]]]:
    if not shutil.which("zfs"):
        if strict:
            raise ZfsError("TOOL_MISSING", "zfs command not found; cannot verify dataset safety.")
        return {"datasets": [], "zvols": [], "snapshots": []}
    cmd = ["zfs", "list", "-Hp", "-t", "filesystem,volume,snapshot", "-o", _ZFS_LIST_FIELDS]
    if pool_filter:
        cmd.extend(["-r", validate_dataset_name(pool_filter)])
    res = nc.run_capture(cmd, timeout=25)
    if res.returncode != 0:
        if strict:
            detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            raise ZfsError(
                "ZFS_LIST_FAILED",
                f"Unable to list ZFS datasets for {pool_filter or 'all pools'}: {detail}",
                "Refusing destructive operation without complete dataset visibility.",
            )
        return {"datasets": [], "zvols": [], "snapshots": []}
    return parse_zfs_list(res.stdout)


# ---------------------------------------------------------------------------
# LvInfo Adapter & Open/Written Checks (Drop-in for Core Runtime!)
# ---------------------------------------------------------------------------


def _find_configfs_lio_holders_for_ids(
    target_ids: set[str],
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
) -> list[tuple[str, str]]:
    core_dir = configfs_root / "core"
    if not core_dir.is_dir():
        return []
    found: list[tuple[str, str]] = []
    try:
        for hba_dir in sorted(core_dir.iterdir(), key=lambda p: p.name):
            if not hba_dir.is_dir():
                continue
            for so_dir in sorted(hba_dir.iterdir(), key=lambda p: p.name):
                if not so_dir.is_dir():
                    continue
                udev_path = nc.read_text_safe(so_dir / "udev_path")
                if not udev_path:
                    continue
                if target_ids & nc.canonical_dev_identities(udev_path):
                    found.append((f"{hba_dir.name}/{so_dir.name}", udev_path))
    except OSError:
        return found
    return found


def is_zvol_open(
    container: str,
    vol_name: str,
    *,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
) -> bool:
    """Return True if ZVOL `/dev/zvol/<container>/<vol_name>` is currently open or held."""
    ds = zvol_dataset_name(container, vol_name)
    dev = zvol_dev_path(ds)
    if not os.path.exists(dev):
        return False

    # 1. Mounted children (covers native -part1 and raw mounts)
    if nc.find_mounted_children(dev):
        return True

    # 2. Kernel DM/kpartx holders
    if nc.find_sysfs_dm_holders(dev):
        return True

    # 3. LIO configfs backstores
    ids = nc.canonical_dev_identities(dev)
    if _find_configfs_lio_holders_for_ids(ids, configfs_root=configfs_root):
        return True

    # 4. Loop holders
    if nc.find_loop_holders(container, vol_name):
        return True

    # 5. Kernel O_EXCL probe (catches LIO iblock, QEMU exclusive open, dm, mounts)
    try:
        real_dev = os.path.realpath(dev)
        st = os.stat(real_dev)
        if stat.S_ISBLK(st.st_mode):
            fd = os.open(real_dev, os.O_RDONLY | os.O_EXCL | os.O_NONBLOCK)
            os.close(fd)
    except OSError as exc:
        if exc.errno == errno.EBUSY:
            return True

    # 6. Userspace process fds holding the zvol or its native partitions
    check_paths = list(ids)
    try:
        real_path = Path(os.path.realpath(dev))
        for part_entry in sorted(real_path.parent.glob(f"{real_path.name}p*")):
            check_paths.append(str(part_entry))
    except OSError:
        pass
    if nc.find_process_holders(check_paths):
        return True

    return False


def get_zvols_as_lvs_info(
    container: str,
    vol_names: Sequence[str],
    *,
    check_open: bool = True,
) -> dict[str, nc.LvInfo]:
    """Batch-query ZFS ZVOLs and map them into `nas_common.LvInfo` objects."""
    if not vol_names or not shutil.which("zfs"):
        return {}
    unique_vols: list[str] = []
    seen: set[str] = set()
    for v in vol_names:
        if v and v not in seen:
            seen.add(v)
            unique_vols.append(v)
    if not unique_vols:
        return {}

    ds_by_vol = {v: zvol_dataset_name(container, v) for v in unique_vols}
    vol_by_ds = {ds: v for v, ds in ds_by_vol.items()}

    # Query pool capacities in one call
    pool_caps: dict[str, float] = {}
    if shutil.which("zpool"):
        pres = nc.run_capture(["zpool", "list", "-Hp", "-o", "name,cap"], timeout=15)
        if pres.returncode == 0:
            for line in pres.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) >= 2:
                    cap_v = _safe_float(parts[1])
                    if cap_v is not None:
                        pool_caps[parts[0].strip()] = cap_v

    # Query requested ZVOLs (fallback to recursive listing if some don't exist yet)
    ds_list = list(ds_by_vol.values())
    res = nc.run_capture(
        ["zfs", "list", "-Hp", "-t", "volume", "-o", _ZFS_ZVOL_FIELDS, *ds_list],
        timeout=20,
    )
    if res.returncode != 0 and not res.stdout.strip():
        # If one requested volume doesn't exist, zfs list exits non-zero; list container recursively
        res = nc.run_capture(
            ["zfs", "list", "-Hp", "-r", "-t", "volume", "-o", _ZFS_ZVOL_FIELDS, container],
            timeout=20,
        )
        if res.returncode != 0 and not res.stdout.strip():
            return {}

    result: dict[str, nc.LvInfo] = {}
    for raw_line in res.stdout.splitlines():
        parts = raw_line.strip().split("\t")
        if len(parts) < 15:
            continue
        (
            ds_name,
            guid_s,
            origin_s,
            written_s,
            volsize_s,
            used_s,
            _refer_s,
            comp_s,
            ratio_s,
            vbs_s,
            volmode_s,
            sync_s,
            txg_s,
            pcache_s,
            scache_s,
        ) = parts[:15]
        vol = vol_by_ds.get(ds_name)
        if vol is None:
            continue
        pname = pool_from_dataset(ds_name)
        dev = zvol_dev_path(ds_name)
        dev_exists = os.path.exists(dev)
        opened = is_zvol_open(container, vol) if (check_open and dev_exists) else False
        # Synthesize 10-char attr compatible with LvInfo.is_active (idx 4) and .is_open (idx 5)
        active_ch = "a" if dev_exists else "-"
        open_ch = "o" if opened else "-"
        attr = f"Vwi-{active_ch}{open_ch}z---"
        result[vol] = nc.LvInfo(
            vg=container,
            lv=vol,
            attr=attr,
            origin="" if origin_s in {"-", ""} else origin_s,
            pool_lv=pname,
            data_percent=pool_caps.get(pname),
            metadata_percent=None,
            lv_uuid="" if guid_s == "-" else guid_s,
            thin_id=_safe_int(txg_s),
            backend="zfs",
            written_bytes=_safe_int(written_s),
            volsize_bytes=_safe_int(volsize_s),
            used_bytes=_safe_int(used_s),
            compression="" if comp_s == "-" else comp_s,
            compressratio="" if ratio_s == "-" else ratio_s,
            volblocksize=_safe_int(vbs_s),
            volmode="" if volmode_s == "-" else volmode_s,
            sync="" if sync_s == "-" else sync_s,
            createtxg=_safe_int(txg_s),
            primarycache="" if pcache_s == "-" else pcache_s,
            secondarycache="" if scache_s == "-" else scache_s,
        )
    return result


def get_zvol_as_lv_info(
    container: str,
    vol_name: str,
    *,
    check_open: bool = True,
) -> nc.LvInfo | None:
    return get_zvols_as_lvs_info(container, [vol_name], check_open=check_open).get(vol_name)


def query_zvol_written_bytes(container: str, vol_name: str) -> int | None:
    """
    O(1) dirty-clone detection for ZFS ZVOLs: returns exact bytes written to the
    clone since its origin snapshot (`0` = provably untouched), or `None` on error.
    """
    if not shutil.which("zfs"):
        return None
    ds = zvol_dataset_name(container, vol_name)
    res = nc.run_capture(["zfs", "get", "-Hp", "-o", "value", "written", ds], timeout=15)
    if res.returncode != 0:
        return None
    return _safe_int(res.stdout.strip())


def query_pool_headroom(pool_or_dataset: str) -> dict[str, Any] | None:
    """Return pool capacity & health dict for headroom checks."""
    if not shutil.which("zpool"):
        return None
    pname = pool_from_dataset(pool_or_dataset)
    if not pname:
        return None
    res = nc.run_capture(
        ["zpool", "list", "-Hp", "-o", "name,size,alloc,free,cap,frag,health", pname],
        timeout=15,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return None
    parts = res.stdout.strip().splitlines()[0].split("\t")
    if len(parts) < 7:
        return None
    return {
        "name": parts[0].strip(),
        "size_bytes": _safe_int(parts[1]) or 0,
        "alloc_bytes": _safe_int(parts[2]) or 0,
        "free_bytes": _safe_int(parts[3]) or 0,
        "cap_percent": _safe_float(parts[4]) or 0.0,
        "frag_percent": _safe_float(parts[5]),
        "health": parts[6].strip().upper(),
    }


# ---------------------------------------------------------------------------
# ARC / L2ARC Telemetry, Kernel Parameter Tuning & Dynamic VM ARC Shrink
# ---------------------------------------------------------------------------


def read_host_memory_bytes(meminfo_path: Path = DEFAULT_MEMINFO_PATH) -> dict[str, int]:
    info: dict[str, int] = {"total_bytes": 0, "available_bytes": 0, "free_bytes": 0}
    if not meminfo_path.is_file():
        return info
    try:
        for line in meminfo_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("MemTotal:"):
                info["total_bytes"] = int(line.split()[1]) * 1024
            elif line.startswith("MemAvailable:"):
                info["available_bytes"] = int(line.split()[1]) * 1024
            elif line.startswith("MemFree:"):
                info["free_bytes"] = int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return info


def read_zfs_arc_stats(
    *,
    arcstats_path: Path = DEFAULT_ARCSTATS_PATH,
    meminfo_path: Path = DEFAULT_MEMINFO_PATH,
) -> dict[str, Any]:
    mem = read_host_memory_bytes(meminfo_path)
    out: dict[str, Any] = {
        "available": False,
        "host_ram_total_bytes": mem["total_bytes"],
        "host_ram_available_bytes": mem["available_bytes"],
        "size_bytes": 0,
        "target_bytes": 0,
        "c_min_bytes": 0,
        "c_max_bytes": 0,
        "meta_used_bytes": 0,
        "compressed_size_bytes": 0,
        "uncompressed_size_bytes": 0,
        "compression_ratio": None,
        "hits": 0,
        "misses": 0,
        "hit_ratio_percent": None,
        "demand_data_hits": 0,
        "demand_data_misses": 0,
        "l2_present": False,
        "l2_size_bytes": 0,
        "l2_asize_bytes": 0,
        "l2_hdr_size_bytes": 0,
        "l2_hits": 0,
        "l2_misses": 0,
        "l2_hit_ratio_percent": None,
        "l2_read_bytes": 0,
        "l2_write_bytes": 0,
    }
    if not arcstats_path.is_file():
        return out

    raw: dict[str, int] = {}
    try:
        for line in arcstats_path.read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[2].isdigit():
                raw[parts[0]] = int(parts[2])
    except OSError:
        return out

    if not raw:
        return out

    out["available"] = True
    out["size_bytes"] = raw.get("size", 0)
    out["target_bytes"] = raw.get("c", 0)
    out["c_min_bytes"] = raw.get("c_min", 0)
    out["c_max_bytes"] = raw.get("c_max", 0)
    out["meta_used_bytes"] = raw.get("arc_meta_used", 0)
    comp_b = raw.get("compressed_size", 0)
    uncomp_b = raw.get("uncompressed_size", 0)
    out["compressed_size_bytes"] = comp_b
    out["uncompressed_size_bytes"] = uncomp_b
    if comp_b > 0 and uncomp_b > 0:
        out["compression_ratio"] = round(uncomp_b / comp_b, 2)

    hits = raw.get("hits", 0)
    misses = raw.get("misses", 0)
    out["hits"] = hits
    out["misses"] = misses
    if hits + misses > 0:
        out["hit_ratio_percent"] = round((hits / (hits + misses)) * 100.0, 2)
    out["demand_data_hits"] = raw.get("demand_data_hits", 0)
    out["demand_data_misses"] = raw.get("demand_data_misses", 0)

    l2_size = raw.get("l2_size", 0)
    l2_asize = raw.get("l2_asize", 0)
    l2_hdr = raw.get("l2_hdr_size", 0)
    l2_hits = raw.get("l2_hits", 0)
    l2_misses = raw.get("l2_misses", 0)
    out["l2_size_bytes"] = l2_size
    out["l2_asize_bytes"] = l2_asize
    out["l2_hdr_size_bytes"] = l2_hdr
    out["l2_hits"] = l2_hits
    out["l2_misses"] = l2_misses
    out["l2_read_bytes"] = raw.get("l2_read_bytes", 0)
    out["l2_write_bytes"] = raw.get("l2_write_bytes", 0)
    out["l2_present"] = bool(l2_size > 0 or l2_asize > 0 or l2_hits > 0 or l2_hdr > 0)
    if l2_hits + l2_misses > 0:
        out["l2_hit_ratio_percent"] = round((l2_hits / (l2_hits + l2_misses)) * 100.0, 2)
    return out


def read_zfs_module_params(
    *,
    params_dir: Path = DEFAULT_ZFS_PARAMS_DIR,
    modprobe_path: Path = DEFAULT_MODPROBE_CONF,
) -> dict[str, Any]:
    live: dict[str, int | None] = {}
    for pname in _MODPROBE_PARAM_NAMES:
        p = params_dir / pname
        txt = nc.read_text_safe(p)
        live[pname] = _safe_int(txt) if txt else None

    persisted: dict[str, int] = {}
    if modprobe_path.is_file():
        try:
            for line in modprobe_path.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped.startswith("options zfs "):
                    for tok in stripped.split()[2:]:
                        if "=" in tok:
                            k, v = tok.split("=", 1)
                            iv = _safe_int(v)
                            if k in _MODPROBE_PARAM_NAMES and iv is not None:
                                persisted[k] = iv
        except OSError:
            pass

    return {
        "module_loaded": params_dir.is_dir(),
        "live": live,
        "persisted": persisted,
        "modprobe_path": str(modprobe_path),
        "modprobe_exists": modprobe_path.is_file(),
    }


def get_zfs_tuning_presets(total_ram_bytes: int | None = None) -> list[dict[str, Any]]:
    gib = 1024 ** 3
    mib = 1024 ** 2
    ram_gib = (total_ram_bytes / gib) if total_ram_bytes else 0.0

    presets = [
        {
            "id": "ram8_vm_dynamic",
            "label": "8 GB RAM + Windows VM (Dynamic ARC Shrink)",
            "summary": "5.5 GiB daytime ARC + automatic shrink to 1.25 GiB while tiny10 runs (preserves 120 GB L2ARC headers) + tuned L2ARC.",
            "recommended": 0 < ram_gib <= 10.5,
            "params": {
                "zfs_arc_max": int(5.5 * gib),
                "zfs_arc_min": 512 * mib,
                "zfs_compressed_arc_enabled": 1,
                "l2arc_noprefetch": 0,
                "l2arc_write_max": 64 * mib,
                "l2arc_write_boost": 128 * mib,
                "l2arc_rebuild_enabled": 1,
                "zfs_txg_timeout": 5,
            },
            "dynamic_arc": {
                "daytime_mb": 5632,
                "vm_mb": 1280,
            },
        },
        {
            "id": "ram8_wine",
            "label": "8 GB RAM (Wine / No Windows VM)",
            "summary": "5 GiB steady ARC + tuned persistent L2ARC (sequential game .pak caching at 64 MiB/s).",
            "recommended": False,
            "params": {
                "zfs_arc_max": 5 * gib,
                "zfs_arc_min": 512 * mib,
                "zfs_compressed_arc_enabled": 1,
                "l2arc_noprefetch": 0,
                "l2arc_write_max": 64 * mib,
                "l2arc_write_boost": 128 * mib,
                "l2arc_rebuild_enabled": 1,
                "zfs_txg_timeout": 5,
            },
            "dynamic_arc": {
                "daytime_mb": 5120,
                "vm_mb": 0,
            },
        },
        {
            "id": "ram16_gaming",
            "label": "16 GB RAM Gaming NAS (Recommended Sweet Spot)",
            "summary": "11 GiB shared ARC (~10:1 ratio for 120 GB L2ARC) + sequential L2ARC caching + compressed ARC.",
            "recommended": 10.5 < ram_gib <= 24.0,
            "params": {
                "zfs_arc_max": 11 * gib,
                "zfs_arc_min": 1 * gib,
                "zfs_compressed_arc_enabled": 1,
                "l2arc_noprefetch": 0,
                "l2arc_write_max": 64 * mib,
                "l2arc_write_boost": 128 * mib,
                "l2arc_rebuild_enabled": 1,
                "zfs_txg_timeout": 5,
            },
            "dynamic_arc": {
                "daytime_mb": 11264,
                "vm_mb": 0,
            },
        },
        {
            "id": "ram32_gaming",
            "label": "32 GB+ RAM High-Throughput Gaming NAS",
            "summary": "24 GiB shared multi-PC ARC + fast 128 MiB/s persistent L2ARC feed.",
            "recommended": ram_gib > 24.0,
            "params": {
                "zfs_arc_max": 24 * gib,
                "zfs_arc_min": 2 * gib,
                "zfs_compressed_arc_enabled": 1,
                "l2arc_noprefetch": 0,
                "l2arc_write_max": 128 * mib,
                "l2arc_write_boost": 256 * mib,
                "l2arc_rebuild_enabled": 1,
                "zfs_txg_timeout": 5,
            },
            "dynamic_arc": {
                "daytime_mb": 24576,
                "vm_mb": 0,
            },
        },
    ]
    return presets


def _validate_zfs_module_params(
    params: Mapping[str, Any],
    *,
    total_ram_bytes: int = 0,
) -> dict[str, int]:
    mib = 1024 ** 2
    validated: dict[str, int] = {}
    for key, raw_val in params.items():
        if key not in _MODPROBE_PARAM_NAMES:
            raise ZfsError("VALIDATION_ERROR", f"Unsupported ZFS kernel parameter: {key!r}.")
        if raw_val is None or raw_val == "":
            continue
        if isinstance(raw_val, bool):
            val = 1 if raw_val else 0
        elif isinstance(raw_val, (int, float)):
            val = int(raw_val)
        else:
            s = str(raw_val).strip()
            if s.isdigit():
                val = int(s)
            else:
                val = parse_size_bytes(s, allow_zero=True)

        if key in {"zfs_compressed_arc_enabled", "l2arc_noprefetch", "l2arc_feed_again", "l2arc_rebuild_enabled"}:
            if val not in (0, 1):
                raise ZfsError("VALIDATION_ERROR", f"{key} must be 0 or 1 (got {raw_val!r}).")
        elif key in {"zfs_arc_max", "zfs_arc_min"}:
            if val != 0 and val < 256 * mib:
                raise ZfsError("VALIDATION_ERROR", f"{key} must be 0 (auto) or >= 256 MiB.")
            if total_ram_bytes > 0 and val > 0 and val > max(total_ram_bytes - 512 * mib, int(total_ram_bytes * 0.9)):
                raise ZfsError(
                    "VALIDATION_ERROR",
                    f"{key} ({val // mib} MiB) is too close to total host RAM ({total_ram_bytes // mib} MiB).",
                    "Leave at least 512 MiB-1 GiB for Linux, LIO iSCSI, and Cockpit.",
                )
        elif key in {"l2arc_write_max", "l2arc_write_boost"}:
            if val < 1 * mib or val > 2048 * mib:
                raise ZfsError("VALIDATION_ERROR", f"{key} must be between 1 MiB/s and 2048 MiB/s.")
        elif key == "l2arc_headroom":
            if val < 0 or val > 64:
                raise ZfsError("VALIDATION_ERROR", "l2arc_headroom must be between 0 and 64.")
        elif key == "zfs_txg_timeout":
            if val < 1 or val > 60:
                raise ZfsError("VALIDATION_ERROR", "zfs_txg_timeout must be between 1 and 60 seconds.")
        elif key == "zfs_dirty_data_max":
            if val != 0 and val < 64 * mib:
                raise ZfsError("VALIDATION_ERROR", "zfs_dirty_data_max must be 0 (auto) or >= 64 MiB.")
        validated[key] = val

    arc_min = validated.get("zfs_arc_min")
    arc_max = validated.get("zfs_arc_max")
    if arc_min and arc_max and arc_min > arc_max:
        raise ZfsError("VALIDATION_ERROR", "zfs_arc_min cannot exceed zfs_arc_max.")
    return validated


def apply_zfs_tuning(
    params: Mapping[str, Any],
    *,
    persist_modprobe: bool = True,
    modprobe_path: Path = DEFAULT_MODPROBE_CONF,
    params_dir: Path = DEFAULT_ZFS_PARAMS_DIR,
    meminfo_path: Path = DEFAULT_MEMINFO_PATH,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply live ZFS kernel parameters and optionally persist to `/etc/modprobe.d/`."""
    mem = read_host_memory_bytes(meminfo_path)
    validated = _validate_zfs_module_params(params, total_ram_bytes=mem["total_bytes"])
    if not validated:
        raise ZfsError("VALIDATION_ERROR", "Provide at least one ZFS parameter to update.")

    # Merge with already-persisted params so unrelated settings aren't lost
    current = read_zfs_module_params(params_dir=params_dir, modprobe_path=modprobe_path)
    merged_persisted = dict(current["persisted"])
    merged_persisted.update(validated)

    commands: list[str] = []
    applied_live: dict[str, int] = {}
    skipped_live: list[str] = []

    for key, val in validated.items():
        sysfs_file = params_dir / key
        commands.append(f"echo {val} > {shlex.quote(str(sysfs_file))}")

    modprobe_lines = [
        "# Managed by NAS Game Updater (zfs_backend.py)",
        "# Persistent OpenZFS ARC / L2ARC tuning for multi-PC iSCSI gaming NAS",
    ]
    for key in _MODPROBE_PARAM_NAMES:
        if key in merged_persisted:
            modprobe_lines.append(f"options zfs {key}={merged_persisted[key]}")
    modprobe_text = "\n".join(modprobe_lines) + "\n"

    if persist_modprobe:
        commands.append(f"write {shlex.quote(str(modprobe_path))} ({len(merged_persisted)} options)")

    if dry_run:
        return {
            "dry_run": True,
            "params": validated,
            "persist_modprobe": persist_modprobe,
            "modprobe_path": str(modprobe_path),
            "commands": commands,
            "detail": f"Dry-run: would apply {len(validated)} ZFS parameter(s).",
        }

    # Apply live to sysfs (skip non-writable or absent files cleanly with note)
    for key, val in validated.items():
        sysfs_file = params_dir / key
        if not sysfs_file.exists():
            skipped_live.append(f"{key} (sysfs parameter not present)")
            continue
        try:
            sysfs_file.write_text(f"{val}\n", encoding="utf-8")
            applied_live[key] = val
        except OSError as exc:
            skipped_live.append(f"{key} ({exc.strerror or exc})")

    if persist_modprobe:
        _atomic_write_text(modprobe_path, modprobe_text, mode=0o644)

    return {
        "dry_run": False,
        "params": validated,
        "applied_live": applied_live,
        "skipped_live": skipped_live,
        "persist_modprobe": persist_modprobe,
        "modprobe_path": str(modprobe_path),
        "commands": commands,
        "detail": (
            f"Applied {len(applied_live)} live ZFS parameter(s)"
            + (f" and saved {modprobe_path}" if persist_modprobe else "")
            + (f" (reboot/skipped live: {', '.join(skipped_live)})" if skipped_live else "")
            + "."
        ),
    }


def _read_dynamic_arc_state(state_file: Path = DEFAULT_DYNAMIC_ARC_STATE) -> dict[str, Any] | None:
    if not state_file.is_file() or state_file.is_symlink():
        return None
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_dynamic_arc_state(payload: Mapping[str, Any], state_file: Path = DEFAULT_DYNAMIC_ARC_STATE) -> None:
    try:
        _atomic_write_text(state_file, json.dumps(dict(payload), indent=2) + "\n", mode=0o600)
    except Exception:
        pass


def shrink_arc_before_vm_start(
    *,
    target_mb: int | None = None,
    daytime_mb: int | None = None,
    wait_sec: float = 10.0,
    drop_caches: bool = True,
    logger: Any = None,
    env_file: Path | None = None,
    params_dir: Path = DEFAULT_ZFS_PARAMS_DIR,
    arcstats_path: Path = DEFAULT_ARCSTATS_PATH,
    state_file: Path = DEFAULT_DYNAMIC_ARC_STATE,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Dynamically lower `zfs_arc_max` before starting the Windows updater VM
    (e.g. 5.5 GiB -> 1.25 GiB on an 8 GB RAM NAS), preserving L2ARC headers
    while preventing QEMU OOM stalls.
    """
    def _log(msg: str) -> None:
        if logger is not None and hasattr(logger, "log"):
            logger.log(msg)

    eff_target_mb = target_mb if target_mb is not None else nc.resolve_default_zfs_arc_vm_mb(env_file=env_file)
    eff_daytime_mb = daytime_mb if daytime_mb is not None else nc.resolve_default_zfs_arc_daytime_mb(env_file=env_file)

    arc_max_path = params_dir / "zfs_arc_max"
    if eff_target_mb <= 0:
        return {"skipped": True, "reason": "NAS_ZFS_ARC_VM_MB is disabled (0)"}
    if not arc_max_path.exists():
        return {"skipped": True, "reason": "ZFS kernel module not loaded"}

    mib = 1024 ** 2
    target_bytes = max(256, int(eff_target_mb)) * mib
    prev_val = _safe_int(nc.read_text_safe(arc_max_path)) or 0
    restore_bytes = (int(eff_daytime_mb) * mib) if eff_daytime_mb > 0 else prev_val

    if dry_run:
        _log(f"[ZFS][DRY-RUN] Would shrink zfs_arc_max to {eff_target_mb} MiB before VM start (restore target: {restore_bytes // mib} MiB).")
        return {
            "dry_run": True,
            "shrunk": False,
            "target_bytes": target_bytes,
            "restore_bytes": restore_bytes,
            "commands": [f"echo {target_bytes} > {arc_max_path}"],
        }

    # Preserve original daytime target even if shrink is called twice before restore
    existing_state = _read_dynamic_arc_state(state_file)
    if existing_state and existing_state.get("shrunk") and existing_state.get("restore_bytes"):
        restore_bytes = int(existing_state["restore_bytes"])

    stats_before = read_zfs_arc_stats(arcstats_path=arcstats_path)
    before_mb = stats_before["size_bytes"] // mib

    _write_dynamic_arc_state(
        {
            "shrunk": True,
            "shrunk_at": time.time(),
            "previous_arc_max_bytes": prev_val,
            "restore_bytes": restore_bytes,
            "target_bytes": target_bytes,
        },
        state_file=state_file,
    )

    try:
        arc_max_path.write_text(f"{target_bytes}\n", encoding="utf-8")
    except OSError as exc:
        _log(f"[ZFS][WARN] Failed to shrink zfs_arc_max to {eff_target_mb} MiB: {exc}")
        return {"shrunk": False, "error": str(exc), "target_bytes": target_bytes}

    if drop_caches:
        drop_path = Path("/proc/sys/vm/drop_caches")
        try:
            if drop_path.exists():
                drop_path.write_text("3\n", encoding="utf-8")
        except OSError:
            pass

    # Poll arcstats size briefly so kernel shrinker finishes freeing pages before QEMU starts
    deadline = time.monotonic() + max(0.0, float(wait_sec))
    current_size = stats_before["size_bytes"]
    tolerance = int(target_bytes * 1.15)
    while time.monotonic() < deadline:
        st_now = read_zfs_arc_stats(arcstats_path=arcstats_path)
        current_size = st_now["size_bytes"]
        if not st_now["available"] or current_size <= tolerance:
            break
        time.sleep(0.5)

    after_mb = current_size // mib
    _log(
        f"[ZFS] Shrank ARC before VM start: zfs_arc_max={eff_target_mb} MiB "
        f"(ARC size {before_mb} MiB -> {after_mb} MiB; daytime restore={restore_bytes // mib} MiB)."
    )
    return {
        "shrunk": True,
        "before_size_bytes": stats_before["size_bytes"],
        "after_size_bytes": current_size,
        "target_bytes": target_bytes,
        "restore_bytes": restore_bytes,
    }


def restore_arc_after_vm_stop(
    *,
    daytime_mb: int | None = None,
    logger: Any = None,
    env_file: Path | None = None,
    params_dir: Path = DEFAULT_ZFS_PARAMS_DIR,
    state_file: Path = DEFAULT_DYNAMIC_ARC_STATE,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Restore daytime `zfs_arc_max` after the Windows updater VM has stopped."""
    def _log(msg: str) -> None:
        if logger is not None and hasattr(logger, "log"):
            logger.log(msg)

    arc_max_path = params_dir / "zfs_arc_max"
    if not arc_max_path.exists():
        return {"skipped": True, "reason": "ZFS kernel module not loaded"}

    mib = 1024 ** 2
    saved = _read_dynamic_arc_state(state_file)
    eff_daytime_mb = daytime_mb if daytime_mb is not None else nc.resolve_default_zfs_arc_daytime_mb(env_file=env_file)

    restore_bytes = 0
    if eff_daytime_mb > 0:
        restore_bytes = int(eff_daytime_mb) * mib
    elif saved and saved.get("restore_bytes"):
        restore_bytes = int(saved["restore_bytes"])

    if restore_bytes <= 0 and not (saved and saved.get("shrunk")):
        return {"skipped": True, "reason": "No daytime ARC target or active shrink state"}

    if dry_run:
        _log(f"[ZFS][DRY-RUN] Would restore zfs_arc_max to {restore_bytes // mib} MiB after VM stop.")
        return {
            "dry_run": True,
            "restored": False,
            "restore_bytes": restore_bytes,
            "commands": [f"echo {restore_bytes} > {arc_max_path}"],
        }

    try:
        arc_max_path.write_text(f"{restore_bytes}\n", encoding="utf-8")
    except OSError as exc:
        _log(f"[ZFS][WARN] Failed to restore zfs_arc_max to {restore_bytes // mib} MiB: {exc}")
        return {"restored": False, "error": str(exc), "restore_bytes": restore_bytes}

    try:
        state_file.unlink(missing_ok=True)
    except OSError:
        pass

    _log(f"[ZFS] Restored daytime zfs_arc_max={restore_bytes // mib} MiB after VM stop.")
    return {"restored": True, "restore_bytes": restore_bytes}


# ---------------------------------------------------------------------------
# Pool Creation, Management, Export/Import & Destruction
# ---------------------------------------------------------------------------


def _build_vdev_args(
    raid_type: str,
    devices: Sequence[str],
    *,
    custom_vdevs: Sequence[Mapping[str, Any]] | None = None,
) -> list[str]:
    """
    Build `zpool create` vdev argument tokens.
    Supports:
      - `stripe`: dev1 dev2 ...
      - `mirror`: single mirror (2-3 disks) or striped mirrors (even >= 4 disks: mirror d1 d2 mirror d3 d4 ...)
      - `raidz1` / `raidz2` / `raidz3`: raidzN d1 d2 ...
      - `custom_vdevs`: explicit list of `{"type": "stripe|mirror|raidz1|raidz2|raidz3", "devices": [...]}`
        for mixed pools (e.g., `raidz1 (3x1TB) + mirror (2x500GB)`).
    """
    if custom_vdevs:
        if not isinstance(custom_vdevs, Sequence) or isinstance(custom_vdevs, (str, bytes)):
            raise ZfsError("VALIDATION_ERROR", "custom_vdevs must be a list of vdev definitions.")
        # IMPORTANT: a bare device after a raidz/mirror keyword is parsed as a
        # member of that group.  Emit all stripe (bare) devices first so they
        # stay independent top-level vdevs, then append keyword-led groups.
        stripe_devs: list[str] = []
        keyword_groups: list[tuple[str, list[str]]] = []
        for idx, spec in enumerate(custom_vdevs):
            if not isinstance(spec, Mapping):
                raise ZfsError("VALIDATION_ERROR", f"Custom vdev #{idx + 1} must be an object with type and devices.")
            vtype = str(spec.get("type") or "stripe").strip().lower()
            raw_devs = spec.get("devices") or []
            if not isinstance(raw_devs, Sequence) or isinstance(raw_devs, (str, bytes)):
                raise ZfsError("VALIDATION_ERROR", f"Custom vdev #{idx + 1} devices must be a list.")
            vdevs = [validate_dev_path(d) for d in raw_devs]
            if vtype not in SUPPORTED_ZFS_RAID_TYPES:
                raise ZfsError("VALIDATION_ERROR", f"Unsupported custom vdev #{idx + 1} type: {vtype!r}.")
            min_d = SUPPORTED_ZFS_RAID_TYPES[vtype]["min_devices"]
            if len(vdevs) < min_d:
                raise ZfsError("VALIDATION_ERROR", f"Custom vdev #{idx + 1} ({vtype}) requires at least {min_d} device(s).")
            kw = SUPPORTED_ZFS_RAID_TYPES[vtype]["vdev_keyword"]
            if kw:
                keyword_groups.append((kw, vdevs))
            else:
                stripe_devs.extend(vdevs)
        args: list[str] = list(stripe_devs)
        for kw, vdevs in keyword_groups:
            args.append(kw)
            args.extend(vdevs)
        if not args:
            raise ZfsError("VALIDATION_ERROR", "At least one data vdev is required.")
        return args

    rt = (raid_type or "raidz1").strip().lower()
    if rt not in SUPPORTED_ZFS_RAID_TYPES:
        raise ZfsError(
            "VALIDATION_ERROR",
            f"Unsupported ZFS RAID topology: {raid_type!r}.",
            f"Choose one of: {', '.join(SUPPORTED_ZFS_RAID_TYPES.keys())}.",
        )
    clean_devs = [validate_dev_path(d) for d in devices]
    min_d = SUPPORTED_ZFS_RAID_TYPES[rt]["min_devices"]
    if len(clean_devs) < min_d:
        raise ZfsError(
            "VALIDATION_ERROR",
            f"ZFS {rt} requires at least {min_d} device(s) (got {len(clean_devs)}).",
        )
    if rt == "stripe":
        return list(clean_devs)
    if rt == "mirror":
        # 4, 6, 8, ... disks -> Striped Mirrors (RAID10: pairs of 2-way mirrors)
        if len(clean_devs) >= 4 and len(clean_devs) % 2 == 0:
            args = []
            for i in range(0, len(clean_devs), 2):
                args.extend(["mirror", clean_devs[i], clean_devs[i + 1]])
            return args
        # 2 or 3 disks -> single 2-way / 3-way mirror
        return ["mirror", *clean_devs]
    # raidz1 / raidz2 / raidz3
    return [rt, *clean_devs]


def ensure_mdadm_zfs_boot_ordering(
    *,
    systemd_dir: Path = Path("/etc/systemd/system"),
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Create systemd drop-ins so `zfs-import-cache.service` and `zfs-import-scan.service`
    wait for `mdmonitor.service` / `local-fs-pre.target` (critical when a ZFS pool uses
    an `/dev/md*` RAID0 leg such as 2x500GB md0 + 3x1TB).
    """
    units = ("zfs-import-cache.service", "zfs-import-scan.service")
    dropin_content = (
        "# Managed by NAS Game Updater — ensure mdadm arrays assemble before ZFS import\n"
        "[Unit]\n"
        "After=mdmonitor.service local-fs-pre.target\n"
        "Wants=mdmonitor.service\n"
    )
    paths = [systemd_dir / f"{u}.d" / "10-nas-after-mdadm.conf" for u in units]
    commands = [f"write {shlex.quote(str(p))}" for p in paths] + ["systemctl daemon-reload"]
    if dry_run:
        return {"dry_run": True, "paths": [str(p) for p in paths], "commands": commands}
    for p in paths:
        _atomic_write_text(p, dropin_content, mode=0o644)
    if shutil.which("systemctl"):
        nc.run_capture(["systemctl", "daemon-reload"], timeout=30)
    return {"dry_run": False, "paths": [str(p) for p in paths], "commands": commands}


def _collect_zfs_device_validation_inventory() -> tuple[Any, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Collect storage inventory needed to validate ZFS candidate devices (disks/partitions, LVs, MD arrays)."""
    import storage_manager as sm

    inv_pvs = sm.query_pvs()
    inv_disks = sm.query_block_devices(pvs=inv_pvs)
    inv_lvs = sm.query_lvs()
    inv_vgs = sm.query_vgs()

    # Raw `vgs` entries do not include protection; enrich only when missing so
    # callers/tests that already provide protected flags avoid extra probes.
    if any("protected" not in vg for vg in inv_vgs):
        try:
            proc_mounts = sm.parse_proc_mounts()
        except Exception:
            proc_mounts = []
        for vg in inv_vgs:
            if "protected" in vg:
                continue
            vg_name = str(vg.get("vg_name") or "")
            try:
                mount_info = sm._find_vg_mounts(
                    vg_name, inv_lvs, inv_pvs, inv_disks, proc_mounts=proc_mounts
                )
            except Exception:
                mount_info = {"system_mounts": []}
            sys_mounts = list(mount_info.get("system_mounts") or [])
            vg["system_mounts"] = sys_mounts
            vg["protected"] = bool(sys_mounts)

    inv_mds = sm.query_md_arrays(pvs=inv_pvs, disks=inv_disks)
    return sm, inv_disks, inv_lvs, inv_vgs, inv_mds


def _reject_existing_zfs_pool_devices(
    devices: Sequence[str], pools: Sequence[Mapping[str, Any]]
) -> None:
    """Reject candidate devices that are live members of any existing imported ZFS pool."""
    owner_by_alias: dict[str, str] = {}
    for pool in pools or ():
        if not isinstance(pool, Mapping):
            continue
        pname = str(pool.get("name") or "?")
        raw_devs: list[Any] = list(pool.get("all_devices") or [])
        for vdev in pool.get("vdevs") or ():
            if not isinstance(vdev, Mapping):
                continue
            for member in vdev.get("members") or ():
                if not isinstance(member, Mapping):
                    continue
                raw_devs.extend([member.get("device"), member.get("canonical_device")])
        for raw_dev in raw_devs:
            if not raw_dev or not str(raw_dev).strip():
                continue
            dev_s = str(raw_dev).strip()
            aliases = set(nc.canonical_dev_identities(dev_s))
            canon = _canonicalize_member_dev(dev_s)
            if canon:
                aliases.add(canon)
                aliases |= set(nc.canonical_dev_identities(canon))
            for alias in aliases:
                owner_by_alias[alias] = pname
    if not owner_by_alias:
        return
    for d in devices:
        aliases = set(nc.canonical_dev_identities(d))
        canon = _canonicalize_member_dev(d)
        if canon:
            aliases.add(canon)
            aliases |= set(nc.canonical_dev_identities(canon))
        for alias in aliases:
            if alias in owner_by_alias:
                pname = owner_by_alias[alias]
                raise ZfsError(
                    "DEVICE_BUSY",
                    f"Device {d} is already a member of ZFS pool '{pname}'.",
                    "Select unused devices; wiping or adding a live pool vdev can destroy that pool.",
                )


def _validate_zfs_pool_devices(
    devices: Sequence[str],
    inv: tuple[Any, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]],
    *,
    existing_pools: Sequence[Mapping[str, Any]] = (),
) -> None:
    sm, inv_disks, inv_lvs, inv_vgs, inv_mds = inv
    try:
        sm._validate_no_overlapping_devices(devices, inv_disks, inv_mds)
    except sm.StorageError as exc:
        raise ZfsError(exc.code, exc.message, exc.detail) from exc
    _reject_existing_zfs_pool_devices(devices, existing_pools)
    for d in devices:
        try:
            sm.verify_device_safe_for_destructive_op(
                d,
                allow_lvm_lv=True,
                allow_md_array=True,
                disks=inv_disks,
                lvs=inv_lvs,
                vgs=inv_vgs,
                md_arrays=inv_mds,
            )
        except sm.StorageError as exc:
            raise ZfsError(exc.code, exc.message, exc.detail) from exc


_ZPOOL_SIZE_FUZZ = 16 * 1024 * 1024


def _zfs_device_size_map(
    inv: tuple[Any, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]],
) -> dict[str, int]:
    """Map candidate device paths to their known byte sizes (best effort)."""
    _sm, inv_disks, inv_lvs, inv_vgs, inv_mds = inv
    sizes: dict[str, int] = {}

    def add(path: str, raw_size: Any) -> None:
        path = str(path or "").strip()
        try:
            size = int(raw_size or 0)
        except (TypeError, ValueError):
            return
        if not path or size <= 0:
            return
        sizes[path] = size
        canon = _canonicalize_member_dev(path)
        if canon:
            sizes[canon] = size

    for disk in inv_disks or []:
        if not isinstance(disk, Mapping):
            continue
        add(str(disk.get("name") or ""), disk.get("size_bytes"))
        for part in disk.get("partitions") or []:
            if isinstance(part, Mapping):
                add(str(part.get("name") or ""), part.get("size_bytes"))
    for lv in inv_lvs or []:
        if not isinstance(lv, Mapping):
            continue
        vg = str(lv.get("vg_name") or "").strip()
        name = str(lv.get("lv_name") or "").strip()
        dev_path = str(lv.get("dev_path") or "").strip() or (f"/dev/{vg}/{name}" if vg and name else "")
        add(dev_path, lv.get("lv_size_bytes"))
    for md in inv_mds or []:
        if not isinstance(md, Mapping):
            continue
        add(str(md.get("name") or ""), md.get("size_bytes"))
        for alias in md.get("alias_paths") or []:
            add(str(alias or ""), md.get("size_bytes"))
    return sizes


def _zfs_create_vdev_groups(
    raid_type: str,
    devices: Sequence[str],
    custom_vdevs: Sequence[Mapping[str, Any]] | None,
) -> list[tuple[str, list[str]]]:
    """Return logical top-level member groups used for ZFS replication/size checks."""
    groups: list[tuple[str, list[str]]] = []
    if custom_vdevs:
        for spec in custom_vdevs:
            if not isinstance(spec, Mapping):
                continue
            vtype = str(spec.get("type") or "stripe").strip().lower()
            raw_devs = spec.get("devices") or []
            if not isinstance(raw_devs, Sequence) or isinstance(raw_devs, (str, bytes)):
                continue
            devs = [validate_dev_path(d) for d in raw_devs]
            if vtype == "stripe":
                # A stripe group is represented as independent bare-disk vdevs.
                groups.extend(("stripe", [dev]) for dev in devs)
            else:
                groups.append((vtype, devs))
        return groups

    rt = (raid_type or "raidz1").strip().lower()
    clean_devs = [validate_dev_path(d) for d in devices]
    if rt == "stripe":
        groups.extend(("stripe", [dev]) for dev in clean_devs)
    elif rt == "mirror":
        if len(clean_devs) >= 4 and len(clean_devs) % 2 == 0:
            groups.extend(("mirror", clean_devs[i:i + 2]) for i in range(0, len(clean_devs), 2))
        elif clean_devs:
            groups.append(("mirror", clean_devs))
    elif clean_devs:
        groups.append((rt, clean_devs))
    return groups


def _zfs_replication_signature(vtype: str, members: Sequence[str]) -> tuple[str, int, int]:
    if vtype == "mirror":
        return ("mirror", len(members), 0)
    if vtype in ("raidz1", "raidz2", "raidz3"):
        return ("raidz", len(members), int(vtype[-1]))
    return ("disk", 1, 0)


def _zfs_replication_needs_force(groups: Sequence[tuple[str, list[str]]]) -> bool:
    """Mirror ZFS's create-time consistency checks for top-level vdev groups."""
    signatures = [_zfs_replication_signature(vtype, members) for vtype, members in groups if members]
    for prev, cur in zip(signatures, signatures[1:]):
        ptype, pchildren, pparity = prev
        ctype, cchildren, cparity = cur
        if ptype == "raidz" and ctype == "mirror":
            if pparity != cchildren - 1:
                return True
        elif ptype == "mirror" and ctype == "raidz":
            if cparity != pchildren - 1:
                return True
        elif ptype != ctype:
            return True
        elif ptype == "disk":
            continue
        elif pparity != cparity or pchildren != cchildren:
            return True
    return False


def _zfs_group_sizes_need_force(
    groups: Sequence[tuple[str, list[str]]],
    sizes: Mapping[str, int],
) -> bool:
    """ZFS refuses mixed-size devices inside one raidz/mirror group without -f."""
    for vtype, members in groups:
        if vtype == "stripe":
            continue
        known = [int(sizes.get(dev) or 0) for dev in members]
        known = [size for size in known if size > 0]
        if len(known) >= 2 and max(known) - min(known) > _ZPOOL_SIZE_FUZZ:
            return True
    return False


def create_zpool(
    pool_name: str,
    devices: Sequence[str] = (),
    *,
    raid_type: str = "raidz1",
    custom_vdevs: Sequence[Mapping[str, Any]] | None = None,
    ashift: int = 12,
    autotrim: str = "on",
    compression: str = "lz4",
    atime: str = "off",
    cache_devices: Sequence[str] = (),
    log_devices: Sequence[str] = (),
    log_mirror: bool = False,
    special_devices: Sequence[str] = (),
    special_mirror: bool = True,
    spare_devices: Sequence[str] = (),
    force: bool = False,
    wipe_signatures: bool = False,
    configure_mdadm_boot_order: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Create a new OpenZFS pool with gaming-NAS-safe defaults."""
    _require_tool("zpool")
    pname = validate_pool_name(pool_name)
    ashift_i = validate_ashift(ashift)
    comp = validate_zfs_compression(compression)
    trim_v = (autotrim or "on").strip().lower()
    if trim_v not in ("on", "off"):
        raise ZfsError("VALIDATION_ERROR", f"autotrim must be 'on' or 'off' (got {autotrim!r}).")
    atime_v = (atime or "off").strip().lower()
    if atime_v not in SUPPORTED_ZFS_ATIME:
        raise ZfsError("VALIDATION_ERROR", f"atime must be 'on' or 'off' (got {atime!r}).")

    existing_pools = query_zpools()
    existing = {p["name"] for p in existing_pools}
    if pname in existing:
        raise ZfsError("POOL_EXISTS", f"ZFS pool '{pname}' already exists.")

    vdev_args = _build_vdev_args(raid_type, devices, custom_vdevs=custom_vdevs)
    clean_cache = [validate_dev_path(d) for d in cache_devices]
    clean_log = [validate_dev_path(d) for d in log_devices]
    clean_special = [validate_dev_path(d) for d in special_devices]
    clean_spare = [validate_dev_path(d) for d in spare_devices]

    all_devs = [
        tok for tok in vdev_args if tok.startswith("/dev/")
    ] + clean_cache + clean_log + clean_special + clean_spare

    # Check for duplicate devices
    seen_devs: set[str] = set()
    for d in all_devs:
        canon = _canonicalize_member_dev(d)
        if canon in seen_devs:
            raise ZfsError("VALIDATION_ERROR", f"Duplicate device selected for ZFS pool: {d}")
        seen_devs.add(canon)

    # Validate non-OS safety (including LVM LVs, MD arrays with stale partitions, and overlaps)
    inv = _collect_zfs_device_validation_inventory()
    _validate_zfs_pool_devices(all_devs, inv, existing_pools=existing_pools)

    wipefs_bin = shutil.which("wipefs")
    if wipe_signatures and not wipefs_bin and not dry_run:
        raise ZfsError(
            "TOOL_MISSING",
            "Required wipe utility 'wipefs' is not installed.",
            "Install util-linux (provides wipefs), or uncheck 'Wipe existing signatures'.",
        )

    commands: list[str] = []
    wipe_requested = bool(wipe_signatures and (wipefs_bin or dry_run))
    if wipe_requested:
        for d in all_devs:
            commands.append(format_cmd(["wipefs", "-a", d]))

    zpool_cmd = ["zpool", "create"]
    # ZFS requires -f for mixed redundancy levels, inconsistent group widths,
    # and differently-sized devices inside one raidz/mirror group.  Detect the
    # latter two cases up front so the UI's "Create" action works without
    # making the user guess whether -f is needed.
    custom_types = {
        str(spec.get("type") or "stripe").strip().lower()
        for spec in (custom_vdevs or ())
        if isinstance(spec, Mapping)
    }
    vdev_groups = _zfs_create_vdev_groups(raid_type, devices, custom_vdevs)
    size_map = _zfs_device_size_map(inv)
    need_force = bool(
        force
        or len(custom_types) > 1
        or _zfs_replication_needs_force(vdev_groups)
        or _zfs_group_sizes_need_force(vdev_groups, size_map)
    )
    if need_force:
        zpool_cmd.append("-f")
    zpool_cmd.extend([
        "-o", f"ashift={ashift_i}",
        "-o", f"autotrim={trim_v}",
        "-O", f"compression={comp}",
        "-O", f"atime={atime_v}",
        "-O", "xattr=sa",
        "-O", "acltype=posixacl",
        pname,
        *vdev_args,
    ])
    if clean_log:
        zpool_cmd.append("log")
        if log_mirror and len(clean_log) >= 2:
            zpool_cmd.append("mirror")
        zpool_cmd.extend(clean_log)
    if clean_cache:
        zpool_cmd.append("cache")
        zpool_cmd.extend(clean_cache)
    if clean_special:
        zpool_cmd.append("special")
        if special_mirror and len(clean_special) >= 2:
            zpool_cmd.append("mirror")
        zpool_cmd.extend(clean_special)
    if clean_spare:
        zpool_cmd.append("spare")
        zpool_cmd.extend(clean_spare)

    commands.append(format_cmd(zpool_cmd))
    uses_md = any(d.startswith("/dev/md") for d in all_devs)
    if uses_md and configure_mdadm_boot_order:
        commands.extend(ensure_mdadm_zfs_boot_ordering(dry_run=True)["commands"])

    if dry_run:
        return {
            "dry_run": True,
            "pool": pname,
            "raid_type": "custom" if custom_vdevs else raid_type,
            "devices": all_devs,
            "uses_md_member": uses_md,
            "commands": commands,
            "detail": f"Dry-run: would create ZFS pool '{pname}' ({'custom' if custom_vdevs else raid_type}).",
        }

    if wipe_requested:
        for d in all_devs:
            _run_zfs_cmd(["wipefs", "-a", d], timeout=30, error_code="WIPE_FAILED")
        nc.udev_settle()

    _run_zfs_cmd(zpool_cmd, timeout=180, error_code="ZPOOL_CREATE_FAILED")
    nc.udev_settle()

    if uses_md and configure_mdadm_boot_order:
        try:
            ensure_mdadm_zfs_boot_ordering(dry_run=False)
        except Exception:
            pass

    return {
        "dry_run": False,
        "pool": pname,
        "raid_type": "custom" if custom_vdevs else raid_type,
        "devices": all_devs,
        "uses_md_member": uses_md,
        "commands": commands,
        "detail": f"Created ZFS pool '{pname}' with compression={comp}, ashift={ashift_i}, autotrim={trim_v}.",
    }


def manage_zpool(
    pool_name: str,
    *,
    action: str,
    vdev_role: str = "cache",
    vdev_raid_type: str = "stripe",
    devices: Sequence[str] = (),
    old_device: str = "",
    new_device: str = "",
    prop_name: str = "",
    prop_value: str = "",
    force: bool = False,
    expand: bool = False,
    wipe_signatures: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Manage an existing ZFS pool:
      - `scrub`, `scrub_stop`, `trim`, `clear`, `flush_l2arc`
      - `add_vdev` (`cache` [L2ARC], `log` [SLOG], `special`, `spare`, `data`)
      - `remove_vdev` (remove cache/log/spare/removable vdev)
      - `replace_device` (`old_device` -> `new_device`)
      - `offline_device`, `online_device`
      - `set_property` (`autotrim`, `autoexpand`, `failmode`, `comment`)
    """
    _require_tool("zpool")
    pname = validate_pool_name(pool_name)
    act = (action or "").strip().lower()
    pools = {p["name"]: p for p in query_zpools()}
    if pname not in pools:
        raise ZfsError("POOL_NOT_FOUND", f"ZFS pool '{pname}' not found.")

    commands: list[str] = []
    run_cmds: list[list[str]] = []

    if act == "scrub":
        run_cmds.append(["zpool", "scrub", pname])
    elif act == "scrub_stop":
        run_cmds.append(["zpool", "scrub", "-s", pname])
    elif act == "trim":
        run_cmds.append(["zpool", "trim", pname])
    elif act == "clear":
        run_cmds.append(["zpool", "clear", pname])
    elif act == "flush_l2arc":
        pool_info = pools[pname]
        cache_devs = [str(d).strip() for d in (pool_info.get("cache_devices") or []) if str(d).strip()]
        if not cache_devs:
            raise ZfsError(
                "VALIDATION_ERROR",
                f"ZFS pool '{pname}' has no L2ARC cache device attached.",
            )
        for d in cache_devs:
            run_cmds.append(["zpool", "remove", pname, d])
            run_cmds.append(["zpool", "labelclear", "-f", d])
        run_cmds.append(["zpool", "add", "-f", pname, "cache", *cache_devs])
    elif act == "set_property":
        pk = (prop_name or "").strip().lower()
        pv = (prop_value or "").strip()
        allowed_props = {
            "autotrim": ("on", "off"),
            "autoexpand": ("on", "off"),
            "failmode": ("wait", "continue", "panic"),
            "comment": None,
        }
        if pk not in allowed_props:
            raise ZfsError("VALIDATION_ERROR", f"Unsupported pool property: {prop_name!r}.")
        if allowed_props[pk] is not None and pv.lower() not in allowed_props[pk]:
            raise ZfsError("VALIDATION_ERROR", f"Invalid value {pv!r} for pool property {pk}.")
        run_cmds.append(["zpool", "set", f"{pk}={pv}", pname])
    elif act == "add_vdev":
        role = (vdev_role or "cache").strip().lower()
        if role not in {"cache", "log", "special", "spare", "data"}:
            raise ZfsError("VALIDATION_ERROR", f"Unsupported vdev role: {vdev_role!r}.")
        clean_devs = [validate_dev_path(d) for d in devices]
        if not clean_devs:
            raise ZfsError("VALIDATION_ERROR", "Select at least one device to add.")
        inv = _collect_zfs_device_validation_inventory()
        _validate_zfs_pool_devices(clean_devs, inv, existing_pools=list(pools.values()))
        wipefs_bin = shutil.which("wipefs")
        if wipe_signatures and not wipefs_bin and not dry_run:
            raise ZfsError(
                "TOOL_MISSING",
                "Required wipe utility 'wipefs' is not installed.",
                "Install util-linux (provides wipefs), or uncheck 'Wipe existing signatures'.",
            )
        if wipe_signatures and (wipefs_bin or dry_run):
            for d in clean_devs:
                run_cmds.append(["wipefs", "-a", d])
        cmd = ["zpool", "add"]
        if force:
            cmd.append("-f")
        cmd.append(pname)
        if role == "data":
            cmd.extend(_build_vdev_args(vdev_raid_type, clean_devs))
        elif role in {"cache", "spare"}:
            cmd.append(role)
            cmd.extend(clean_devs)
        elif role == "log":
            log_type = (vdev_raid_type or "stripe").strip().lower()
            if log_type not in {"stripe", "mirror"}:
                raise ZfsError(
                    "VALIDATION_ERROR",
                    f"Unsupported log (SLOG) vdev type {vdev_raid_type!r}; use stripe or mirror.",
                )
            if log_type == "mirror" and len(clean_devs) < 2:
                raise ZfsError(
                    "VALIDATION_ERROR",
                    "A mirrored log (SLOG) vdev requires at least 2 devices.",
                )
            cmd.append(role)
            if log_type == "mirror":
                cmd.append("mirror")
            cmd.extend(clean_devs)
        elif role == "special":
            cmd.append(role)
            cmd.extend(_build_vdev_args(vdev_raid_type, clean_devs))
        run_cmds.append(cmd)
    elif act == "remove_vdev":
        target = (old_device or (devices[0] if devices else "")).strip()
        if not target:
            raise ZfsError("VALIDATION_ERROR", "Specify the vdev/device to remove from the pool.")
        run_cmds.append(["zpool", "remove", pname, target])
    elif act == "replace_device":
        old_d = (old_device or "").strip()
        new_d = validate_dev_path(new_device)
        if not old_d:
            raise ZfsError("VALIDATION_ERROR", "Specify the old device to replace.")
        if _canonicalize_member_dev(old_d) == _canonicalize_member_dev(new_d):
            raise ZfsError("VALIDATION_ERROR", "Replacement device must differ from the current pool device.")
        inv = _collect_zfs_device_validation_inventory()
        _validate_zfs_pool_devices([new_d], inv, existing_pools=list(pools.values()))
        wipefs_bin = shutil.which("wipefs")
        if wipe_signatures and not wipefs_bin and not dry_run:
            raise ZfsError(
                "TOOL_MISSING",
                "Required wipe utility 'wipefs' is not installed.",
                "Install util-linux (provides wipefs), or uncheck 'Wipe existing signatures'.",
            )
        if wipe_signatures and (wipefs_bin or dry_run):
            run_cmds.append(["wipefs", "-a", new_d])
        cmd = ["zpool", "replace"]
        if force:
            cmd.append("-f")
        cmd.extend([pname, old_d, new_d])
        run_cmds.append(cmd)
    elif act == "offline_device":
        target = (old_device or (devices[0] if devices else "")).strip()
        if not target:
            raise ZfsError("VALIDATION_ERROR", "Specify the device to take offline.")
        run_cmds.append(["zpool", "offline", pname, target])
    elif act == "online_device":
        target = (old_device or (devices[0] if devices else "")).strip()
        if not target:
            raise ZfsError("VALIDATION_ERROR", "Specify the device to bring online.")
        cmd = ["zpool", "online"]
        if expand:
            cmd.append("-e")
        cmd.extend([pname, target])
        run_cmds.append(cmd)
    else:
        raise ZfsError("VALIDATION_ERROR", f"Unsupported ZFS pool action: {action!r}.")

    commands = [format_cmd(c) for c in run_cmds]
    flushed_devs = (
        [str(d).strip() for d in (pools[pname].get("cache_devices") or []) if str(d).strip()]
        if act == "flush_l2arc"
        else []
    )
    if dry_run:
        detail = (
            f"Dry-run: would flush L2ARC cache ({', '.join(flushed_devs)}) on ZFS pool '{pname}'."
            if act == "flush_l2arc"
            else f"Dry-run: would run '{act}' on ZFS pool '{pname}'."
        )
        res_dry: dict[str, Any] = {
            "dry_run": True,
            "pool": pname,
            "action": act,
            "commands": commands,
            "detail": detail,
        }
        if act == "flush_l2arc":
            res_dry["flushed_devices"] = flushed_devs
        return res_dry

    removed_cache_devs: list[str] = []
    try:
        for c in run_cmds:
            _run_zfs_cmd(c, timeout=180, error_code="ZPOOL_MANAGE_FAILED")
            if act == "flush_l2arc" and len(c) >= 4 and c[0] == "zpool" and c[1] == "remove":
                removed_cache_devs.append(c[3])
            if (len(c) >= 2 and c[0] == "wipefs") or (
                len(c) >= 2 and c[0] == "zpool" and c[1] in {"remove", "labelclear"}
            ):
                nc.udev_settle()
    except BaseException:
        if act == "flush_l2arc" and removed_cache_devs:
            try:
                _run_zfs_cmd(
                    ["zpool", "add", "-f", pname, "cache", *removed_cache_devs],
                    timeout=120,
                    error_code="ZPOOL_MANAGE_FAILED",
                )
            except Exception:
                pass
        raise
    nc.udev_settle()
    detail = (
        f"Flushed L2ARC cache ({', '.join(flushed_devs)}) on ZFS pool '{pname}'."
        if act == "flush_l2arc"
        else f"Executed '{act}' on ZFS pool '{pname}'."
    )
    res_live: dict[str, Any] = {
        "dry_run": False,
        "pool": pname,
        "action": act,
        "commands": commands,
        "detail": detail,
    }
    if act == "flush_l2arc":
        res_live["flushed_devices"] = flushed_devs
    return res_live


def export_zpool(pool_name: str, *, force: bool = False, dry_run: bool = False) -> dict[str, Any]:
    _require_tool("zpool")
    pname = validate_pool_name(pool_name)
    cmd = ["zpool", "export"] + (["-f"] if force else []) + [pname]
    if dry_run:
        return {"dry_run": True, "pool": pname, "commands": [format_cmd(cmd)]}
    _run_zfs_cmd(cmd, timeout=120, error_code="ZPOOL_EXPORT_FAILED")
    return {"dry_run": False, "pool": pname, "commands": [format_cmd(cmd)]}


def import_zpool(pool_name: str = "", *, force: bool = False, dry_run: bool = False) -> dict[str, Any]:
    _require_tool("zpool")
    cmd = ["zpool", "import"]
    if force:
        cmd.append("-f")
    if pool_name:
        cmd.append(validate_pool_name(pool_name))
    else:
        cmd.append("-a")
    if dry_run:
        return {"dry_run": True, "pool": pool_name or "all", "commands": [format_cmd(cmd)]}
    _run_zfs_cmd(cmd, timeout=120, error_code="ZPOOL_IMPORT_FAILED")
    nc.udev_settle()
    return {"dry_run": False, "pool": pool_name or "all", "commands": [format_cmd(cmd)]}


def destroy_zpool(
    pool_name: str,
    *,
    force: bool = False,
    clear_labels: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely destroy a ZFS pool (refuses pools containing OS/system mountpoints)."""
    _require_tool("zpool")
    pname = validate_pool_name(pool_name)
    pools = {p["name"]: p for p in query_zpools()}
    if pname not in pools:
        raise ZfsError("POOL_NOT_FOUND", f"ZFS pool '{pname}' not found.")

    ds_info = query_zfs_datasets(pool_filter=pname, strict=True)
    for ds in ds_info["datasets"]:
        if ds.get("protected"):
            raise ZfsError(
                "PROTECTED_DEVICE",
                f"Refusing to destroy ZFS pool '{pname}': dataset '{ds['name']}' is mounted on system path '{ds['resolved_mountpoint']}'.",
            )

    member_devs = list(pools[pname].get("all_devices") or [])
    run_cmds: list[list[str]] = [["zpool", "destroy"] + (["-f"] if force else []) + [pname]]
    if clear_labels:
        for d in member_devs:
            if d.startswith("/dev/"):
                run_cmds.append(["zpool", "labelclear", "-f", d])

    commands = [format_cmd(c) for c in run_cmds]
    if dry_run:
        return {
            "dry_run": True,
            "pool": pname,
            "member_devices": member_devs,
            "commands": commands,
            "detail": f"Dry-run: would destroy ZFS pool '{pname}'.",
        }

    _run_zfs_cmd(run_cmds[0], timeout=120, error_code="ZPOOL_DESTROY_FAILED")
    if clear_labels:
        for c in run_cmds[1:]:
            nc.run_capture(c, timeout=30)
    nc.udev_settle()
    return {
        "dry_run": False,
        "pool": pname,
        "member_devices": member_devs,
        "commands": commands,
        "detail": f"Destroyed ZFS pool '{pname}'.",
    }


# ---------------------------------------------------------------------------
# ZVOLs & Filesystem Datasets (Create, Tune, Format, Destroy)
# ---------------------------------------------------------------------------


def create_zfs_volume(
    dataset: str,
    *,
    size: str,
    sparse: bool = True,
    volblocksize: str = "64k",
    compression: str = "lz4",
    volmode: str = "full",
    sync: str = "standard",
    primarycache: str = "all",
    secondarycache: str = "all",
    logbias: str = "latency",
    create_parents: bool = True,
    filesystem: str = "none",
    fs_label: str = "",
    ntfs_cluster_size: int | str | None = None,
    init_game_dirs: bool = False,
    run_as_user: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Create a ZFS ZVOL (block volume for NTFS master or general use) and
    optionally partition & format it (NTFS with optional 64K cluster alignment,
    ext4, etc.) + initialize SteamLibrary/hoyo directories.
    """
    _require_tool("zfs")
    ds = validate_dataset_name(dataset, label="ZVOL dataset")
    if "/" not in ds:
        raise ZfsError(
            "VALIDATION_ERROR",
            f"ZVOL name must include pool prefix '<pool>/<volume>', got {dataset!r}.",
        )
    norm_size = normalize_size_str(size)
    vbs = validate_volblocksize(volblocksize)
    comp = validate_zfs_compression(compression)
    vmode = validate_volmode(volmode)
    sync_v = validate_sync(sync)
    pcache = validate_cache_mode(primarycache, "primarycache")
    scache = validate_cache_mode(secondarycache, "secondarycache")
    lbias = validate_logbias(logbias)

    fs_scheme = (filesystem or "none").strip().lower()
    allowed_fs = ("none", "gpt-ntfs", "mbr-ntfs", "raw-ntfs", "ntfs", "gpt-ext4", "mbr-ext4", "raw-ext4", "ext4")
    if fs_scheme not in allowed_fs:
        raise ZfsError("VALIDATION_ERROR", f"Unsupported filesystem scheme for ZVOL: {filesystem!r}.")
    if fs_scheme == "ntfs":
        fs_scheme = "raw-ntfs"
    elif fs_scheme == "ext4":
        fs_scheme = "raw-ext4"

    cmd = ["zfs", "create"]
    if create_parents:
        cmd.append("-p")
    if sparse:
        cmd.append("-s")
    cmd.extend([
        "-V", norm_size,
        "-b", vbs,
        "-o", f"compression={comp}",
        "-o", f"volmode={vmode}",
        "-o", f"sync={sync_v}",
        "-o", f"primarycache={pcache}",
        "-o", f"secondarycache={scache}",
        "-o", f"logbias={lbias}",
        ds,
    ])

    dev = zvol_dev_path(ds)
    commands = [format_cmd(cmd)]
    if fs_scheme != "none":
        cluster_note = f" (cluster={ntfs_cluster_size})" if ntfs_cluster_size else ""
        commands.append(f"# partition_and_format {dev} scheme={fs_scheme} label={fs_label or 'Games'}{cluster_note}")

    if dry_run:
        return {
            "dry_run": True,
            "dataset": ds,
            "dev_path": dev,
            "size": norm_size,
            "sparse": sparse,
            "volblocksize": vbs,
            "compression": comp,
            "volmode": vmode,
            "sync": sync_v,
            "primarycache": pcache,
            "secondarycache": scache,
            "filesystem": fs_scheme,
            "commands": commands,
            "detail": f"Dry-run: would create ZVOL '{ds}' ({norm_size}, sparse={sparse}, volblocksize={vbs}, compression={comp}).",
        }

    _run_zfs_cmd(cmd, timeout=120, error_code="ZVOL_CREATE_FAILED")
    nc.udev_settle()
    # Wait briefly for udev symlink /dev/zvol/<ds>
    for _ in range(20):
        if os.path.exists(dev):
            break
        time.sleep(0.25)

    format_res: dict[str, Any] | None = None
    if fs_scheme != "none":
        import storage_manager as sm
        try:
            format_res = sm.partition_and_format_device(
                dev,
                scheme=fs_scheme,
                label=fs_label or ("Games" if "ntfs" in fs_scheme else ""),
                ntfs_cluster_size=ntfs_cluster_size,
                init_game_dirs=init_game_dirs,
                run_as_user=run_as_user,
                dry_run=False,
            )
            commands = [format_cmd(cmd), *format_res.get("commands", [])]
        except Exception as exc:
            # Rollback ZVOL if formatting fails
            nc.run_capture(["zfs", "destroy", ds], timeout=60)
            if isinstance(exc, sm.StorageError):
                raise ZfsError(exc.code, exc.message, exc.detail) from exc
            raise ZfsError("ZVOL_FORMAT_FAILED", f"Created ZVOL '{ds}' but formatting failed (rolled back): {exc}") from exc

    return {
        "dry_run": False,
        "dataset": ds,
        "dev_path": dev,
        "size": norm_size,
        "sparse": sparse,
        "volblocksize": vbs,
        "compression": comp,
        "volmode": vmode,
        "sync": sync_v,
        "primarycache": pcache,
        "secondarycache": scache,
        "filesystem": fs_scheme,
        "format_result": format_res,
        "commands": commands,
        "detail": (
            f"Created ZVOL '{ds}' ({norm_size}, volblocksize={vbs}, compression={comp}, volmode={vmode}, sync={sync_v})"
            + (f" and formatted as {fs_scheme}" if fs_scheme != "none" else "")
            + "."
        ),
    }


def create_zfs_filesystem(
    dataset: str,
    *,
    mountpoint: str = "",
    compression: str = "lz4",
    atime: str = "off",
    sync: str = "standard",
    recordsize: str = "128k",
    casesensitivity: str = "sensitive",
    primarycache: str = "all",
    secondarycache: str = "all",
    logbias: str = "latency",
    quota: str = "",
    create_parents: bool = True,
    chown_user: str = "",
    set_steam_staging: bool = False,
    env_file: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Create a native ZFS filesystem dataset (e.g. dynamic `STEAM_DOWNLOAD_STAGING` or Wine prefix)."""
    _require_tool("zfs")
    ds = validate_dataset_name(dataset, label="ZFS dataset")
    if "/" not in ds:
        raise ZfsError("VALIDATION_ERROR", f"Dataset name must be '<pool>/<dataset>', got {dataset!r}.")
    comp = validate_zfs_compression(compression)
    atime_v = (atime or "off").strip().lower()
    if atime_v not in SUPPORTED_ZFS_ATIME:
        raise ZfsError("VALIDATION_ERROR", f"atime must be 'on' or 'off'.")
    sync_v = validate_sync(sync)
    rec = validate_recordsize(recordsize)
    csens = (casesensitivity or "sensitive").strip().lower()
    if csens not in SUPPORTED_ZFS_CASESENSITIVITY:
        raise ZfsError("VALIDATION_ERROR", f"Unsupported casesensitivity: {casesensitivity!r}.")
    pcache = validate_cache_mode(primarycache, "primarycache")
    scache = validate_cache_mode(secondarycache, "secondarycache")
    lbias = validate_logbias(logbias)

    mp_clean = (mountpoint or "").strip()
    if mp_clean and mp_clean not in {"none", "legacy"}:
        if not mp_clean.startswith("/") or ".." in mp_clean or _is_protected_mount(mp_clean):
            raise ZfsError("VALIDATION_ERROR", f"Unsafe or invalid mountpoint: {mountpoint!r}.")

    cmd = ["zfs", "create"]
    if create_parents:
        cmd.append("-p")
    cmd.extend([
        "-o", f"compression={comp}",
        "-o", f"atime={atime_v}",
        "-o", f"sync={sync_v}",
        "-o", f"recordsize={rec}",
        "-o", f"casesensitivity={csens}",
        "-o", f"primarycache={pcache}",
        "-o", f"secondarycache={scache}",
        "-o", f"logbias={lbias}",
    ])
    if mp_clean:
        cmd.extend(["-o", f"mountpoint={mp_clean}"])
    if quota and quota.strip().lower() not in {"none", "0"}:
        cmd.extend(["-o", f"quota={normalize_size_str(quota)}"])
    cmd.append(ds)

    commands = [format_cmd(cmd)]
    eff_mount = mp_clean if mp_clean and mp_clean not in {"none", "legacy"} else f"/{ds}"
    if chown_user and mp_clean not in {"none", "legacy"}:
        commands.append(format_cmd(["chown", f"{chown_user}:{chown_user}", eff_mount]))
    if set_steam_staging:
        if csens != "sensitive":
            raise ZfsError("VALIDATION_ERROR", "Steam staging dataset must use casesensitivity=sensitive.")
        commands.append(f"# set STEAM_DOWNLOAD_STAGING={eff_mount} in .env")

    if dry_run:
        return {
            "dry_run": True,
            "dataset": ds,
            "mountpoint": eff_mount,
            "compression": comp,
            "sync": sync_v,
            "commands": commands,
            "detail": f"Dry-run: would create ZFS dataset '{ds}' mounted at '{eff_mount}'.",
        }

    _run_zfs_cmd(cmd, timeout=120, error_code="ZFS_DATASET_CREATE_FAILED")

    # Resolve actual mountpoint from ZFS
    mp_res = nc.run_capture(["zfs", "get", "-Hp", "-o", "value", "mountpoint", ds], timeout=15)
    if mp_res.returncode == 0 and mp_res.stdout.strip() not in {"", "-", "none", "legacy"}:
        eff_mount = mp_res.stdout.strip()

    if chown_user and eff_mount.startswith("/") and os.path.isdir(eff_mount):
        try:
            uid, gid, _home = nc.lookup_user_info(chown_user)
            os.chown(eff_mount, uid, gid)
        except Exception:
            pass

    if set_steam_staging and eff_mount.startswith("/"):
        import storage_manager as sm
        target_env = nc.get_dotenv_path(env_file) or nc.DEFAULT_ENV_FILE
        sm.save_storage_paths_config(
            target_env,
            steam_download_staging=eff_mount,
            owner_user=chown_user or nc.resolve_default_run_as(env_file=env_file),
        )

    return {
        "dry_run": False,
        "dataset": ds,
        "mountpoint": eff_mount,
        "compression": comp,
        "sync": sync_v,
        "set_steam_staging": set_steam_staging,
        "commands": commands,
        "detail": f"Created ZFS dataset '{ds}' mounted at '{eff_mount}' (compression={comp}, sync={sync_v}).",
    }


def set_zfs_properties(
    dataset: str,
    properties: Mapping[str, Any],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Live-update ZFS dataset or ZVOL properties (compression, sync, cache, volmode, volsize, etc.)."""
    _require_tool("zfs")
    ds = validate_dataset_name(dataset, label="ZFS dataset")
    if not properties:
        raise ZfsError("VALIDATION_ERROR", "Provide at least one property to update.")

    validated: dict[str, str] = {}
    for raw_k, raw_v in properties.items():
        k = (raw_k or "").strip().lower()
        if raw_v is None or str(raw_v).strip() == "":
            continue
        v = str(raw_v).strip()
        if k == "compression":
            validated[k] = validate_zfs_compression(v)
        elif k == "sync":
            validated[k] = validate_sync(v)
        elif k == "primarycache":
            validated[k] = validate_cache_mode(v, "primarycache")
        elif k == "secondarycache":
            validated[k] = validate_cache_mode(v, "secondarycache")
        elif k == "volmode":
            validated[k] = validate_volmode(v)
        elif k == "logbias":
            validated[k] = validate_logbias(v)
        elif k == "atime":
            lv = v.lower()
            if lv not in SUPPORTED_ZFS_ATIME:
                raise ZfsError("VALIDATION_ERROR", f"Invalid atime value: {v!r}.")
            validated[k] = lv
        elif k == "recordsize":
            validated[k] = validate_recordsize(v)
        elif k == "volsize":
            validated[k] = normalize_size_str(v)
        elif k in {"quota", "refreservation"}:
            validated[k] = "none" if v.lower() in {"none", "0"} else normalize_size_str(v)
        elif k == "copies":
            if v not in {"1", "2", "3"}:
                raise ZfsError("VALIDATION_ERROR", "copies must be 1, 2, or 3.")
            validated[k] = v
        elif k == "volblocksize":
            raise ZfsError(
                "VALIDATION_ERROR",
                "volblocksize cannot be changed after ZVOL creation in OpenZFS.",
                "To change volblocksize, create a new ZVOL with the desired volblocksize and migrate data.",
            )
        else:
            raise ZfsError("VALIDATION_ERROR", f"Unsupported ZFS property: {raw_k!r}.")

    if not validated:
        raise ZfsError("VALIDATION_ERROR", "No non-empty ZFS properties specified.")

    run_cmds = [["zfs", "set", f"{k}={v}", ds] for k, v in validated.items()]
    commands = [format_cmd(c) for c in run_cmds]
    if dry_run:
        return {
            "dry_run": True,
            "dataset": ds,
            "properties": validated,
            "commands": commands,
            "detail": f"Dry-run: would update {len(validated)} property/properties on '{ds}'.",
        }

    for c in run_cmds:
        _run_zfs_cmd(c, timeout=60, error_code="ZFS_SET_FAILED")
    nc.udev_settle()
    return {
        "dry_run": False,
        "dataset": ds,
        "properties": validated,
        "commands": commands,
        "detail": f"Updated {', '.join(f'{k}={v}' for k, v in validated.items())} on '{ds}'.",
    }


def destroy_zfs_dataset(
    dataset: str,
    *,
    recursive: bool = False,
    force_configured: bool = False,
    protected_datasets: Sequence[str] = (),
    dry_run: bool = False,
) -> dict[str, Any]:
    _require_tool("zfs")
    ds = validate_dataset_name(dataset, label="ZFS dataset")
    if "/" not in ds:
        raise ZfsError(
            "VALIDATION_ERROR",
            f"Cannot destroy root pool dataset '{ds}' with zfs destroy; use destroy_zpool instead.",
        )
    if not force_configured:
        protected_hits = [
            p for p in protected_datasets
            if p == ds or (recursive and p.startswith(f"{ds}/"))
        ]
        if protected_hits:
            if ds in protected_hits:
                msg = (
                    f"Dataset '{ds}' is currently configured as a NAS game volume. "
                    "Pass force_configured=True to override."
                )
            else:
                descendants = ", ".join(sorted(set(protected_hits)))
                msg = (
                    f"Cannot recursively destroy '{ds}': descendant dataset(s) {descendants} "
                    "are currently configured as NAS game volume(s). Pass force_configured=True to override."
                )
            raise ZfsError("PROTECTED_LV", msg)

    # Check snapshots & dependent clones before destroying
    inv = query_zfs_datasets(pool_filter=ds, strict=True)
    for fs_row in inv["datasets"]:
        if (
            fs_row["name"] == ds or (recursive and fs_row["name"].startswith(f"{ds}/"))
        ) and fs_row.get("protected"):
            if fs_row["name"] == ds:
                msg = (
                    f"Refusing to destroy '{ds}': mounted on protected system path "
                    f"'{fs_row['resolved_mountpoint']}'."
                )
            else:
                msg = (
                    f"Refusing to recursively destroy '{ds}': descendant '{fs_row['name']}' "
                    f"is mounted on protected system path '{fs_row['resolved_mountpoint']}'."
                )
            raise ZfsError("PROTECTED_DEVICE", msg)
    dep_clones: list[str] = []
    for sn in inv["snapshots"]:
        if sn["dataset"] == ds or (recursive and sn["dataset"].startswith(f"{ds}/")):
            dep_clones.extend(sn.get("clones") or [])
    if dep_clones:
        raise ZfsError(
            "DATASET_HAS_CLONES",
            f"Cannot destroy '{ds}': dependent clone(s) still reference its snapshots: {', '.join(sorted(set(dep_clones)))}.",
            "Destroy or promote the dependent clones first.",
        )

    cmd = ["zfs", "destroy"]
    if recursive:
        cmd.append("-r")
    cmd.append(ds)

    if dry_run:
        return {
            "dry_run": True,
            "dataset": ds,
            "recursive": recursive,
            "commands": [format_cmd(cmd)],
            "detail": f"Dry-run: would destroy ZFS dataset '{ds}'.",
        }

    _run_zfs_cmd(cmd, timeout=120, error_code="ZFS_DESTROY_FAILED")
    nc.udev_settle()
    return {
        "dry_run": False,
        "dataset": ds,
        "recursive": recursive,
        "commands": [format_cmd(cmd)],
        "detail": f"Destroyed ZFS dataset '{ds}'.",
    }


# ---------------------------------------------------------------------------
# Snapshots, Rollback, Clones & Snapshot GC
# ---------------------------------------------------------------------------


def list_zfs_snapshots(dataset: str = "") -> list[dict[str, Any]]:
    inv = query_zfs_datasets(pool_filter=dataset)
    snaps = inv["snapshots"]
    if dataset:
        clean = validate_dataset_name(dataset)
        snaps = [s for s in snaps if s["dataset"] == clean]
    snaps.sort(key=lambda s: (s.get("createtxg") or 0, s["name"]))
    return snaps


def create_zfs_snapshot(
    dataset: str,
    snap_name: str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    _require_tool("zfs")
    ds = validate_dataset_name(dataset)
    sn = validate_snapshot_name(snap_name)
    full = f"{ds}@{sn}"
    cmd = ["zfs", "snapshot", full]
    if dry_run:
        return {
            "dry_run": True,
            "dataset": ds,
            "snapshot": sn,
            "full_name": full,
            "commands": [format_cmd(cmd)],
            "detail": f"Dry-run: would create snapshot '{full}'.",
        }
    _run_zfs_cmd(cmd, timeout=60, error_code="ZFS_SNAPSHOT_FAILED")
    return {
        "dry_run": False,
        "dataset": ds,
        "snapshot": sn,
        "full_name": full,
        "commands": [format_cmd(cmd)],
        "detail": f"Created ZFS snapshot '{full}'.",
    }


def ensure_master_generation_snapshot(
    master_dataset: str,
    generation: int = 0,
    *,
    logger: Any = None,
    dry_run: bool = False,
) -> str:
    """
    Ensure an immutable snapshot `<master_dataset>@gen_<generation>` exists for
    cloning. If `@gen_<generation>` already exists:
      - Reuses it if master has `written == 0` since it (zero changes).
      - Otherwise creates `@gen_<generation>_<YYYYMMDD-HHMMSS>` so clones always
        capture the latest quiescent state.
    """
    ds = validate_dataset_name(master_dataset)
    base_name = f"gen_{max(0, int(generation))}"
    existing = list_zfs_snapshots(ds)
    by_name = {s["snapshot"]: s for s in existing}

    if base_name in by_name:
        # Check bytes written since this snapshot (not cumulative dataset `written`).
        res = nc.run_capture(
            ["zfs", "get", "-Hp", "-o", "value", f"written@{base_name}", ds], timeout=15
        )
        written_since = _safe_int(res.stdout.strip()) if res.returncode == 0 else None
        latest_snap = existing[-1]["snapshot"] if existing else ""
        if latest_snap == base_name and written_since == 0:
            if logger and hasattr(logger, "log"):
                logger.log(
                    f"[ZFS] Reusing clean master snapshot {ds}@{base_name} (written@{base_name}=0)."
                )
            return f"{ds}@{base_name}"
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        snap_name = f"{base_name}_{ts}"
        # Avoid collision within the same second
        suffix = 1
        while snap_name in by_name:
            snap_name = f"{base_name}_{ts}_{suffix}"
            suffix += 1
    else:
        snap_name = base_name

    full = f"{ds}@{snap_name}"
    if dry_run:
        if logger and hasattr(logger, "log"):
            logger.log(f"[ZFS][DRY-RUN] Would snapshot {full}")
        return full

    create_zfs_snapshot(ds, snap_name, dry_run=False)
    if logger and hasattr(logger, "log"):
        logger.log(f"[ZFS] Created immutable master snapshot {full}")
    return full


def create_pre_mutation_snapshot(
    master_dataset: str,
    tag: str = "pre-update",
    *,
    logger: Any = None,
    dry_run: bool = False,
) -> str | None:
    """Create a zero-cost rollback snapshot `<master>@<tag>-<YYYYMMDD-HHMMSS>` before mutating master."""
    if not shutil.which("zfs"):
        return None
    ds = validate_dataset_name(master_dataset)
    clean_tag = re.sub(r"[^A-Za-z0-9_.-]+", "-", (tag or "pre-update").strip()).strip("-") or "pre-update"
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    snap_name = f"{clean_tag}-{ts}"
    full = f"{ds}@{snap_name}"
    if dry_run:
        if logger and hasattr(logger, "log"):
            logger.log(f"[ZFS][DRY-RUN] Would create pre-mutation rollback snapshot {full}")
        return full
    try:
        create_zfs_snapshot(ds, snap_name, dry_run=False)
        if logger and hasattr(logger, "log"):
            logger.log(f"[ZFS] Created rollback snapshot {full}")
        return full
    except ZfsError as exc:
        if logger and hasattr(logger, "log"):
            logger.log(f"[ZFS][WARN] Could not create rollback snapshot {full}: {exc.message}")
        return None


def rollback_zfs_snapshot(
    dataset: str,
    snap_name: str,
    *,
    destroy_later_snaps: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Atomically roll back a ZFS dataset/ZVOL to `<dataset>@<snap_name>`.
    Refuses if later snapshots have dependent clones unless those clones are
    destroyed/refreshed first (never silently uses `-R`).
    """
    _require_tool("zfs")
    ds = validate_dataset_name(dataset)
    sn = validate_snapshot_name(snap_name)
    full = f"{ds}@{sn}"

    snaps = list_zfs_snapshots(ds)
    target_idx = next((i for i, s in enumerate(snaps) if s["snapshot"] == sn), None)
    if target_idx is None:
        raise ZfsError("SNAPSHOT_NOT_FOUND", f"Snapshot '{full}' not found.")

    later_snaps = snaps[target_idx + 1:]
    if later_snaps:
        later_clones: list[str] = []
        for ls in later_snaps:
            later_clones.extend(ls.get("clones") or [])
        if later_clones:
            raise ZfsError(
                "ROLLBACK_BLOCKED_BY_CLONES",
                f"Cannot roll back '{ds}' to '@{sn}': newer snapshot(s) have active clone(s): {', '.join(sorted(set(later_clones)))}.",
                "Refresh or remove clones depending on newer snapshots before rolling back.",
            )
        if not destroy_later_snaps:
            raise ZfsError(
                "ROLLBACK_HAS_NEWER_SNAPSHOTS",
                f"Snapshot '@{sn}' is not the latest snapshot ({len(later_snaps)} newer snapshot(s) exist).",
                "Enable 'Destroy newer snapshots (-r)' to roll back past them.",
            )

    cmd = ["zfs", "rollback"]
    if destroy_later_snaps and later_snaps:
        cmd.append("-r")
    cmd.append(full)

    if dry_run:
        return {
            "dry_run": True,
            "dataset": ds,
            "snapshot": sn,
            "full_name": full,
            "destroyed_later_snapshots": [s["name"] for s in later_snaps] if destroy_later_snaps else [],
            "commands": [format_cmd(cmd)],
            "detail": f"Dry-run: would roll back '{ds}' to '{full}'.",
        }

    _run_zfs_cmd(cmd, timeout=120, error_code="ZFS_ROLLBACK_FAILED")
    nc.udev_settle()
    return {
        "dry_run": False,
        "dataset": ds,
        "snapshot": sn,
        "full_name": full,
        "destroyed_later_snapshots": [s["name"] for s in later_snaps] if destroy_later_snaps else [],
        "commands": [format_cmd(cmd)],
        "detail": f"Rolled back '{ds}' to '{full}'.",
    }


def destroy_zfs_snapshot(
    full_snap_name: str,
    *,
    defer: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    _require_tool("zfs")
    ds, sn = validate_full_snapshot_name(full_snap_name)
    full = f"{ds}@{sn}"

    snaps = list_zfs_snapshots(ds)
    match = next((s for s in snaps if s["snapshot"] == sn), None)
    if match is None:
        raise ZfsError("SNAPSHOT_NOT_FOUND", f"Snapshot '{full}' not found.")
    if match.get("clones") and not defer:
        raise ZfsError(
            "SNAPSHOT_HAS_CLONES",
            f"Cannot destroy snapshot '{full}': still referenced by clone(s): {', '.join(match['clones'])}.",
            "Refresh those clones onto a newer snapshot first, or use deferred destroy (-d).",
        )

    cmd = ["zfs", "destroy"] + (["-d"] if defer else []) + [full]
    if dry_run:
        return {
            "dry_run": True,
            "full_name": full,
            "commands": [format_cmd(cmd)],
            "detail": f"Dry-run: would destroy snapshot '{full}'.",
        }
    _run_zfs_cmd(cmd, timeout=60, error_code="ZFS_SNAPSHOT_DESTROY_FAILED")
    return {
        "dry_run": False,
        "full_name": full,
        "commands": [format_cmd(cmd)],
        "detail": f"Destroyed snapshot '{full}'.",
    }


def gc_master_snapshots(
    master_dataset: str,
    *,
    keep_recent: int = 3,
    prefixes: Sequence[str] = ("gen_", "pre-update-", "pre-merge-"),
    logger: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Garbage-collect old automated snapshots (`@gen_*`, `@pre-update-*`, `@pre-merge-*`)
    that have ZERO dependent clones while keeping the newest `keep_recent` per prefix
    group for instant rollback.
    """
    if not shutil.which("zfs"):
        return {"destroyed": [], "kept": [], "skipped_clones": [], "commands": []}
    ds = validate_dataset_name(master_dataset)
    keep = max(1, int(keep_recent))
    snaps = list_zfs_snapshots(ds)

    destroyed: list[str] = []
    kept: list[str] = []
    skipped_clones: list[str] = []
    commands: list[str] = []

    # Group automated snapshots by prefix so keeping 3 @gen_ snaps doesn't evict @pre-update- snaps or vice versa
    for pref in prefixes:
        matching = [s for s in snaps if s["snapshot"].startswith(pref)]
        if len(matching) <= keep:
            kept.extend(s["name"] for s in matching)
            continue
        # Oldest first; preserve the newest `keep`
        candidates = matching[:-keep]
        kept.extend(s["name"] for s in matching[-keep:])
        for s in candidates:
            if s.get("clones"):
                skipped_clones.append(s["name"])
                continue
            cmd = ["zfs", "destroy", s["name"]]
            commands.append(format_cmd(cmd))
            if not dry_run:
                res = nc.run_capture(cmd, timeout=60)
                if res.returncode == 0:
                    destroyed.append(s["name"])
                    if logger and hasattr(logger, "log"):
                        logger.log(f"[ZFS][GC] Destroyed unreferenced snapshot {s['name']}")
            else:
                destroyed.append(s["name"])

    return {
        "dry_run": dry_run,
        "dataset": ds,
        "keep_recent": keep,
        "destroyed": destroyed,
        "kept": kept,
        "skipped_clones": skipped_clones,
        "commands": commands,
        "detail": (
            f"{'Dry-run: would destroy' if dry_run else 'Destroyed'} {len(destroyed)} old snapshot(s); "
            f"kept {len(kept)}, skipped {len(skipped_clones)} with active clone(s)."
        ),
    }


def create_zfs_clone(
    master_dataset: str,
    clone_dataset: str,
    *,
    snapshot_name: str | None = None,
    generation: int = 0,
    volmode: str = "dev",
    sync: str = "disabled",
    compression: str | None = None,
    primarycache: str | None = None,
    secondarycache: str | None = None,
    logger: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Create a ZFS ZVOL clone from `<master_dataset>@<snap>` with optimal ephemeral
    gaming-client settings (`volmode=dev`, `sync=disabled` by default).
    """
    _require_tool("zfs")
    mds = validate_dataset_name(master_dataset, label="master ZVOL")
    cds = validate_dataset_name(clone_dataset, label="clone ZVOL")
    vmode = validate_volmode(volmode)
    sync_v = validate_sync(sync)

    if snapshot_name:
        if "@" in snapshot_name:
            snap_ds, snap_leaf = validate_full_snapshot_name(snapshot_name)
            if snap_ds != mds:
                raise ZfsError("VALIDATION_ERROR", f"Snapshot '{snapshot_name}' does not belong to master '{mds}'.")
            full_snap = f"{mds}@{snap_leaf}"
        else:
            full_snap = f"{mds}@{validate_snapshot_name(snapshot_name)}"
    else:
        full_snap = ensure_master_generation_snapshot(mds, generation=generation, logger=logger, dry_run=dry_run)

    cmd = [
        "zfs", "clone", "-p",
        "-o", f"volmode={vmode}",
        "-o", f"sync={sync_v}",
    ]
    if compression:
        cmd.extend(["-o", f"compression={validate_zfs_compression(compression)}"])
    if primarycache:
        cmd.extend(["-o", f"primarycache={validate_cache_mode(primarycache, 'primarycache')}"])
    if secondarycache:
        cmd.extend(["-o", f"secondarycache={validate_cache_mode(secondarycache, 'secondarycache')}"])
    cmd.extend([full_snap, cds])

    commands = [format_cmd(cmd)]
    dev = zvol_dev_path(cds)
    if dry_run:
        return {
            "dry_run": True,
            "master_dataset": mds,
            "clone_dataset": cds,
            "origin_snapshot": full_snap,
            "dev_path": dev,
            "volmode": vmode,
            "sync": sync_v,
            "commands": commands,
            "detail": f"Dry-run: would clone '{full_snap}' -> '{cds}' (volmode={vmode}, sync={sync_v}).",
        }

    _run_zfs_cmd(cmd, timeout=60, error_code="ZFS_CLONE_FAILED")
    nc.udev_settle()
    for _ in range(20):
        if os.path.exists(dev):
            break
        time.sleep(0.25)

    return {
        "dry_run": False,
        "master_dataset": mds,
        "clone_dataset": cds,
        "origin_snapshot": full_snap,
        "dev_path": dev,
        "volmode": vmode,
        "sync": sync_v,
        "commands": commands,
        "detail": f"Created ZFS clone '{cds}' from '{full_snap}' (volmode={vmode}, sync={sync_v}).",
    }


def recreate_zfs_clone(
    container: str,
    master_vol: str,
    clone_vol: str,
    *,
    snapshot_name: str | None = None,
    generation: int = 0,
    volmode: str = "dev",
    sync: str = "disabled",
    logger: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Destroy an existing idle ZFS clone ZVOL (if present) and recreate it fresh from
    the latest immutable master snapshot (`@gen_<N>`).
    """
    mds = zvol_dataset_name(container, master_vol)
    cds = zvol_dataset_name(container, clone_vol)
    existing = get_zvol_as_lv_info(container, clone_vol)

    resolved_snapshot: str | None = None
    if snapshot_name:
        if "@" in snapshot_name:
            snap_ds, snap_leaf = validate_full_snapshot_name(snapshot_name)
            if snap_ds != mds:
                raise ZfsError(
                    "VALIDATION_ERROR",
                    f"Snapshot '{snapshot_name}' does not belong to master '{mds}'.",
                )
            resolved_snapshot = f"{mds}@{snap_leaf}"
        else:
            resolved_snapshot = f"{mds}@{validate_snapshot_name(snapshot_name)}"

    if dry_run:
        snap_desc = resolved_snapshot or (
            snapshot_name or f"{mds}@gen_{generation}"
        )
        if logger and hasattr(logger, "log"):
            logger.log(
                f"[ZFS][DRY-RUN] Would destroy {cds} (if present) and "
                f"`zfs clone -o volmode={volmode} -o sync={sync} {snap_desc} {cds}`"
            )
        return {
            "dry_run": True,
            "clone_dataset": cds,
            "origin_snapshot": snap_desc,
            "commands": [
                format_cmd(["zfs", "destroy", cds]),
                format_cmd(["zfs", "clone", "-p", "-o", f"volmode={volmode}", "-o", f"sync={sync}", snap_desc, cds]),
            ],
        }

    # Resolve/validate the target snapshot BEFORE destroying an existing clone.
    if resolved_snapshot is not None:
        snap_leaf = resolved_snapshot.split("@", 1)[1]
        existing_snaps = list_zfs_snapshots(mds)
        if not any(str(s.get("snapshot") or "") == snap_leaf for s in existing_snaps):
            raise ZfsError(
                "SNAPSHOT_NOT_FOUND",
                f"Snapshot '{resolved_snapshot}' not found; leaving existing clone untouched.",
            )
        full_snap = resolved_snapshot
    else:
        full_snap = ensure_master_generation_snapshot(
            mds, generation=generation, logger=logger, dry_run=False
        )

    if existing is not None:
        if existing.is_open:
            raise nc.SafetyAbortError(
                f"ZVOL clone {cds} is still OPEN after detach; refusing to destroy."
            )
        if logger and hasattr(logger, "log"):
            logger.log(f"[ZFS] Destroying old ZVOL clone {cds} ...")
        _run_zfs_cmd(["zfs", "destroy", cds], timeout=60, error_code="ZFS_DESTROY_FAILED")
        nc.udev_settle()
    else:
        if logger and hasattr(logger, "log"):
            logger.log(f"[ZFS] Clone {cds} does not exist yet; creating fresh clone.")

    res = create_zfs_clone(
        mds,
        cds,
        snapshot_name=full_snap,
        generation=generation,
        volmode=volmode,
        sync=sync,
        logger=logger,
        dry_run=False,
    )
    if logger and hasattr(logger, "log"):
        logger.log(f"[ZFS] Cloned {res['origin_snapshot']} -> {cds} (volmode={volmode}, sync={sync})")
    return res


# ---------------------------------------------------------------------------
# Guided One-Shot ZFS Gaming NAS Stack Wizard
# ---------------------------------------------------------------------------


def setup_zfs_nas_stack(
    pool_name: str,
    *,
    use_existing_pool: bool = False,
    devices: Sequence[str] = (),
    raid_type: str = "raidz1",
    custom_vdevs: Sequence[Mapping[str, Any]] | None = None,
    ashift: int = 12,
    autotrim: str = "on",
    pool_compression: str = "lz4",
    cache_devices: Sequence[str] = (),
    log_devices: Sequence[str] = (),
    special_devices: Sequence[str] = (),
    spare_devices: Sequence[str] = (),
    force: bool = False,
    wipe_signatures: bool = False,
    parent_dataset: str = "",
    master_name: str = "lv_game_master",
    master_size: str = "2T",
    master_sparse: bool = True,
    volblocksize: str = "64k",
    master_compression: str = "lz4",
    master_sync: str = "standard",
    master_volmode: str = "full",
    filesystem: str = "gpt-ntfs",
    fs_label: str = "Games",
    ntfs_cluster_size: int | str | None = 65536,
    init_game_dirs: bool = True,
    create_staging_dataset: bool = False,
    staging_dataset_name: str = "steam_staging",
    staging_mount_point: str = "/mnt/steam-staging",
    staging_quota: str = "",
    initial_clones: Sequence[str] = (),
    run_as_user: str = "",
    save_env_paths: bool = True,
    env_file: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    End-to-end guided OpenZFS Gaming NAS provisioning wizard:
      1. Create new ZFS pool (or validate existing pool)
      2. Create master ZVOL (`volblocksize=64k`, `compression=lz4`, `volmode=full`)
      3. Partition & format master ZVOL to NTFS (with 64K cluster alignment) + init SteamLibrary/hoyo
      4. Create baseline `@gen_0` immutable snapshot
      5. Optionally create fast ZFS dataset for `STEAM_DOWNLOAD_STAGING`
      6. Optionally create initial PC clones (`volmode=dev`, `sync=disabled`)
      7. Optionally persist `NAS_STORAGE_BACKEND=zfs`, `NAS_ZFS_POOL`, `NAS_ZFS_PARENT_DATASET`,
         `NAS_MASTER_LV`, `NAS_CLONES`, `STEAM_DOWNLOAD_STAGING` to `.env`
    """
    pname = validate_pool_name(pool_name)
    parent = validate_parent_dataset(parent_dataset)
    if parent:
        if parent == pname:
            parent = ""
            container = pname
        elif parent.startswith(f"{pname}/"):
            parent = parent[len(pname) + 1 :]
            container = f"{pname}/{parent}"
        elif "/" in parent:
            raise ZfsError(
                "VALIDATION_ERROR",
                f"Parent dataset '{parent}' belongs to a different pool than '{pname}'.",
                f"Use a relative dataset name or a path under '{pname}/'.",
            )
        else:
            container = f"{pname}/{parent}"
    else:
        container = pname
    mname = validate_dataset_name(f"{pname}/{master_name}").rsplit("/", 1)[-1]
    master_ds = zvol_dataset_name(container, mname)

    commands: list[str] = []
    pool_res: dict[str, Any] | None = None

    if not use_existing_pool:
        pool_res = create_zpool(
            pname,
            devices,
            raid_type=raid_type,
            custom_vdevs=custom_vdevs,
            ashift=ashift,
            autotrim=autotrim,
            compression=pool_compression,
            atime="off",
            cache_devices=cache_devices,
            log_devices=log_devices,
            special_devices=special_devices,
            spare_devices=spare_devices,
            force=force,
            wipe_signatures=wipe_signatures,
            dry_run=dry_run,
        )
        commands.extend(pool_res.get("commands", []))
    else:
        existing_pools = {p["name"] for p in query_zpools()}
        if pname not in existing_pools:
            raise ZfsError("POOL_NOT_FOUND", f"Existing ZFS pool '{pname}' not found.")

    zvol_res = create_zfs_volume(
        master_ds,
        size=master_size,
        sparse=master_sparse,
        volblocksize=volblocksize,
        compression=master_compression,
        volmode=master_volmode,
        sync=master_sync,
        filesystem=filesystem,
        fs_label=fs_label,
        ntfs_cluster_size=ntfs_cluster_size,
        init_game_dirs=init_game_dirs,
        run_as_user=run_as_user,
        dry_run=dry_run,
    )
    commands.extend(zvol_res.get("commands", []))

    snap_res = create_zfs_snapshot(master_ds, "gen_0", dry_run=dry_run)
    commands.extend(snap_res.get("commands", []))

    staging_res: dict[str, Any] | None = None
    if create_staging_dataset:
        st_ds = zvol_dataset_name(container, staging_dataset_name or "steam_staging")
        staging_res = create_zfs_filesystem(
            st_ds,
            mountpoint=staging_mount_point or "/mnt/steam-staging",
            compression="lz4",
            atime="off",
            sync="disabled",
            recordsize="128k",
            casesensitivity="sensitive",
            quota=staging_quota,
            chown_user=run_as_user,
            set_steam_staging=False,  # Handled in save_env_paths below
            dry_run=dry_run,
        )
        commands.extend(staging_res.get("commands", []))

    created_clones: list[dict[str, Any]] = []
    clean_clones = [c.strip() for c in initial_clones if c and c.strip()]
    for cname in clean_clones:
        cds = zvol_dataset_name(container, cname)
        cres = create_zfs_clone(
            master_ds,
            cds,
            snapshot_name="gen_0",
            volmode="dev",
            sync="disabled",
            dry_run=dry_run,
        )
        commands.extend(cres.get("commands", []))
        created_clones.append(cres)

    if save_env_paths:
        commands.append(
            f"# update .env: NAS_STORAGE_BACKEND=zfs NAS_ZFS_POOL={pname} "
            f"NAS_ZFS_PARENT_DATASET={parent} NAS_MASTER_LV={mname}"
        )
        if not dry_run:
            import storage_manager as sm
            target_env = nc.get_dotenv_path(env_file) or nc.DEFAULT_ENV_FILE
            sm.save_storage_paths_config(
                target_env,
                storage_backend="zfs",
                zfs_pool=pname,
                zfs_parent_dataset=parent,
                master_lv=mname,
                steam_download_staging=(staging_res["mountpoint"] if staging_res else None),
                owner_user=run_as_user or nc.resolve_default_run_as(env_file=env_file),
            )
            if clean_clones:
                nc.upsert_env_file(
                    target_env,
                    {"NAS_CLONES": ",".join(clean_clones)},
                    owner_user=run_as_user or nc.resolve_default_run_as(env_file=env_file),
                )

    return {
        "dry_run": dry_run,
        "pool": pname,
        "parent_dataset": parent,
        "container": container,
        "master_dataset": master_ds,
        "master_name": mname,
        "dev_path": zvol_dev_path(master_ds),
        "baseline_snapshot": f"{master_ds}@gen_0",
        "pool_result": pool_res,
        "zvol_result": zvol_res,
        "staging_result": staging_res,
        "created_clones": created_clones,
        "commands": commands,
        "detail": (
            f"{'Dry-run: would provision' if dry_run else 'Provisioned'} OpenZFS gaming NAS stack: "
            f"master '{master_ds}' ({master_size}, {volblocksize}, {master_compression})"
            + (f", {len(created_clones)} clone(s)" if created_clones else "")
            + "."
        ),
    }


# ---------------------------------------------------------------------------
# Aggregate ZFS Inventory (for Storage Manager & Cockpit Web UI)
# ---------------------------------------------------------------------------


def collect_zfs_inventory(
    *,
    env_file: Path | None = None,
    include_arc: bool = True,
) -> dict[str, Any]:
    tools = detect_zfs_tools()
    pools = query_zpools() if tools["zpool"] else []
    ds_bundle = query_zfs_datasets() if tools["zfs"] else {"datasets": [], "zvols": [], "snapshots": []}
    arc_stats = read_zfs_arc_stats() if include_arc else {}
    tuning = read_zfs_module_params()
    presets = get_zfs_tuning_presets(arc_stats.get("host_ram_total_bytes") if arc_stats else None)
    dyn_state = _read_dynamic_arc_state()

    backend = nc.resolve_default_storage_backend(env_file=env_file)
    cfg_pool = nc.resolve_default_zfs_pool(env_file=env_file)
    cfg_parent = nc.resolve_default_zfs_parent_dataset(env_file=env_file)
    cfg_container = nc.resolve_zfs_dataset_prefix(pool=cfg_pool, parent=cfg_parent, env_file=env_file)
    cfg_master = nc.resolve_default_master_lv(env_file=env_file)
    cfg_clones = set(nc.resolve_default_clones(env_file=env_file))
    cfg_staging = nc.resolve_env_value("STEAM_DOWNLOAD_STAGING", "", env_file=env_file)

    master_ds = zvol_dataset_name(cfg_container, cfg_master) if cfg_container else ""
    clone_ds_set = {zvol_dataset_name(cfg_container, c) for c in cfg_clones} if cfg_container else set()

    # Enrich ZVOLs with role & snapshot counts
    snap_count_by_ds: dict[str, int] = {}
    for sn in ds_bundle["snapshots"]:
        snap_count_by_ds[sn["dataset"]] = snap_count_by_ds.get(sn["dataset"], 0) + 1

    for zv in ds_bundle["zvols"]:
        if master_ds and zv["name"] == master_ds:
            zv["role"] = "master"
        elif zv["name"] in clone_ds_set or zv.get("is_clone"):
            zv["role"] = "clone"
        else:
            zv["role"] = "zvol"
        zv["snapshot_count"] = snap_count_by_ds.get(zv["name"], 0)

    for ds in ds_bundle["datasets"]:
        mp = ds.get("resolved_mountpoint") or ""
        if cfg_staging and mp and os.path.normpath(mp) == os.path.normpath(cfg_staging):
            ds["role"] = "staging"
        elif ds["name"] == ds["pool"]:
            ds["role"] = "pool-root"
        else:
            ds["role"] = "dataset"
        ds["snapshot_count"] = snap_count_by_ds.get(ds["name"], 0)

    has_l2arc = any(bool(p.get("cache_devices")) for p in pools)
    daytime_mb = nc.resolve_default_zfs_arc_daytime_mb(env_file=env_file)
    vm_mb = nc.resolve_default_zfs_arc_vm_mb(env_file=env_file)

    return {
        "tools": tools,
        "available": tools["zfs_available"],
        "module_loaded": tools["zfs_module_loaded"],
        "active_backend": backend,
        "supported_raid_types": [
            {"type": k, "min_devices": v["min_devices"], "label": v["label"]}
            for k, v in SUPPORTED_ZFS_RAID_TYPES.items()
        ],
        "supported_compressions": list(SUPPORTED_ZFS_COMPRESSIONS),
        "supported_volblocksizes": list(SUPPORTED_ZFS_VOLBLOCKSIZES),
        "supported_recordsizes": list(SUPPORTED_ZFS_RECORDSIZES),
        "supported_sync_modes": list(SUPPORTED_ZFS_SYNC_MODES),
        "supported_volmodes": list(SUPPORTED_ZFS_VOLMODES),
        "supported_cache_modes": list(SUPPORTED_ZFS_CACHE_MODES),
        "supported_logbias": list(SUPPORTED_ZFS_LOGBIAS),
        "supported_ashifts": list(SUPPORTED_ZFS_ASHIFTS),
        "pools": pools,
        "datasets": ds_bundle["datasets"],
        "zvols": ds_bundle["zvols"],
        "snapshots": ds_bundle["snapshots"],
        "arc_stats": arc_stats,
        "tuning": tuning,
        "presets": presets,
        "has_l2arc": has_l2arc,
        "dynamic_arc": {
            "daytime_mb": daytime_mb,
            "vm_mb": vm_mb,
            "currently_shrunk": bool(dyn_state and dyn_state.get("shrunk")),
            "state": dyn_state,
            "l2arc_header_warning": bool(has_l2arc and 0 < vm_mb < 1024),
        },
        "config": {
            "pool": cfg_pool,
            "parent_dataset": cfg_parent,
            "container": cfg_container,
            "master_dataset": master_ds,
            "max_pool_pct": nc.resolve_default_zfs_max_pool_pct(env_file=env_file),
            "snap_keep": nc.resolve_default_zfs_snap_keep(env_file=env_file),
        },
    }
