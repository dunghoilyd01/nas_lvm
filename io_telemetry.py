#!/usr/bin/env python3
"""
Per-Client / All-Client Disk I/O Telemetry (`io_telemetry.py`)
==============================================================
Read-only telemetry for served iSCSI PC clones, built only on kernel interfaces
that are already available on the NAS host:

  - `/proc/diskstats` per clone block device (LVM `dm-N` or ZFS ZVOL `zdN`) for
    read/write throughput, IOPS, average block-layer latency (`read_ms/reads`,
    `write_ms/writes`, equivalent to iostat `r_await`/`w_await`), and queue depth.
  - Existing LVM `lvs` cache counters (`dm-cache` / `dm-writecache`) and OpenZFS
    `/proc/spl/kstat/zfs/arcstats` (ARC / L2ARC) counters for SHARED cache
    hit/miss telemetry. LVM and ZFS caches are shared by the master and all
    clones, so hit/miss rates are never attributed to an individual client.
  - Deterministic, advisory-only improvement suggestions. Nothing here applies
    host changes.

No new packages or privileged operations are required for the default stream.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, Sequence
import os
from pathlib import Path
import time
from typing import Any

import nas_common as nc
import storage_manager as sm
import zfs_backend as zb

SECTOR_BYTES = 512
ROLLING_WINDOWS: tuple[tuple[str, float], ...] = (("avg_1m", 60.0), ("avg_5m", 300.0))
HISTORY_MAX_AGE_SEC = 300.0
DEFAULT_CACHE_INTERVAL_SEC = 5.0

# Counter tuple layout used for baselines / rolling windows.
_C_READS = 0
_C_WRITES = 1
_C_SEC_READ = 2
_C_SEC_WRITE = 3
_C_READ_MS = 4
_C_WRITE_MS = 5


def _safe_pct(hits: Any, misses: Any) -> float | None:
    if hits is None or misses is None:
        return None
    h, m = int(hits), int(misses)
    if h < 0 or m < 0 or (h + m) <= 0:
        return None
    return round((h / (h + m)) * 100.0, 2)


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# Clone block-device resolution
# ---------------------------------------------------------------------------


def _stat_counters(stat: Mapping[str, Any]) -> tuple[int, int, int, int, int, int]:
    return (
        int(stat.get("reads_completed", 0) or 0),
        int(stat.get("writes_completed", 0) or 0),
        int(stat.get("sectors_read", 0) or 0),
        int(stat.get("sectors_written", 0) or 0),
        int(stat.get("read_ms", 0) or 0),
        int(stat.get("write_ms", 0) or 0),
    )


def resolve_clone_device(
    vg: str,
    clone_lv: str,
    backend: str,
    *,
    dev_path_fn: Callable[..., str] | None = None,
    stat_fn: Callable[[str | Path], Any] = os.stat,
    realpath_fn: Callable[[str | Path], str] = os.path.realpath,
    sys_block_root: Path = Path("/sys/block"),
    sys_dev_block_root: Path = Path("/sys/dev/block"),
) -> dict[str, Any]:
    """
    Resolve a clone LV/ZVOL to its current kernel block-device name and a stable
    per-device identity. Identity changes when a clone is recreated/refreshed,
    which tells callers to reset cumulative counter baselines.
    """
    out: dict[str, Any] = {
        "clone_lv": clone_lv,
        "available": False,
        "dev_path": "",
        "kname": "",
        "major_minor": "",
        "identity": "",
        "error": "",
    }
    path_fn = dev_path_fn or nc.volume_dev_path
    try:
        dev_path = str(path_fn(vg, clone_lv, backend=backend))
        out["dev_path"] = dev_path
        st = stat_fn(dev_path)
        rdev = int(getattr(st, "st_rdev", 0) or 0)
        if rdev <= 0:
            out["error"] = "not a block device"
            return out
        major, minor = os.major(rdev), os.minor(rdev)
        out["major_minor"] = f"{major}:{minor}"
        real = str(realpath_fn(dev_path))
        kname = Path(real).name
        uevent = _read_text(sys_dev_block_root / f"{major}:{minor}" / "uevent")
        for line in uevent.splitlines():
            if line.startswith("DEVNAME="):
                kname = line.split("=", 1)[1].strip() or kname
                break
        if not kname:
            out["error"] = "could not determine kernel block name"
            return out
        out["kname"] = kname

        parts = [kname, f"{major}:{minor}"]
        dm_uuid = _read_text(sys_block_root / kname / "dm" / "uuid")
        if dm_uuid:
            parts.append(f"dm:{dm_uuid}")
        else:
            try:
                sys_st = stat_fn(sys_block_root / kname)
                parts.append(f"sys:{getattr(sys_st, 'st_ino', 0)}:{getattr(sys_st, 'st_ctime_ns', 0)}")
            except OSError:
                parts.append(f"real:{real}")
        out["identity"] = "|".join(parts)
        out["available"] = True
        return out
    except (OSError, ValueError) as exc:
        out["error"] = str(exc)
        return out


def resolve_clone_devices(
    vg: str,
    clones: Sequence[str],
    backend: str,
    **kwargs: Any,
) -> dict[str, dict[str, Any]]:
    return {c: resolve_clone_device(vg, c, backend, **kwargs) for c in clones}


# ---------------------------------------------------------------------------
# Interval metrics from `/proc/diskstats`
# ---------------------------------------------------------------------------


def _subtract(curr: Sequence[int], prev: Sequence[int]) -> tuple[int, int, int, int, int, int] | None:
    """Return non-negative counter deltas, or None if counters reset / went backwards."""
    deltas = tuple(int(c) - int(p) for c, p in zip(curr, prev))
    if any(d < 0 for d in deltas):
        return None
    return deltas  # type: ignore[return-value]


def _metrics_from_delta(
    delta: tuple[int, int, int, int, int, int],
    elapsed_sec: float,
    *,
    queue_depth: int = 0,
) -> dict[str, Any]:
    dt = max(float(elapsed_sec), 1e-6)
    d_reads, d_writes, d_sec_r, d_sec_w, d_read_ms, d_write_ms = delta
    read_iops = d_reads / dt
    write_iops = d_writes / dt
    read_lat = (d_read_ms / d_reads) if d_reads > 0 else None
    write_lat = (d_write_ms / d_writes) if d_writes > 0 else None
    total_ops = d_reads + d_writes
    total_lat = ((d_read_ms + d_write_ms) / total_ops) if total_ops > 0 else None
    return {
        "read_bytes_per_sec": round((d_sec_r * SECTOR_BYTES) / dt, 1),
        "write_bytes_per_sec": round((d_sec_w * SECTOR_BYTES) / dt, 1),
        "read_iops": round(read_iops, 1),
        "write_iops": round(write_iops, 1),
        "total_iops": round(read_iops + write_iops, 1),
        "avg_read_latency_ms": round(read_lat, 3) if read_lat is not None else None,
        "avg_write_latency_ms": round(write_lat, 3) if write_lat is not None else None,
        "avg_total_latency_ms": round(total_lat, 3) if total_lat is not None else None,
        "queue_depth": max(0, int(queue_depth)),
    }


def _zero_metrics(queue_depth: int = 0) -> dict[str, Any]:
    return {
        "read_bytes_per_sec": 0.0,
        "write_bytes_per_sec": 0.0,
        "read_iops": 0.0,
        "write_iops": 0.0,
        "total_iops": 0.0,
        "avg_read_latency_ms": None,
        "avg_write_latency_ms": None,
        "avg_total_latency_ms": None,
        "queue_depth": max(0, int(queue_depth)),
    }


class _RollingHistory:
    """Cumulative-counter samples used to compute window averages."""

    def __init__(self, max_age_sec: float = HISTORY_MAX_AGE_SEC) -> None:
        self._max_age = max_age_sec
        self._entries: deque[tuple[float, tuple[int, int, int, int, int, int]]] = deque()

    def reset(self) -> None:
        self._entries.clear()

    def add(self, t: float, counters: tuple[int, int, int, int, int, int]) -> None:
        if self._entries:
            last_t, last_c = self._entries[-1]
            if t <= last_t or _subtract(counters, last_c) is None:
                self.reset()
        self._entries.append((t, counters))
        while len(self._entries) > 2 and (t - self._entries[0][0]) > self._max_age:
            self._entries.popleft()

    def average(self, now: float, window_sec: float) -> dict[str, Any] | None:
        candidates = [
            entry for entry in self._entries if 0.0 <= (now - entry[0]) <= window_sec + 1e-9
        ]
        if len(candidates) < 2:
            return None
        base_t, base_c = candidates[0]
        curr_t, curr_c = candidates[-1]
        dt = curr_t - base_t
        if dt <= 0:
            return None
        delta = _subtract(curr_c, base_c)
        if delta is None:
            return None
        out = _metrics_from_delta(delta, dt)
        out.pop("queue_depth", None)
        out["window_sec"] = round(dt, 2)
        return out


def _window_values(history: _RollingHistory, now: float) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, window in ROLLING_WINDOWS:
        out[key] = history.average(now, window)
    return out


# ---------------------------------------------------------------------------
# Shared cache telemetry (LVM dm-cache / dm-writecache and OpenZFS ARC/L2ARC)
# ---------------------------------------------------------------------------


def _empty_cache_snapshot(backend: str, label: str, error: str = "") -> dict[str, Any]:
    return {
        "backend": backend,
        "available": False,
        "scope": "shared",
        "identity": "",
        "label": label,
        "error": error,
        "mode": "",
        "policy": "",
        "cache_name": "",
        "dirty_blocks": None,
        "used_percent": None,
        "l2_present": False,
        "l2_size_bytes": 0,
        "l2_asize_bytes": 0,
        "l2_hdr_size_bytes": 0,
        "arc_size_bytes": 0,
        "arc_max_bytes": 0,
        "cumulative": {},
    }


def collect_lvm_cache_snapshot(
    *,
    vg: str = "",
    preferred_lvs: Sequence[str] = (),
    lvs_provider: Callable[[], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Read the shared LVM cache counters from `lvs` output."""
    try:
        lvs = lvs_provider() if lvs_provider is not None else sm.query_lvs()
    except Exception as exc:  # noqa: BLE001 - telemetry must never break the stream
        return _empty_cache_snapshot("lvm", "LVM SSD cache (unavailable)", str(exc))

    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for lv in lvs or []:
        if vg and str(lv.get("vg_name") or "") != vg:
            continue
        cache = lv.get("cache")
        if not isinstance(cache, Mapping):
            continue
        ctype = str(cache.get("type") or "")
        if ctype not in {"cache", "writecache"}:
            continue
        lv_name = str(lv.get("lv_name") or "")
        cache_lv = str(cache.get("cache_lv") or "")
        key = f"{lv.get('vg_name')}/{lv_name}/{cache_lv}/{ctype}"
        if key in seen:
            continue
        seen.add(key)
        candidates.append(lv)
    if not candidates:
        return _empty_cache_snapshot("none", "No LVM SSD cache attached")

    selected = None
    for pref in preferred_lvs:
        for lv in candidates:
            if str(lv.get("lv_name") or "") == pref:
                selected = lv
                break
        if selected is not None:
            break
    if selected is None:
        selected = next(
            (lv for lv in candidates if str(lv.get("role") or "") == "thin-pool"),
            candidates[0],
        )

    cache = dict(selected.get("cache") or {})
    ctype = str(cache.get("type") or "cache")
    backend = "lvm-dm-cache" if ctype == "cache" else "lvm-writecache"
    lv_name = str(selected.get("lv_name") or "")
    cache_lv = str(cache.get("cache_lv") or "")
    target_label = cache_lv or lv_name
    cumulative: dict[str, Any] = {}
    if ctype == "cache":
        cumulative = {
            "read_hits": cache.get("read_hits"),
            "read_misses": cache.get("read_misses"),
            "read_hit_percent": cache.get("read_hit_percent"),
            "write_hits": cache.get("write_hits"),
            "write_misses": cache.get("write_misses"),
            "write_hit_percent": cache.get("write_hit_percent"),
        }
    return {
        "backend": backend,
        "available": True,
        "scope": "shared",
        "identity": f"lvm:{selected.get('vg_name')}/{lv_name}:{cache_lv}:{ctype}",
        "label": f"Shared LVM {ctype} on {target_label} (all clients)",
        "cache_name": f"{selected.get('vg_name')}/{target_label}",
        "mode": str(cache.get("mode") or ""),
        "policy": str(cache.get("policy") or ""),
        "dirty_blocks": cache.get("dirty_blocks"),
        "used_percent": cache.get("used_percent"),
        "l2_present": False,
        "l2_size_bytes": 0,
        "l2_asize_bytes": 0,
        "l2_hdr_size_bytes": 0,
        "arc_size_bytes": 0,
        "arc_max_bytes": 0,
        "cumulative": cumulative,
    }


def collect_zfs_arc_snapshot(
    *,
    arc_provider: Callable[[], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read the shared OpenZFS ARC / L2ARC counters from arcstats."""
    try:
        arc = dict(arc_provider() if arc_provider is not None else zb.read_zfs_arc_stats())
    except Exception as exc:  # noqa: BLE001
        return _empty_cache_snapshot("zfs-arc", "OpenZFS ARC/L2ARC (unavailable)", str(exc))
    if not arc.get("available"):
        return _empty_cache_snapshot("zfs-arc", "OpenZFS ARC/L2ARC (unavailable)", "arcstats unavailable")
    hits = int(arc.get("hits") or 0)
    misses = int(arc.get("misses") or 0)
    demand_hits = int(arc.get("demand_data_hits") or 0)
    demand_misses = int(arc.get("demand_data_misses") or 0)
    l2_hits = int(arc.get("l2_hits") or 0)
    l2_misses = int(arc.get("l2_misses") or 0)
    cumulative = {
        "read_hits": hits,
        "read_misses": misses,
        "read_hit_percent": _safe_pct(hits, misses),
        "demand_hits": demand_hits,
        "demand_misses": demand_misses,
        "demand_hit_percent": _safe_pct(demand_hits, demand_misses),
        "l2_hits": l2_hits,
        "l2_misses": l2_misses,
        "l2_hit_percent": _safe_pct(l2_hits, l2_misses),
    }
    return {
        "backend": "zfs-arc",
        "available": True,
        "scope": "shared",
        "identity": "zfs:arcstats",
        "label": "Shared OpenZFS ARC / L2ARC (all clients)",
        "cache_name": "OpenZFS ARC",
        "mode": "",
        "policy": "",
        "dirty_blocks": None,
        "used_percent": None,
        "l2_present": bool(arc.get("l2_present")),
        "l2_size_bytes": int(arc.get("l2_size_bytes") or 0),
        "l2_asize_bytes": int(arc.get("l2_asize_bytes") or 0),
        "l2_hdr_size_bytes": int(arc.get("l2_hdr_size_bytes") or 0),
        "l2_read_bytes": int(arc.get("l2_read_bytes") or 0),
        "l2_write_bytes": int(arc.get("l2_write_bytes") or 0),
        "arc_size_bytes": int(arc.get("size_bytes") or 0),
        "arc_max_bytes": int(arc.get("c_max_bytes") or 0),
        "cumulative": cumulative,
    }


def _cache_delta(prev: Mapping[str, Any], curr: Mapping[str, Any]) -> dict[str, Any] | None:
    if not prev or not curr:
        return None
    if prev.get("identity") != curr.get("identity") or prev.get("backend") != curr.get("backend"):
        return None
    pc = prev.get("cumulative") or {}
    cc = curr.get("cumulative") or {}
    out: dict[str, Any] = {}
    for prefix, hit_key, miss_key in (
        ("read", "read_hits", "read_misses"),
        ("write", "write_hits", "write_misses"),
        ("demand", "demand_hits", "demand_misses"),
        ("l2", "l2_hits", "l2_misses"),
    ):
        ch, cm = cc.get(hit_key), cc.get(miss_key)
        ph, pm = pc.get(hit_key), pc.get(miss_key)
        if ch is None or cm is None or ph is None or pm is None:
            continue
        dh, dm = int(ch) - int(ph), int(cm) - int(pm)
        if dh < 0 or dm < 0:
            return None
        out[f"{prefix}_hits"] = dh
        out[f"{prefix}_misses"] = dm
        out[f"{prefix}_hit_percent"] = _safe_pct(dh, dm)
    return out


def build_cache_payload(
    prev_snapshot: Mapping[str, Any] | None,
    snapshot: Mapping[str, Any],
    elapsed_sec: float,
) -> dict[str, Any]:
    cumulative = dict(snapshot.get("cumulative") or {})
    delta = _cache_delta(prev_snapshot or {}, snapshot)
    dt = max(float(elapsed_sec), 0.0)
    payload = dict(snapshot)
    payload["cumulative"] = cumulative
    payload["interval_sec"] = round(dt, 3)
    payload["interval_ready"] = bool(delta is not None and dt > 0)
    payload["interval"] = delta or {}

    def pick(prefix: str, field: str) -> Any:
        interval_field = f"{prefix}_{field}"
        if delta is not None and dt > 0 and delta.get(interval_field) is not None:
            return delta[interval_field]
        return cumulative.get(interval_field)

    for prefix in ("read", "write", "demand", "l2"):
        payload[f"{prefix}_hit_percent"] = pick(prefix, "hit_percent")
    # Counts shown at top level are the live interval deltas when available,
    # otherwise the cumulative counters (first sample after stream start).
    for prefix in ("read", "write", "demand", "l2"):
        for suffix in ("hits", "misses"):
            key = f"{prefix}_{suffix}"
            if delta is not None and dt > 0 and key in delta:
                payload[key] = delta[key]
            else:
                payload[key] = cumulative.get(key)
    # For ZFS, the headline read hit rate is ARC; demand-data hit rate is kept separately.
    if snapshot.get("backend") == "zfs-arc":
        payload["demand_data_hit_percent"] = payload.get("demand_hit_percent")
        payload["demand_data_hits"] = payload.get("demand_hits")
        payload["demand_data_misses"] = payload.get("demand_misses")
    return payload


# ---------------------------------------------------------------------------
# Advisory suggestion rules (deterministic, never auto-applied)
# ---------------------------------------------------------------------------


def _sustained(record: Mapping[str, Any], key: str) -> Any:
    avg = record.get("avg_1m")
    if isinstance(avg, Mapping) and avg.get(key) is not None:
        return avg.get(key)
    return record.get(key)


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def build_suggestions(
    records: Sequence[Mapping[str, Any]],
    all_clients: Mapping[str, Any],
    cache: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Return up to three explainable, advisory-only performance suggestions."""
    suggestions: list[dict[str, Any]] = []

    def add(severity: str, code: str, title: str, detail: str, action_tab: str = "storage", action_label: str = "Open Storage") -> None:
        if any(item["code"] == code for item in suggestions):
            return
        suggestions.append(
            {
                "severity": severity,
                "code": code,
                "title": title,
                "detail": detail,
                "action_tab": action_tab,
                "action_label": action_label,
            }
        )

    read_iops = _num(_sustained(all_clients, "read_iops"))
    write_iops = _num(_sustained(all_clients, "write_iops"))
    total_iops = read_iops + write_iops
    read_lat = _sustained(all_clients, "avg_read_latency_ms")
    write_lat = _sustained(all_clients, "avg_write_latency_ms")
    total_lat = _sustained(all_clients, "avg_total_latency_ms")
    read_lat_f = _num(read_lat, 0.0) if read_lat is not None else 0.0
    write_lat_f = _num(write_lat, 0.0) if write_lat is not None else 0.0
    total_lat_f = _num(total_lat, 0.0) if total_lat is not None else 0.0
    queue_depth = _num(_sustained(all_clients, "queue_depth"))
    cache_backend = str(cache.get("backend") or "none")
    cache_available = bool(cache.get("available"))
    read_hit = cache.get("read_hit_percent")
    read_hit_f = _num(read_hit, 100.0) if read_hit is not None else None
    mode = str(cache.get("mode") or "").lower()

    # 1. LVM dm-cache bypassed while read latency is elevated.
    if cache_backend == "lvm-dm-cache" and mode == "passthrough" and read_lat_f >= 15.0 and read_iops >= 20.0:
        add(
            "info",
            "lvm_cache_passthrough",
            "LVM SSD cache is bypassed (passthrough)",
            f"Read latency averages {read_lat_f:.1f} ms while the dm-cache is in passthrough mode. Switch back to writethrough after bulk copies finish.",
        )

    # 2. LVM writeback cache with dirty blocks and elevated write latency.
    if (
        cache_backend == "lvm-dm-cache"
        and mode == "writeback"
        and _num(cache.get("dirty_blocks")) > 0
        and write_lat_f >= 20.0
        and write_iops >= 10.0
    ):
        add(
            "warn",
            "lvm_writeback_dirty",
            "Writeback cache is holding dirty blocks",
            f"{int(_num(cache.get('dirty_blocks')))} dirty cache block(s) remain while average write latency is {write_lat_f:.1f} ms. Writethrough is steadier and safer if write latency matters.",
        )

    # 3. Low cache hit rate + elevated read latency.
    if (
        cache_available
        and read_hit_f is not None
        and read_hit_f < 70.0
        and read_lat_f >= 15.0
        and read_iops >= 20.0
    ):
        if cache_backend == "zfs-arc":
            if cache.get("l2_present"):
                detail = (
                    f"Shared ARC read hit rate is {read_hit_f:.1f}% with average read latency {read_lat_f:.1f} ms. "
                    "Review ARC/L2ARC sizing and sequential L2ARC caching for large game assets."
                )
                code = "zfs_low_cache_hit"
            else:
                detail = (
                    f"Shared ARC read hit rate is {read_hit_f:.1f}% with average read latency {read_lat_f:.1f} ms. "
                    "The working set may exceed RAM; consider a larger ARC budget or an L2ARC SSD."
                )
                code = "zfs_low_cache_hit_no_l2"
            add("warn", code, "Low shared ARC hit rate during read load", detail)
        elif cache_backend == "lvm-dm-cache":
            add(
                "warn",
                "lvm_low_cache_hit",
                "Low shared LVM cache hit rate during read load",
                f"Shared dm-cache read hit rate is {read_hit_f:.1f}% with average read latency {read_lat_f:.1f} ms. "
                "The working set may exceed the cache SSD, or the cache may need a larger capacity/tuning review.",
            )

    # 4. No read cache while read latency is high.
    if (
        (cache_backend in {"none", "lvm-writecache"} or (cache_backend == "lvm-dm-cache" and mode == "passthrough"))
        and read_lat_f >= 20.0
        and read_iops >= 20.0
        and not suggestions
    ):
        if cache_backend == "lvm-writecache":
            detail = (
                f"Average read latency is {read_lat_f:.1f} ms, but dm-writecache accelerates writes only. "
                "Consider replacing it with dm-cache (writethrough) or adding an SSD read cache."
            )
            title = "Write-only cache does not accelerate reads"
        else:
            detail = (
                f"Average read latency is {read_lat_f:.1f} ms with no active read cache. "
                "Consider attaching an SSD dm-cache (writethrough) or reviewing ZFS ARC/L2ARC sizing."
            )
            title = "High read latency without a read cache"
        add("warn", "no_read_cache_high_latency", title, detail)

    # 5. Queueing across clients: storage is saturated or cache is insufficient.
    if queue_depth >= 8.0 and total_iops >= 50.0 and total_lat_f >= 15.0:
        add(
            "warn",
            "all_client_queue_building",
            "I/O queue is building across clients",
            f"Average total latency is {total_lat_f:.1f} ms with {queue_depth:.0f} request(s) in flight across all clones. "
            "Correlate with physical disk utilization in Live Disk Activity; reduce concurrent load or add faster cache.",
        )

    # 6. One client much slower than the rest of the active fleet.
    active = [
        r
        for r in records
        if r.get("available") and _num(_sustained(r, "total_iops")) >= 5.0 and _sustained(r, "avg_total_latency_ms") is not None
    ]
    if len(active) >= 2 and total_lat_f >= 10.0:
        slowest = max(active, key=lambda r: _num(_sustained(r, "avg_total_latency_ms")))
        slow_lat = _num(_sustained(slowest, "avg_total_latency_ms"))
        if slow_lat >= 2.0 * total_lat_f and slow_lat >= 15.0:
            add(
                "info",
                "single_client_latency_outlier",
                f"{slowest.get('clone_lv')} is slower than the other clients",
                f"{slowest.get('clone_lv')} averages {slow_lat:.1f} ms versus {total_lat_f:.1f} ms across all clients. "
                "Inspect that PC's workload and iSCSI link; block-layer latency alone cannot identify network delay.",
                action_tab="clones",
                action_label="Open Clones",
            )

    # 7. Healthy / no-cache note when there is real load but nothing concerning.
    if not suggestions and total_iops > 0 and total_lat_f >= 0.0:
        pass  # UI renders its own "No performance concerns detected" state.
    suggestions.sort(key=lambda item: (0 if item.get("severity") == "warn" else 1))
    return suggestions[:3]


# ---------------------------------------------------------------------------
# Stateful monitor used by the Cockpit streaming endpoint
# ---------------------------------------------------------------------------


class CloneActivityMonitor:
    """Sample per-clone I/O on every call and maintain rolling windows/cache deltas."""

    def __init__(
        self,
        *,
        vg: str,
        clones: Sequence[str],
        backend: str,
        stat_provider: Callable[[], Mapping[str, Mapping[str, Any]]] | None = None,
        cache_provider: Callable[[], Mapping[str, Any]] | None = None,
        device_resolver: Callable[[str, Sequence[str], str], Mapping[str, Mapping[str, Any]]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        cache_interval_sec: float = DEFAULT_CACHE_INTERVAL_SEC,
    ) -> None:
        self.vg = vg
        self.clones = tuple(clones)
        self.backend = backend
        self._stat_provider = stat_provider or sm.parse_proc_diskstats
        self._cache_provider = cache_provider
        self._device_resolver = device_resolver or resolve_clone_devices
        self._clock = clock
        self.cache_interval_sec = max(0.0, float(cache_interval_sec))
        self._prev_stats: Mapping[str, Mapping[str, Any]] | None = None
        self._prev_time: float | None = None
        self._prev_devices: dict[str, dict[str, Any]] = {}
        self._histories: dict[str, _RollingHistory] = {c: _RollingHistory() for c in self.clones}
        self._all_history = _RollingHistory()
        self._prev_cache: Mapping[str, Any] | None = None
        self._last_cache_time: float | None = None
        self._cache_payload: dict[str, Any] = _empty_cache_snapshot("none", "Cache telemetry pending")

    def _load_cache(self, now: float) -> dict[str, Any]:
        if self._cache_provider is None:
            return self._cache_payload
        if self._last_cache_time is None or (now - self._last_cache_time) >= self.cache_interval_sec:
            try:
                snapshot = dict(self._cache_provider())
            except Exception as exc:  # noqa: BLE001
                snapshot = _empty_cache_snapshot("unavailable", "Cache telemetry unavailable", str(exc))
            dt = 0.0 if self._last_cache_time is None else now - self._last_cache_time
            self._cache_payload = build_cache_payload(self._prev_cache, snapshot, dt)
            self._prev_cache = snapshot
            self._last_cache_time = now
        return dict(self._cache_payload)

    def sample(self) -> dict[str, Any]:
        now = self._clock()
        try:
            curr_stats = dict(self._stat_provider() or {})
        except Exception as exc:  # noqa: BLE001
            curr_stats = {}
            stats_error = str(exc)
        else:
            stats_error = ""
        try:
            devices = dict(self._device_resolver(self.vg, self.clones, self.backend) or {})
        except Exception as exc:  # noqa: BLE001
            devices = {}
            device_error = str(exc)
        else:
            device_error = ""

        first = self._prev_stats is None
        dt = max(now - self._prev_time, 1e-6) if self._prev_time is not None else 1e-6
        prev_stats = self._prev_stats or {}

        def _identity_of(dev: Mapping[str, Any] | None) -> str | None:
            if not dev or not dev.get("available"):
                return None
            return str(dev.get("identity") or "") or None

        # Any identity / availability change invalidates the fleet-wide baseline.
        identities: dict[str, str | None] = {}
        prev_identities: dict[str, str | None] = {}
        for c in self.clones:
            identities[c] = _identity_of(devices.get(c))
            prev_identities[c] = _identity_of(self._prev_devices.get(c))
        fleet_changed = bool(not first and any(identities.get(c) != prev_identities.get(c) for c in self.clones))
        if fleet_changed:
            self._all_history.reset()

        records: list[dict[str, Any]] = []
        fleet_totals = [0, 0, 0, 0, 0, 0]
        fleet_queue = 0
        any_interval_delta = False
        fleet_counter_sum: tuple[int, int, int, int, int, int] | None = None
        fleet_has_stats = False
        any_reset = False

        for c in self.clones:
            dev = devices.get(c) or {
                "clone_lv": c,
                "available": False,
                "error": device_error or "device not resolved",
            }
            kname = str(dev.get("kname") or "")
            cstat = curr_stats.get(kname) if kname else None
            hist = self._histories.setdefault(c, _RollingHistory())
            identity_changed = bool(not first and identities.get(c) != prev_identities.get(c))
            available = bool(dev.get("available") and cstat is not None and not stats_error)
            record: dict[str, Any] = {
                "clone_lv": c,
                "available": available,
                "source": "diskstats",
                "kname": kname,
                "major_minor": str(dev.get("major_minor") or ""),
                "identity": str(dev.get("identity") or ""),
                "baseline_reset": False,
                "avg_1m": None,
                "avg_5m": None,
                "error": "" if available else (stats_error or str(dev.get("error") or "device/statistics unavailable")),
                **_zero_metrics(),
            }
            if not available:
                hist.reset()
                record["baseline_reset"] = not first
                if not dev.get("available"):
                    record["error"] = device_error or str(dev.get("error") or "block device not available")
                elif cstat is None:
                    record["error"] = "no /proc/diskstats entry for cloned device"
            elif first or identity_changed:
                # First baseline, or the clone was recreated: never subtract old counters.
                hist.reset()
                hist.add(now, _stat_counters(cstat))
                record["baseline_reset"] = not first or identity_changed
            else:
                pstat = prev_stats.get(kname)
                if pstat is not None:
                    delta = _subtract(_stat_counters(cstat), _stat_counters(pstat))
                    if delta is None:
                        any_reset = True
                        hist.reset()
                        hist.add(now, _stat_counters(cstat))
                        record["baseline_reset"] = True
                    else:
                        record.update(
                            _metrics_from_delta(
                                delta,
                                dt,
                                queue_depth=int(cstat.get("io_in_progress", 0) or 0),
                            )
                        )
                        hist.add(now, _stat_counters(cstat))
                        any_interval_delta = True
                        for i, value in enumerate(delta):
                            fleet_totals[i] += value
                else:
                    # Device was present before but missing from diskstats now: treat as reset.
                    any_reset = True
                    hist.reset()
                    hist.add(now, _stat_counters(cstat))
                    record["baseline_reset"] = True

            if available and cstat is not None:
                counters = _stat_counters(cstat)
                if fleet_counter_sum is None:
                    fleet_counter_sum = counters
                else:
                    fleet_counter_sum = tuple(a + b for a, b in zip(fleet_counter_sum, counters))  # type: ignore[assignment]
                fleet_has_stats = True
                fleet_queue += max(0, int(cstat.get("io_in_progress", 0) or 0))
            record.update(_window_values(hist, now))
            records.append(record)

        if any_reset:
            self._all_history.reset()
        if fleet_has_stats and fleet_counter_sum is not None:
            self._all_history.add(now, fleet_counter_sum)
        all_windows = _window_values(self._all_history, now)
        if not first and any_interval_delta:
            all_metrics = _metrics_from_delta(tuple(fleet_totals), dt, queue_depth=fleet_queue)  # type: ignore[arg-type]
        else:
            all_metrics = _zero_metrics(fleet_queue)
        all_clients: dict[str, Any] = {
            "clients_configured": len(self.clones),
            "clients_with_stats": sum(1 for r in records if r.get("available")),
            "clients_with_io": sum(1 for r in records if _num(r.get("total_iops")) > 0.0),
            **all_metrics,
            **all_windows,
        }

        cache = self._load_cache(now)
        suggestions = build_suggestions(records, all_clients, cache)
        payload: dict[str, Any] = {
            "ok": True,
            "timestamp": time.time(),
            "interval_sec": round(dt, 3) if not first else 0.0,
            "backend": self.backend,
            "clones": records,
            "all_clients": all_clients,
            "cache": cache,
            "suggestions": suggestions,
        }
        self._prev_stats = curr_stats
        self._prev_time = now
        self._prev_devices = {c: dict(devices.get(c) or {}) for c in self.clones}
        return payload


# ---------------------------------------------------------------------------
# Public convenience helpers for tests / non-stream callers
# ---------------------------------------------------------------------------


def compute_clone_io_rates(
    prev_stats: Mapping[str, Mapping[str, Any]],
    curr_stats: Mapping[str, Mapping[str, Any]],
    elapsed_sec: float,
) -> dict[str, dict[str, Any]]:
    """Per-device block I/O rates + average latency (thin wrapper around storage_manager)."""
    return sm.compute_disk_io_rates(prev_stats, curr_stats, elapsed_sec)

