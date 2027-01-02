#!/usr/bin/env python3
"""
LVM Clone Serving Logic & CLI (`clone_serving.py`)
==================================================
Manages iSCSI / block serving state for existing LVM thin clones
(`lv_game_pc1`, `lv_game_pc2`, `lv_game_pc3`) and `lv_game_master`:

  - Auto-discovers LIO (`targetcli-fb` / `rtslib_fb` / configfs) and `tgt`
    (`tgtadm`) targets exposing configured LVM clones.
  - Reports per-clone serving state (`IDLE` as default when no client session
    is connected, `ACTIVE` when an initiator session is logged in).
  - Detects block/DM/loop/iSCSI/process holders on LVM volumes and verifies
    master quiescence before host mounts, VM runs, or clone refreshes.
  - Safely detaches and re-attaches LIO / `tgt` LUNs and backstores around
    maintenance or snapshot refreshes while preserving exact WWNs, storage
    attributes, NodeACL MappedLUN isolation, and SCSI ID/SN metadata.

Note: This module manages serving state, discovery, and quiescence for existing
iSCSI targets; it does not modify LVM thin snapshots or update game files.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import Any

# Avoid writing root-owned __pycache__/*.pyc inside the user's repo when invoked via sudo/systemd
if os.geteuid() == 0:
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import nas_common as nc

CLONE_STATE_IDLE = "IDLE"
CLONE_STATE_ACTIVE = "ACTIVE"

DEFAULT_CONFIGFS_ROOT = Path("/sys/kernel/config/target")
DEFAULT_SYSTEMD_DIR = Path("/etc/systemd/system")
DEFAULT_MASTER_LIO_BACKUP_FILE = Path("/var/lib/nas-game-updater/master_lio_backup.json")
LIO_SYSTEMD_UNIT_CANDIDATES: tuple[str, ...] = (
    "rtslib-fb-targetctl.service",
    "target.service",
)
LIO_BOOT_DROPIN_FILENAME = "10-nas-storage-order.conf"
BOOT_AUTOSTART_STATE_FILENAME = "clone_boot_autostart.json"
LIO_BOOT_DROPIN_CONTENT = (
    "# Managed by NAS Game Updater — wait for storage (LVM/mdadm/ZFS) and network before restoring LIO iSCSI targets\n"
    "[Unit]\n"
    "After=local-fs.target network-online.target mdmonitor.service lvm2-monitor.service lvm2-activation.service lvm2-activation-early.service zfs-import.target zfs-import-cache.service zfs-import-scan.service zfs-volumes.target zfs-volume-wait.service\n"
    "Wants=network-online.target\n"
    "\n"
    "[Service]\n"
    "ExecStartPre=-/bin/sh -c 'PATH=/sbin:/usr/sbin:/bin:/usr/bin command -v udevadm >/dev/null 2>&1 && udevadm settle --timeout=30 || true'\n"
)
_HBA_TO_PLUGIN_PREFIX: dict[str, str] = {
    "iblock": "block",
    "fileio": "fileio",
    "pscsi": "pscsi",
    "rd_mcp": "ramdisk",
    "user": "user",
}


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
class CloneServingStatus:
    """Serving status snapshot for a single LVM thin clone."""

    clone_lv: str
    vg: str = nc.DEFAULT_VG
    backend: str = "standalone"  # "lio" | "tgt" | "standalone"
    state: str = CLONE_STATE_IDLE
    active_sessions: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()
    served: bool = False  # True when a serving backend/export is present
    lv_exists: bool = False
    lv_active: bool = False
    lv_open: bool = False
    lv_attr: str = ""
    acl_mode: str = ""  # "static" | "demo" | "" (unknown / not served)
    initiators: tuple[str, ...] = ()
    serving_known: bool = False  # True when the serving backend could be inspected

    @property
    def is_idle(self) -> bool:
        return self.state == CLONE_STATE_IDLE and not self.active_sessions

    @property
    def is_connected(self) -> bool:
        return bool(self.active_sessions)

    def to_dict(self) -> dict[str, Any]:
        return {
            "clone_lv": self.clone_lv,
            "vg": self.vg,
            "backend": self.backend,
            "state": self.state,
            "active_sessions": list(self.active_sessions),
            "targets": list(self.targets),
            "served": self.served,
            "lv_exists": self.lv_exists,
            "lv_active": self.lv_active,
            "lv_open": self.lv_open,
            "lv_attr": self.lv_attr,
            "acl_mode": self.acl_mode,
            "initiators": list(self.initiators),
            "serving_known": self.serving_known,
        }


@dataclass
class ServingConfig:
    vg: str = field(default_factory=nc.resolve_default_vg)
    master_lv: str = nc.DEFAULT_MASTER_LV
    clones: tuple[str, ...] = nc.DEFAULT_CLONES
    mount_dir: Path = Path(nc.DEFAULT_MOUNT_DIR)
    vm_name: str = nc.DEFAULT_VM_NAME
    run_as_user: str = field(default_factory=nc.resolve_default_run_as)
    dry_run: bool = False
    storage_backend: str = field(default_factory=nc.resolve_default_storage_backend)

    @property
    def master_dev_path(self) -> str:
        return nc.volume_dev_path(self.vg, self.master_lv, backend=self.storage_backend)


# ---------------------------------------------------------------------------
# LIO / tgt Discovery & Active Session Inspection
# ---------------------------------------------------------------------------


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


_ORIG_IMPORT_RTSLIB = _import_rtslib


def _clone_dev_identities(vg: str, lv: str, *, backend: str | None = None) -> set[str]:
    if backend is None:
        return nc.clone_dev_identities(vg, lv)
    return nc.clone_dev_identities(vg, lv, backend=backend)


def _volume_dev_path(vg: str, lv: str, *, backend: str | None = None) -> str:
    if backend is None:
        return nc.volume_dev_path(vg, lv)
    return nc.volume_dev_path(vg, lv, backend=backend)


def _is_zfs_backend(backend: str | None = None) -> bool:
    if backend is None:
        return nc.is_zfs_backend()
    return nc.is_zfs_backend(backend)


def normalize_clone_backing_dev(
    dev_path: str,
    vg: str,
    clone_lv: str,
    *,
    backend: str | None = None,
) -> str:
    """
    Replace ephemeral `/dev/dm-<N>` (LVM) or `/dev/zd<N>` (ZFS ZVOL) kernel minor
    device paths with the stable `/dev/<vg>/<clone_lv>` or `/dev/zvol/<vg>/<clone_lv>`
    symlink so LIO/tgt re-attachment survives clone recreation.
    """
    cleaned = dev_path.strip()
    if nc.is_zfs_backend(backend) or re.match(r"^/dev/zd\d+$", cleaned):
        if re.match(r"^/dev/zd\d+$", cleaned):
            return f"/dev/zvol/{vg}/{clone_lv}"
        return dev_path
    stable = f"/dev/{vg}/{clone_lv}"
    if re.match(r"^/dev/dm-\d+$", cleaned):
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


def check_lio_tpg_active_sessions(
    target_wwn: str,
    tpg_tag: int,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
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
    dyn_txt = nc.read_text_safe(tpg_dir / "dynamic_sessions")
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
                info_txt = nc.read_text_safe(acl_entry / "info")
                if not info_txt:
                    continue
                if "No active iSCSI Session" in info_txt:
                    continue
                if "Session State:" in info_txt or "LOGGED_IN" in info_txt:
                    active.append(f"acl:{acl_entry.name}")
        except OSError:
            pass

    # 3. Kernel fabric statistics session counter
    sess_count_txt = nc.read_text_safe(
        target_dir / "fabric_statistics" / "iscsi_instance" / "sessions"
    )
    if sess_count_txt.isdigit() and int(sess_count_txt) > 0 and not active:
        active.append(f"fabric_sessions:{sess_count_txt}")

    # 4. rtslib_fb NodeACL.session fallback
    if node_acls:
        for acl in node_acls:
            try:
                if getattr(acl, "session", None):
                    wwn = getattr(acl, "node_wwn", "initiator")
                    if f"acl:{wwn}" in active or f"dynamic:{wwn}" in active:
                        continue
                    tag = f"rtslib:{wwn}"
                    if tag not in active:
                        active.append(tag)
            except Exception:
                pass

    return active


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
        if (
            line.startswith("LUN information:")
            or line.startswith("Account information:")
            or line.startswith("ACL information:")
        ):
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


def _inspect_lio_clones(
    vg: str,
    clones: tuple[str, ...],
    rtslib_mod: Any,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    *,
    backend: str | None = None,
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """
    Traverse LIO storage objects and targets in a single `RTSRoot` pass.
    Returns `(sessions_by_clone, targets_by_clone)`.
    """
    sessions_by_clone: dict[str, list[str]] = {c: [] for c in clones}
    targets_by_clone: dict[str, list[str]] = {c: [] for c in clones}
    clone_id_sets = {c: _clone_dev_identities(vg, c, backend=backend) for c in clones}

    root = rtslib_mod.RTSRoot()

    # Map each LIO storage object (plugin, name) -> matching clone LV name(s)
    so_to_clones: dict[tuple[str, str], list[str]] = {}
    for so in list(root.storage_objects):
        udev_path = getattr(so, "udev_path", None)
        if not udev_path:
            continue
        so_ids = nc.canonical_dev_identities(str(udev_path))
        matched = [c for c, c_ids in clone_id_sets.items() if c_ids & so_ids]
        if matched:
            plugin = str(getattr(so, "plugin", ""))
            name = str(getattr(so, "name", ""))
            key = (plugin, name)
            so_to_clones[key] = matched
            for c in matched:
                if not targets_by_clone[c]:
                    targets_by_clone[c].append(f"{plugin}/{name}")

    if not so_to_clones:
        return sessions_by_clone, targets_by_clone

    # Reset target list for clones that have actual TPG LUN attachments so we display target/tpg
    attached_clones: set[str] = set()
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

            tpg_label = f"{target.wwn}/tpg{int(tpg.tag)}"
            for c in tpg_clones:
                if c not in attached_clones:
                    targets_by_clone[c] = []
                    attached_clones.add(c)
                if tpg_label not in targets_by_clone[c]:
                    targets_by_clone[c].append(tpg_label)

            node_acls = list(getattr(tpg, "node_acls", []))
            sessions = check_lio_tpg_active_sessions(
                target_wwn=str(target.wwn),
                tpg_tag=int(tpg.tag),
                configfs_root=configfs_root,
                node_acls=node_acls,
            )
            if sessions:
                label = f"{tpg_label} ({', '.join(sessions)})"
                for c in tpg_clones:
                    if label not in sessions_by_clone[c]:
                        sessions_by_clone[c].append(label)

    return sessions_by_clone, targets_by_clone


def _inspect_lio_clones_configfs_detailed(
    vg: str,
    clones: Sequence[str],
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    *,
    backend: str | None = None,
) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, list[str]]] | None:
    """
    Fast pure-sysfs/configfs LIO scanner avoiding `RTSRoot()` object instantiation.

    Returns `(sessions_by_clone, tpg_targets_by_clone, backstores_by_clone)`,
    or None if configfs is unavailable/unreadable.
    """
    core_dir = configfs_root / "core"
    if not core_dir.is_dir():
        return None

    sessions_by_clone: dict[str, list[str]] = {c: [] for c in clones}
    tpg_targets_by_clone: dict[str, list[str]] = {c: [] for c in clones}
    backstores_by_clone: dict[str, list[str]] = {c: [] for c in clones}
    clone_id_sets = {c: _clone_dev_identities(vg, c, backend=backend) for c in clones}
    so_by_realpath: dict[str, list[str]] = {}

    try:
        with os.scandir(core_dir) as hba_iter:
            hba_entries = sorted(hba_iter, key=lambda e: e.name)
    except OSError:
        return None

    for hba_ent in hba_entries:
        if hba_ent.name == "alua":
            continue
        try:
            if not hba_ent.is_dir(follow_symlinks=False):
                continue
            with os.scandir(hba_ent.path) as so_iter:
                so_entries = sorted(so_iter, key=lambda e: e.name)
        except PermissionError:
            return None
        except OSError:
            continue
        hba_prefix = (
            hba_ent.name.rsplit("_", 1)[0] if "_" in hba_ent.name else hba_ent.name
        )
        plugin = _HBA_TO_PLUGIN_PREFIX.get(hba_prefix, hba_prefix)
        for so_ent in so_entries:
            try:
                if not so_ent.is_dir(follow_symlinks=False):
                    continue
                udev_path = (
                    Path(so_ent.path)
                    / "udev_path"
                ).read_text(encoding="utf-8", errors="replace").strip()
            except PermissionError:
                return None
            except OSError:
                continue
            if not udev_path:
                continue
            so_ids = nc.canonical_dev_identities(udev_path)
            matched = [c for c, c_ids in clone_id_sets.items() if c_ids & so_ids]
            if not matched:
                continue
            so_real = os.path.realpath(so_ent.path)
            so_by_realpath[so_real] = matched
            bs_label = f"{plugin}/{so_ent.name}"
            for c in matched:
                if bs_label not in backstores_by_clone[c]:
                    backstores_by_clone[c].append(bs_label)

    if not so_by_realpath:
        return sessions_by_clone, tpg_targets_by_clone, backstores_by_clone

    iscsi_dir = configfs_root / "iscsi"
    if not iscsi_dir.is_dir():
        return sessions_by_clone, tpg_targets_by_clone, backstores_by_clone

    try:
        with os.scandir(iscsi_dir) as tgt_iter:
            tgt_entries = sorted(tgt_iter, key=lambda e: e.name)
    except PermissionError:
        return None
    except OSError:
        return sessions_by_clone, tpg_targets_by_clone, backstores_by_clone

    for tgt_ent in tgt_entries:
        if tgt_ent.name == "discovery_auth":
            continue
        try:
            if not tgt_ent.is_dir(follow_symlinks=False):
                continue
            with os.scandir(tgt_ent.path) as child_iter:
                child_entries = sorted(child_iter, key=lambda e: e.name)
        except PermissionError:
            return None
        except OSError:
            continue
        for child in child_entries:
            if not child.name.startswith("tpgt_"):
                continue
            tag_str = child.name[5:]
            if not tag_str.isdigit():
                continue
            tpg_tag = int(tag_str)
            lun_root = os.path.join(child.path, "lun")
            if not os.path.isdir(lun_root):
                continue
            tpg_clones: set[str] = set()
            try:
                with os.scandir(lun_root) as lun_iter:
                    for lun_ent in lun_iter:
                        if not lun_ent.name.startswith("lun_"):
                            continue
                        try:
                            with os.scandir(lun_ent.path) as link_iter:
                                for link_ent in link_iter:
                                    try:
                                        if link_ent.is_symlink():
                                            resolved = os.path.realpath(link_ent.path)
                                            for c in so_by_realpath.get(resolved, ()):
                                                tpg_clones.add(c)
                                    except PermissionError:
                                        return None
                                    except OSError:
                                        continue
                        except PermissionError:
                            return None
                        except OSError:
                            continue
            except PermissionError:
                return None
            except OSError:
                continue

            if not tpg_clones:
                continue

            tpg_label = f"{tgt_ent.name}/tpg{tpg_tag}"
            for c in tpg_clones:
                if tpg_label not in tpg_targets_by_clone[c]:
                    tpg_targets_by_clone[c].append(tpg_label)

            sessions = check_lio_tpg_active_sessions(
                target_wwn=tgt_ent.name,
                tpg_tag=tpg_tag,
                configfs_root=configfs_root,
                node_acls=None,
            )
            if sessions:
                label = f"{tpg_label} ({', '.join(sessions)})"
                for c in tpg_clones:
                    if label not in sessions_by_clone[c]:
                        sessions_by_clone[c].append(label)

    return sessions_by_clone, tpg_targets_by_clone, backstores_by_clone


def _inspect_lio_clones_configfs(
    vg: str,
    clones: Sequence[str],
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    *,
    backend: str | None = None,
) -> tuple[dict[str, list[str]], dict[str, list[str]]] | None:
    """Inspect LIO clone sessions and targets directly via configfs without `RTSRoot`."""
    detailed = _inspect_lio_clones_configfs_detailed(
        vg, clones, configfs_root=configfs_root, backend=backend
    )
    if detailed is None:
        return None
    sessions_by_clone, tpg_targets_by_clone, backstores_by_clone = detailed
    targets_by_clone: dict[str, list[str]] = {
        c: (
            list(tpg_targets_by_clone[c])
            if tpg_targets_by_clone[c]
            else list(backstores_by_clone[c])
        )
        for c in clones
    }
    return sessions_by_clone, targets_by_clone


def query_clone_sessions_lio(
    vg: str,
    clones: tuple[str, ...],
    rtslib_mod: Any | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    *,
    backend: str | None = None,
) -> dict[str, list[str]] | None:
    """
    Query active LIO iSCSI sessions for each clone LV in a single pass.
    Prefers direct configfs inspection when `rtslib_mod` is not explicitly supplied.
    Returns None if neither configfs nor `rtslib_fb` is available.
    """
    if rtslib_mod is None and _import_rtslib is _ORIG_IMPORT_RTSLIB:
        cf_res = _inspect_lio_clones_configfs(
            vg, clones, configfs_root=configfs_root, backend=backend
        )
        if cf_res is not None:
            return cf_res[0]
    if rtslib_mod is None:
        rtslib_mod = _import_rtslib()
    if rtslib_mod is None:
        return None
    sessions_by_clone, _targets = _inspect_lio_clones(
        vg, clones, rtslib_mod, configfs_root=configfs_root, backend=backend
    )
    return sessions_by_clone


def _inspect_tgt_clones(
    vg: str,
    clones: tuple[str, ...],
    *,
    backend: str | None = None,
) -> tuple[dict[str, list[str]], dict[str, list[str]]] | None:
    if not shutil.which("tgtadm"):
        return None
    res = nc.run_capture(
        ["tgtadm", "--lld", "iscsi", "--op", "show", "--mode", "target"],
        timeout=15,
    )
    if res.returncode != 0:
        return None

    luns = parse_tgtadm_targets(res.stdout)
    sessions_by_clone: dict[str, list[str]] = {c: [] for c in clones}
    targets_by_clone: dict[str, list[str]] = {c: [] for c in clones}
    clone_id_sets = {c: _clone_dev_identities(vg, c, backend=backend) for c in clones}

    for lun in luns:
        lun_ids = nc.canonical_dev_identities(lun.backing_store)
        for c, c_ids in clone_id_sets.items():
            if c_ids & lun_ids:
                tgt_label = f"tgt:{lun.target_iqn} (tid={lun.tid}/lun={lun.lun})"
                if tgt_label not in targets_by_clone[c]:
                    targets_by_clone[c].append(tgt_label)
                if lun.active_sessions:
                    sess_label = f"tgt:{lun.target_iqn} ({', '.join(lun.active_sessions)})"
                    if sess_label not in sessions_by_clone[c]:
                        sessions_by_clone[c].append(sess_label)
    return sessions_by_clone, targets_by_clone


def query_clone_sessions_tgt(
    vg: str,
    clones: tuple[str, ...],
    *,
    backend: str | None = None,
) -> dict[str, list[str]] | None:
    """Fallback query for `tgtd` (`tgtadm`) active I_T nexus sessions."""
    inspected = _inspect_tgt_clones(vg, clones, backend=backend)
    if inspected is None:
        return None
    return inspected[0]


def query_all_clone_sessions(
    vg: str,
    clones: tuple[str, ...],
    rtslib_mod: Any | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    *,
    backend: str | None = None,
    storage_backend: str | None = None,
) -> dict[str, list[str]]:
    """
    Query active iSCSI sessions for all configured clones across LIO (primary)
    and `tgtadm` (fallback).
    """
    eff_backend = backend if backend is not None else storage_backend
    lio = query_clone_sessions_lio(
        vg, clones, rtslib_mod=rtslib_mod, configfs_root=configfs_root, backend=eff_backend
    )
    if lio is not None:
        return lio
    tgt = query_clone_sessions_tgt(vg, clones, backend=eff_backend)
    if tgt is not None:
        return tgt
    return {c: [] for c in clones}


def get_clone_serving_statuses(
    vg: str,
    clones: tuple[str, ...],
    rtslib_mod: Any | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    *,
    lv_infos: Mapping[str, nc.LvInfo | None] | None = None,
    backend: str | None = None,
    storage_backend: str | None = None,
) -> dict[str, CloneServingStatus]:
    """
    Discover serving backend, target attachment(s), LVM/ZFS state, and session
    state (`IDLE` by default, `ACTIVE` when a client session is connected)
    for every configured clone.
    """
    eff_backend = backend if backend is not None else storage_backend
    statuses: dict[str, CloneServingStatus] = {}
    resolved_lv_infos = (
        lv_infos
        if lv_infos is not None
        else nc.get_lvs_info(vg, clones, backend=eff_backend)
    )
    for c in clones:
        lv_info = resolved_lv_infos.get(c)
        statuses[c] = CloneServingStatus(
            clone_lv=c,
            vg=vg,
            backend="standalone",
            state=CLONE_STATE_IDLE,
            lv_exists=lv_info is not None,
            lv_active=bool(lv_info and lv_info.is_active),
            lv_open=bool(lv_info and lv_info.is_open),
            lv_attr=lv_info.attr if lv_info else "",
        )

    lio_targets: dict[str, list[str]] = {}
    lio_sessions: dict[str, list[str]] = {}
    used_configfs = False
    inspection_known = False
    effective_rtslib: Any | None = None
    if rtslib_mod is None and _import_rtslib is _ORIG_IMPORT_RTSLIB:
        cf_res = _inspect_lio_clones_configfs(
            vg, clones, configfs_root=configfs_root, backend=eff_backend
        )
        if cf_res is not None:
            lio_sessions, lio_targets = cf_res
            used_configfs = True
            inspection_known = True

    if not used_configfs:
        effective_rtslib = rtslib_mod if rtslib_mod is not None else _import_rtslib()
        if effective_rtslib is not None and (rtslib_mod is not None or configfs_root.is_dir()):
            lio_sessions, lio_targets = _inspect_lio_clones(
                vg, clones, effective_rtslib, configfs_root=configfs_root, backend=eff_backend
            )
            inspection_known = True
    else:
        effective_rtslib = rtslib_mod if rtslib_mod is not None else _import_rtslib()

    for c in clones:
        if lio_targets.get(c):
            sessions = tuple(lio_sessions.get(c, ()))
            statuses[c].backend = "lio"
            statuses[c].targets = tuple(lio_targets[c])
            statuses[c].served = any("/tpg" in str(t) for t in lio_targets[c])
            statuses[c].active_sessions = sessions
            statuses[c].state = CLONE_STATE_ACTIVE if sessions else CLONE_STATE_IDLE

    unmatched = tuple(c for c in clones if statuses[c].backend == "standalone")
    if unmatched:
        tgt_inspected = _inspect_tgt_clones(vg, unmatched, backend=eff_backend)
        if tgt_inspected is not None:
            inspection_known = True
            tgt_sessions, tgt_targets = tgt_inspected
            for c in unmatched:
                if tgt_targets.get(c):
                    sessions = tuple(tgt_sessions.get(c, ()))
                    statuses[c].backend = "tgt"
                    statuses[c].targets = tuple(tgt_targets[c])
                    statuses[c].served = True
                    statuses[c].active_sessions = sessions
                    statuses[c].state = CLONE_STATE_ACTIVE if sessions else CLONE_STATE_IDLE

    for c in clones:
        st = statuses[c]
        st.serving_known = inspection_known
        if not st.targets:
            continue
        try:
            acl_mode, initiators = _inspect_lio_tpg_acl_config(
                st.targets,
                rtslib_mod=effective_rtslib,
                configfs_root=configfs_root,
            )
        except Exception:
            continue
        st.acl_mode = acl_mode
        st.initiators = tuple(initiators)

    return statuses


_ORIG_GET_CLONE_SERVING_STATUSES = get_clone_serving_statuses


# ---------------------------------------------------------------------------
# Holder Inspection & Master Volume Quiescence
# ---------------------------------------------------------------------------


def find_lio_backstore_holders(
    vg: str,
    lv: str,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    *,
    backend: str | None = None,
) -> list[tuple[str, str]]:
    """Return [(hba/name, udev_path)] for LIO configfs backstores referencing `<vg>/<lv>`."""
    core_dir = configfs_root / "core"
    if not core_dir.is_dir():
        return []
    target_ids = _clone_dev_identities(vg, lv, backend=backend)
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
            udev_path = nc.read_text_safe(so_dir / "udev_path")
            if udev_path and (target_ids & nc.canonical_dev_identities(udev_path)):
                found.append((f"{hba_dir.name}/{so_dir.name}", udev_path))
    return found


def find_tgt_holders(
    vg: str,
    lv: str,
    *,
    backend: str | None = None,
) -> list[str]:
    """Return list of tgt LUN descriptions referencing `<vg>/<lv>`."""
    if not shutil.which("tgtadm"):
        return []
    res = nc.run_capture(["tgtadm", "--lld", "iscsi", "--op", "show", "--mode", "target"], timeout=10)
    if res.returncode != 0:
        return []
    target_ids = _clone_dev_identities(vg, lv, backend=backend)
    return [
        f"tid={spec.tid}/lun={spec.lun} ({spec.target_iqn})"
        for spec in parse_tgtadm_targets(res.stdout)
        if target_ids & nc.canonical_dev_identities(spec.backing_store)
    ]


def inspect_lv_holders(
    vg: str,
    lv: str,
    sys_block_root: Path = Path("/sys/block"),
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    proc_root: Path = Path("/proc"),
    *,
    backend: str | None = None,
) -> nc.OpenLvHolders:
    """Read-only inspection of mounts, DM/kpartx maps, loops, iSCSI backstores, and processes holding `<vg>/<lv>`."""
    dev_path = _volume_dev_path(vg, lv, backend=backend)
    dm_holders = nc.find_sysfs_dm_holders(dev_path, sys_block_root=sys_block_root)
    loop_devs = (
        nc.find_loop_holders(vg, lv, sys_block_root=sys_block_root)
        if backend is None
        else nc.find_loop_holders(vg, lv, sys_block_root=sys_block_root, backend=backend)
    )

    mounts = list(nc.find_mounted_children(dev_path))
    seen_mounts = set(mounts)
    for loop_dev, _backing in loop_devs:
        for item in nc.find_mounted_children(loop_dev):
            if item not in seen_mounts:
                seen_mounts.add(item)
                mounts.append(item)

    lio_backstores = find_lio_backstore_holders(
        vg, lv, configfs_root=configfs_root, backend=backend
    )
    tgt_luns = find_tgt_holders(vg, lv, backend=backend)

    proc_targets = [dev_path]
    if not _is_zfs_backend(backend):
        proc_targets.append(nc.lv_mapper_path(vg, lv))
    else:
        try:
            real_p = Path(os.path.realpath(dev_path))
            for part_p in sorted(real_p.parent.glob(f"{real_p.name}p*")):
                proc_targets.append(str(part_p))
        except OSError:
            pass
    for dm_name, kernel_name in dm_holders:
        proc_targets.append(f"/dev/{kernel_name}")
        proc_targets.append(f"/dev/mapper/{dm_name}")
    for loop_dev, _backing in loop_devs:
        proc_targets.append(loop_dev)
    processes = nc.find_process_holders(proc_targets, proc_root=proc_root)

    return nc.OpenLvHolders(
        mounts=mounts,
        dm_holders=dm_holders,
        loop_devs=loop_devs,
        lio_backstores=lio_backstores,
        tgt_luns=tgt_luns,
        processes=processes,
    )


_ORIG_INSPECT_LV_HOLDERS = inspect_lv_holders


def format_open_lv_error(
    vg: str,
    lv: str,
    attr: str,
    vm_name: str = nc.DEFAULT_VM_NAME,
    holders: nc.OpenLvHolders | None = None,
    *,
    backend: str | None = None,
) -> str:
    """Build an actionable diagnostic message explaining why `<vg>/<lv>` is open."""
    dev_path = _volume_dev_path(vg, lv, backend=backend)
    info = (
        holders
        if holders is not None
        else inspect_lv_holders(vg, lv, backend=backend)
    )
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
        zvol_prefixes = (lv, Path(os.path.realpath(dev_path)).name)
        if any(
            name.startswith(escaped_prefix) or any(name.startswith(f"{p}p") or name.startswith(p) and name[len(p):].isdigit() for p in zvol_prefixes if p)
            for name, _ in info.dm_holders
        ):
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


def verify_master_quiescent(
    cfg: Any,
    allow_dry_run_lio_open: bool = False,
    *,
    vm_state: str | None = None,
    host_mounted: bool | None = None,
    mounted_children: list[tuple[str, str]] | None = None,
    lv_info: nc.LvInfo | None = None,
    lv_info_provided: bool = False,
    holders: nc.OpenLvHolders | None = None,
) -> None:
    """Ensure tiny10 is STOPPED and lv_game_master is completely unmounted & closed."""
    resolved_vm_state = (
        vm_state
        if vm_state is not None
        else nc.get_incus_vm_state(cfg.vm_name, cfg.run_as_user)
    )
    if not nc.is_vm_quiescent_state(resolved_vm_state):
        raise nc.SafetyAbortError(
            f"VM '{cfg.vm_name}' is in state '{resolved_vm_state}' (expected 'STOPPED' or not present)."
        )
    resolved_host_mounted = (
        host_mounted if host_mounted is not None else nc.is_mountpoint(cfg.mount_dir)
    )
    if resolved_host_mounted:
        raise nc.SafetyAbortError(f"Host mountpoint {cfg.mount_dir} is still mounted.")
    resolved_kids = (
        mounted_children
        if mounted_children is not None
        else nc.find_mounted_children(cfg.master_dev_path)
    )
    if resolved_kids:
        desc = ", ".join(f"{d}->{m}" for d, m in resolved_kids)
        raise nc.SafetyAbortError(f"Master LV {cfg.master_dev_path} still has mounts: {desc}")
    master_backend = getattr(cfg, "storage_backend", None)
    resolved_lv_info = (
        lv_info
        if lv_info_provided
        else nc.query_lv_info(cfg.vg, cfg.master_lv, backend=master_backend)
    )
    if resolved_lv_info is None:
        raise nc.SafetyAbortError(f"Master LV {cfg.vg}/{cfg.master_lv} not found.")
    if resolved_lv_info.is_open:
        resolved_holders = (
            holders
            if holders is not None
            else inspect_lv_holders(cfg.vg, cfg.master_lv, backend=master_backend)
        )
        if getattr(cfg, "dry_run", False) and allow_dry_run_lio_open:
            only_lio = (
                bool(resolved_holders.lio_backstores)
                and not resolved_holders.mounts
                and not resolved_holders.dm_holders
                and not resolved_holders.loop_devs
                and not resolved_holders.tgt_luns
                and not resolved_holders.processes
            )
            if only_lio:
                return
        raise nc.SafetyAbortError(
            format_open_lv_error(
                cfg.vg,
                cfg.master_lv,
                resolved_lv_info.attr,
                vm_name=cfg.vm_name,
                holders=resolved_holders,
                backend=master_backend,
            )
        )


_ORIG_VERIFY_MASTER_QUIESCENT = verify_master_quiescent


# ---------------------------------------------------------------------------
# LIO / tgt Detach & Re-Attach Serving Primitives
# ---------------------------------------------------------------------------


def collect_lio_backups_for_lv(
    vg: str,
    lv_name: str,
    rtslib_mod: Any,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    *,
    backend: str | None = None,
) -> tuple[list[tuple[Any, list[Any], LioStorageBackup]], list[str]]:
    """
    Find all LIO storage objects referencing `<vg>/<lv_name>`, collect full backup
    specs (including WWN, attributes, LUNs, and NodeACL MappedLUNs), and detect any
    active iSCSI sessions across attached TPGs.
    """
    root = rtslib_mod.RTSRoot()
    target_ids = _clone_dev_identities(vg, lv_name, backend=backend)

    matched_sos: list[Any] = []
    for so in list(root.storage_objects):
        udev_path = getattr(so, "udev_path", None)
        if not udev_path:
            continue
        if target_ids & nc.canonical_dev_identities(str(udev_path)):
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
        raw_dev = str(
            getattr(
                so,
                "udev_path",
                so_dump.get("dev", _volume_dev_path(vg, lv_name, backend=backend)),
            )
        )
        dev = normalize_clone_backing_dev(raw_dev, vg, lv_name, backend=backend)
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


def restore_lio_storage_object(
    rtslib_mod: Any,
    spec: LioStorageBackup,
    logger: nc.RunLogger,
    log_prefix: str = "[CLONE]",
) -> None:
    so: Any = None
    created_luns: list[Any] = []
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
            readonly=spec.readonly,
        )
    else:
        raise RuntimeError(f"Unsupported LIO backstore plugin '{spec.plugin}' for {spec.name}")

    try:
        if spec.wwn and getattr(so, "wwn", None) != spec.wwn:
            try:
                so.wwn = spec.wwn
            except Exception:
                pass
        if spec.readonly and not bool(getattr(so, "readonly", False)):
            try:
                so.readonly = True
            except Exception:
                try:
                    so.set_attribute("readonly", "1")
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
            created_luns.append(new_lun)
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
    except BaseException:
        for lun_obj in reversed(created_luns):
            try:
                if hasattr(lun_obj, "delete"):
                    lun_obj.delete()
            except Exception:
                pass
        if so is not None:
            try:
                if hasattr(so, "delete"):
                    so.delete()
            except Exception:
                pass
        raise


class CloneClientDisconnect:
    """
    Best-effort target-side disconnect for a clone's active iSCSI clients.

    LIO has no per-session force-logout configfs attribute, so its target portal
    group `enable` flag is toggled off (which drops established sessions) and
    restored on exit. For `tgt`, matching sessions are deleted with
    `tgtadm --mode conn --op delete --force`. This is used only by the explicit
    Cockpit "force refresh" action, never by the background watcher.
    """

    def __init__(
        self,
        vg: str,
        clone_lv: str,
        logger: nc.RunLogger,
        *,
        rtslib_mod: Any | None = None,
        configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
        storage_backend: str | None = None,
        backend: str | None = None,
    ) -> None:
        self.vg = vg
        self.clone_lv = clone_lv
        self.logger = logger
        self.rtslib_mod = rtslib_mod
        self.configfs_root = configfs_root
        self.storage_backend = storage_backend if storage_backend is not None else backend
        self._lio_enable_paths: list[Path] = []
        self._tgt_deleted: list[tuple[int, int, int]] = []

    def __enter__(self) -> CloneClientDisconnect:
        # LIO: disable the TPG(s) that expose this clone.
        if self.rtslib_mod is not None and self.configfs_root.is_dir():
            try:
                backups, _reasons = collect_lio_backups_for_lv(
                    self.vg,
                    self.clone_lv,
                    self.rtslib_mod,
                    configfs_root=self.configfs_root,
                    backend=self.storage_backend,
                )
            except Exception as exc:
                self.logger.log(f"[ISCSI] Could not inspect LIO targets for {self.clone_lv}: {exc}")
                backups = []
            seen: set[Path] = set()
            for _so, _luns, spec in backups:
                for lun in spec.luns:
                    enable_path = (
                        self.configfs_root
                        / str(lun.fabric or "iscsi")
                        / str(lun.target_wwn)
                        / f"tpgt_{int(lun.tpg_tag)}"
                        / "enable"
                    )
                    if enable_path in seen:
                        continue
                    seen.add(enable_path)
                    try:
                        if enable_path.read_text(encoding="ascii").strip() == "1":
                            enable_path.write_text("0\n", encoding="ascii")
                            self._lio_enable_paths.append(enable_path)
                    except OSError as exc:
                        self.logger.log(
                            f"[ISCSI] Could not disable LIO target {enable_path}: {exc}"
                        )
            if self._lio_enable_paths:
                self.logger.log(
                    f"[ISCSI] Disabled {len(self._lio_enable_paths)} LIO target portal group(s) "
                    f"to disconnect clients from {self.clone_lv}."
                )

        # tgt: delete established connections for the matching target.
        if shutil.which("tgtadm"):
            res = nc.run_capture(
                ["tgtadm", "--lld", "iscsi", "--op", "show", "--mode", "target"],
                timeout=30,
            )
            if res.returncode == 0:
                target_ids = _clone_dev_identities(
                    self.vg, self.clone_lv, backend=self.storage_backend
                )
                for spec in parse_tgtadm_targets(res.stdout):
                    if not (target_ids & nc.canonical_dev_identities(spec.backing_store)):
                        continue
                    conn_res = nc.run_capture(
                        [
                            "tgtadm",
                            "--lld",
                            "iscsi",
                            "--op",
                            "show",
                            "--mode",
                            "conn",
                            "--tid",
                            str(spec.tid),
                        ],
                        timeout=30,
                    )
                    if conn_res.returncode != 0:
                        continue
                    current_sid: int | None = None
                    for raw_line in conn_res.stdout.splitlines():
                        m_sess = re.match(r"^\s*Session:\s*(\d+)", raw_line)
                        if m_sess:
                            current_sid = int(m_sess.group(1))
                            continue
                        m_conn = re.match(r"^\s*Connection:\s*(\d+)", raw_line)
                        if not m_conn or current_sid is None:
                            continue
                        cid = int(m_conn.group(1))
                        del_res = nc.run_capture(
                            [
                                "tgtadm",
                                "--lld",
                                "iscsi",
                                "--op",
                                "delete",
                                "--mode",
                                "conn",
                                "--tid",
                                str(spec.tid),
                                "--sid",
                                str(current_sid),
                                "--cid",
                                str(cid),
                                "--force",
                            ],
                            timeout=30,
                        )
                        if del_res.returncode == 0:
                            self._tgt_deleted.append((spec.tid, current_sid, cid))
                        else:
                            self.logger.log(
                                f"[ISCSI] tgtadm delete connection tid={spec.tid} "
                                f"sid={current_sid} cid={cid} "
                                f"failed: {(del_res.stderr or del_res.stdout).strip()}"
                            )

        if self._lio_enable_paths or self._tgt_deleted:
            # Give the kernel/initiator a moment to notice the logout before
            # CloneServingQuiesce checks for active sessions.
            nc.udev_settle()
            time.sleep(1.0)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        for enable_path in self._lio_enable_paths:
            try:
                enable_path.write_text("1\n", encoding="ascii")
            except OSError as exc:
                self.logger.log(f"[ISCSI] Failed to re-enable LIO target {enable_path}: {exc}")
        if self._lio_enable_paths:
            self.logger.log(
                f"[ISCSI] Re-enabled {len(self._lio_enable_paths)} LIO target portal group(s)."
            )
        self._lio_enable_paths.clear()
        self._tgt_deleted.clear()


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
        cfg: Any,
        logger: nc.RunLogger,
        rtslib_mod: Any | None = None,
        configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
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

        master_backend = getattr(self.cfg, "storage_backend", None)
        backups, active_reasons = collect_lio_backups_for_lv(
            self.cfg.vg,
            self.cfg.master_lv,
            rtslib_mod,
            configfs_root=self.configfs_root,
            backend=master_backend,
        )
        if not backups:
            return self

        if active_reasons:
            detail = "; ".join(active_reasons)
            raise nc.SafetyAbortError(
                f"Master LV {self.cfg.vg}/{self.cfg.master_lv} has active LIO iSCSI session(s): "
                f"{detail}. Disconnect the iSCSI client before mounting or updating."
            )

        so_names = ", ".join(spec.name for _, _, spec in backups)
        if getattr(self.cfg, "dry_run", False):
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
                self._detached.append(spec)
                try:
                    for lun in lun_objs:
                        lun.delete()
                    so.delete()
                except BaseException:
                    try:
                        if hasattr(so, "delete"):
                            so.delete()
                    except Exception:
                        pass
                    raise
        except BaseException:
            self._restore(ignore_quiescent_check=True, raise_on_error=False)
            raise

        nc.udev_settle()
        # Wait briefly for kernel DM/ZVOL open_count to drop to 0 after LIO closes the block device
        master_backend = getattr(self.cfg, "storage_backend", None)
        for _ in range(20):
            lv_info = nc.query_lv_info(
                self.cfg.vg, self.cfg.master_lv, backend=master_backend
            )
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
            vm_state = nc.get_incus_vm_state(self.cfg.vm_name, self.cfg.run_as_user)
            host_mounted = nc.is_mountpoint(self.cfg.mount_dir)
            mounted_kids = nc.find_mounted_children(self.cfg.master_dev_path)
            if not nc.is_vm_quiescent_state(vm_state) or host_mounted or mounted_kids:
                reasons: list[str] = []
                if not nc.is_vm_quiescent_state(vm_state):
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
            master_backend = getattr(self.cfg, "storage_backend", None)
            for _ in range(8):
                lv_info = nc.query_lv_info(
                    self.cfg.vg, self.cfg.master_lv, backend=master_backend
                )
                if lv_info is None or not lv_info.is_open:
                    break
                nc.udev_settle()
                time.sleep(0.25)

            lv_info = nc.query_lv_info(
                self.cfg.vg, self.cfg.master_lv, backend=master_backend
            )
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
                        backend=master_backend,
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
                restore_lio_storage_object(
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


class CloneServingQuiesce:
    """
    Context manager managing the serving side of refreshing a single LVM thin clone
    across LIO, `tgt`, or standalone LVM.

    On entry: checks active client sessions; if busy, sets `skipped_reason` without
    modifying targets. Otherwise (unless `dry_run=True`), detaches LUNs/backstores
    so the caller can safely replace the LVM snapshot.

    On exit: always re-attaches detached LIO backstores / `tgt` LUNs if the clone LV
    exists, preserving exact WWN/attributes/ACL MappedLUNs (LIO) or SCSI ID/SN (tgt),
    and recording any restore failures in `restore_errors` without masking an earlier
    LVM exception.
    """

    def __init__(
        self,
        vg: str,
        clone_lv: str,
        logger: nc.RunLogger,
        *,
        rtslib_mod: Any | None = None,
        configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
        dry_run: bool = False,
        defer_lio_save: bool = False,
        storage_backend: str | None = None,
        backend: str | None = None,
    ) -> None:
        self.vg = vg
        self.clone_lv = clone_lv
        self.logger = logger
        self.rtslib_mod = rtslib_mod
        self.configfs_root = configfs_root
        self.dry_run = dry_run
        self.defer_lio_save = defer_lio_save
        self.storage_backend = storage_backend if storage_backend is not None else backend

        self.backend: str = "standalone"
        self.skipped_reason: str | None = None
        self.dry_run_detail: str | None = None
        self.detail_label: str = ""
        self.restore_errors: list[str] = []

        self._lio_detached: list[LioStorageBackup] = []
        self._tgt_detached: list[TgtLunSpec] = []

    @property
    def can_proceed(self) -> bool:
        return self.skipped_reason is None and not self.dry_run

    def _restore_lio(self) -> None:
        if not self._lio_detached or self.rtslib_mod is None:
            return
        specs = list(self._lio_detached)
        self._lio_detached.clear()
        if nc.query_lv_info(
            self.vg, self.clone_lv, backend=self.storage_backend
        ) is None:
            return
        for spec in specs:
            try:
                restore_lio_storage_object(self.rtslib_mod, spec, self.logger)
            except Exception as rest_exc:
                self.restore_errors.append(f"{spec.name}: {rest_exc}")
        if not self.defer_lio_save:
            try:
                self.rtslib_mod.RTSRoot().save_to_file()
            except Exception as save_exc:
                self.logger.log(f"[WARN] Could not persist LIO saveconfig.json: {save_exc}")

    def _restore_tgt(self) -> None:
        if not self._tgt_detached:
            return
        specs = list(self._tgt_detached)
        self._tgt_detached.clear()
        if nc.query_lv_info(
            self.vg, self.clone_lv, backend=self.storage_backend
        ) is None:
            return
        for spec in specs:
            backing_dev = normalize_clone_backing_dev(
                spec.backing_store, self.vg, self.clone_lv, backend=self.storage_backend
            )
            add_res = nc.run_capture(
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
                self.restore_errors.append(
                    f"tid={spec.tid}/lun={spec.lun}: {(add_res.stderr or add_res.stdout).strip()}"
                )
                continue
            params: list[str] = []
            if spec.scsi_id:
                params.append(f"scsi_id={spec.scsi_id}")
            if spec.scsi_sn:
                params.append(f"scsi_sn={spec.scsi_sn}")
            if params:
                nc.run_capture(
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

    def __enter__(self) -> CloneServingQuiesce:
        # 1. Check LIO (primary)
        if self.rtslib_mod is not None and self.configfs_root.is_dir():
            backups, active_reasons = collect_lio_backups_for_lv(
                self.vg,
                self.clone_lv,
                self.rtslib_mod,
                configfs_root=self.configfs_root,
                backend=self.storage_backend,
            )
            if backups:
                self.backend = "lio"
                so_names = ", ".join(b.name for _, _, b in backups)
                self.detail_label = so_names
                if active_reasons:
                    detail = "; ".join(active_reasons)
                    self.logger.log(
                        f"[CLONE] SKIP {self.vg}/{self.clone_lv}: active LIO iSCSI session(s): {detail}"
                    )
                    self.skipped_reason = f"Active iSCSI session: {detail}"
                    return self
                if self.dry_run:
                    self.logger.log(
                        f"[DRY-RUN] Clone {self.vg}/{self.clone_lv} is idle in LIO (backstore: {so_names}); "
                        "would detach, recreate thin snapshot, and re-attach preserving WWN."
                    )
                    self.dry_run_detail = f"Idle in LIO ({so_names})"
                    return self

                self.logger.log(
                    f"[CLONE] Detaching idle LIO backstore(s) [{so_names}] for {self.vg}/{self.clone_lv}..."
                )
                try:
                    for so, lun_objs, spec in backups:
                        self._lio_detached.append(spec)
                        try:
                            for lun in lun_objs:
                                lun.delete()
                            so.delete()
                        except BaseException:
                            try:
                                if hasattr(so, "delete"):
                                    so.delete()
                            except Exception:
                                pass
                            raise
                    nc.udev_settle()
                except BaseException:
                    self._restore_lio()
                    raise
                return self

        # 2. Check tgt (fallback)
        if shutil.which("tgtadm"):
            res = nc.run_capture(
                ["tgtadm", "--lld", "iscsi", "--op", "show", "--mode", "target"],
                timeout=30,
            )
            if res.returncode == 0:
                target_ids = _clone_dev_identities(
                    self.vg, self.clone_lv, backend=self.storage_backend
                )
                matched = [
                    spec
                    for spec in parse_tgtadm_targets(res.stdout)
                    if target_ids & nc.canonical_dev_identities(spec.backing_store)
                ]
                if matched:
                    self.backend = "tgt"
                    tids = ", ".join(f"tid={s.tid}/lun={s.lun}" for s in matched)
                    self.detail_label = tids
                    busy = [
                        f"{s.target_iqn} ({len(s.active_sessions)} session(s))"
                        for s in matched
                        if s.active_sessions
                    ]
                    if busy:
                        detail = "; ".join(busy)
                        self.logger.log(
                            f"[CLONE] SKIP {self.vg}/{self.clone_lv}: active tgt iSCSI session(s): {detail}"
                        )
                        self.skipped_reason = f"Active tgt session: {detail}"
                        return self
                    if self.dry_run:
                        self.logger.log(
                            f"[DRY-RUN] Clone {self.vg}/{self.clone_lv} is idle in tgt ({tids}); "
                            "would detach LUN, recreate thin snapshot, and re-add LUN."
                        )
                        self.dry_run_detail = f"Idle in tgt ({tids})"
                        return self

                    try:
                        for spec in matched:
                            del_res = nc.run_capture(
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
                            self._tgt_detached.append(spec)
                        nc.udev_settle()
                    except BaseException:
                        self._restore_tgt()
                        raise
                    return self

        # 3. Standalone LVM/ZFS
        self.backend = "standalone"
        lv_info = nc.query_lv_info(
            self.vg, self.clone_lv, backend=self.storage_backend
        )
        if lv_info is not None and lv_info.is_open:
            self.logger.log(
                f"[CLONE] SKIP {self.vg}/{self.clone_lv}: LV is open (attr={lv_info.attr}) by an "
                "unrecognized holder (not LIO/tgt). Will not disrupt active consumer."
            )
            self.skipped_reason = f"LV open externally (attr={lv_info.attr})"
            return self

        if self.dry_run:
            self.dry_run_detail = "Idle standalone LVM thin snapshot"
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self._restore_lio()
        self._restore_tgt()


# ---------------------------------------------------------------------------
# Master LIO Exposure Backup, Status & Toggle Primitives
# ---------------------------------------------------------------------------


def lio_backup_to_dict(spec: LioStorageBackup) -> dict[str, Any]:
    """Serialize a `LioStorageBackup` descriptor into JSON-safe primitives."""
    return {
        "plugin": spec.plugin,
        "name": spec.name,
        "dev": spec.dev,
        "wwn": spec.wwn,
        "readonly": bool(spec.readonly),
        "write_back": bool(spec.write_back),
        "attributes": {str(k): v for k, v in spec.attributes.items()},
        "luns": [
            {
                "target_wwn": lun.target_wwn,
                "fabric": lun.fabric,
                "tpg_tag": int(lun.tpg_tag),
                "lun_index": int(lun.lun_index),
                "mapped_luns": [
                    {
                        "initiator_wwn": ml.initiator_wwn,
                        "mapped_lun": int(ml.mapped_lun),
                        "write_protect": bool(ml.write_protect),
                    }
                    for ml in lun.mapped_luns
                ],
            }
            for lun in spec.luns
        ],
    }


def lio_backup_from_dict(data: Mapping[str, Any]) -> LioStorageBackup:
    """Deserialize a JSON dictionary back into a `LioStorageBackup`."""
    raw_luns = data.get("luns") or []
    luns: list[LioLunSpec] = []
    for raw_lun in raw_luns:
        if not isinstance(raw_lun, Mapping):
            continue
        mapped_luns: list[LioMappedLunSpec] = []
        for raw_ml in raw_lun.get("mapped_luns") or []:
            if not isinstance(raw_ml, Mapping):
                continue
            mapped_luns.append(
                LioMappedLunSpec(
                    initiator_wwn=str(raw_ml["initiator_wwn"]),
                    mapped_lun=int(raw_ml["mapped_lun"]),
                    write_protect=bool(raw_ml.get("write_protect", False)),
                )
            )
        luns.append(
            LioLunSpec(
                target_wwn=str(raw_lun["target_wwn"]),
                fabric=str(raw_lun.get("fabric") or "iscsi"),
                tpg_tag=int(raw_lun["tpg_tag"]),
                lun_index=int(raw_lun["lun_index"]),
                mapped_luns=mapped_luns,
            )
        )
    attrs_raw = data.get("attributes")
    attrs = dict(attrs_raw) if isinstance(attrs_raw, Mapping) else {}
    wwn_raw = data.get("wwn")
    return LioStorageBackup(
        plugin=str(data.get("plugin") or "block"),
        name=str(data["name"]),
        dev=str(data["dev"]),
        wwn=str(wwn_raw) if wwn_raw else None,
        readonly=bool(data.get("readonly", False)),
        write_back=bool(data.get("write_back", False)),
        attributes=attrs,
        luns=luns,
    )


def save_lio_backup_file(
    path: Path,
    vg: str,
    lv: str,
    specs: Sequence[LioStorageBackup],
) -> None:
    """Atomically persist master LIO backstore/LUN/ACL descriptors to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "vg": vg,
        "lv": lv,
        "saved_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "specs": [lio_backup_to_dict(s) for s in specs],
    }
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, indent=2)
            fp.write("\n")
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def load_lio_backup_file(
    path: Path,
    expected_vg: str | None = None,
    expected_lv: str | None = None,
) -> list[LioStorageBackup]:
    """Load saved LIO backup specs from disk, returning [] if absent."""
    if not path.is_file():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError(f"Invalid LIO backup format in {path}: expected JSON object.")
    if expected_vg and raw.get("vg") and str(raw.get("vg")) != expected_vg:
        raise ValueError(
            f"LIO backup {path} belongs to VG {raw.get('vg')!r}, expected {expected_vg!r}."
        )
    if expected_lv and raw.get("lv") and str(raw.get("lv")) != expected_lv:
        raise ValueError(
            f"LIO backup {path} belongs to LV {raw.get('lv')!r}, expected {expected_lv!r}."
        )
    raw_specs = raw.get("specs")
    if not isinstance(raw_specs, list):
        raise ValueError(f"Invalid LIO backup format in {path}: 'specs' must be a list.")
    return [lio_backup_from_dict(item) for item in raw_specs if isinstance(item, Mapping)]


def _collect_target_labels(specs: Sequence[LioStorageBackup]) -> list[str]:
    labels: list[str] = []
    for spec in specs:
        for lun in spec.luns:
            lbl = f"{lun.target_wwn}/tpg{lun.tpg_tag}"
            if lbl not in labels:
                labels.append(lbl)
    return labels


def _inspect_lio_tpg_acl_config(
    target_labels: Sequence[str],
    *,
    saved_specs: Sequence[LioStorageBackup] = (),
    rtslib_mod: Any | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
) -> tuple[str, list[str]]:
    """
    Inspect the effective ACL mode ('static' | 'demo' | '') and allowed initiator
    IQNs for the given LIO target label(s) (`<iqn>/tpg<n>`), falling back to
    saved backup metadata when configfs/rtslib is unavailable.
    """
    parsed_targets: list[tuple[str, int]] = []
    for lbl in target_labels:
        s = str(lbl or "").strip()
        if not s:
            continue
        if "/tpg" in s:
            wwn, tag_s = s.rsplit("/tpg", 1)
            try:
                tag = int(tag_s)
            except ValueError:
                tag = 1
        else:
            wwn, tag = s, 1
        parsed_targets.append((wwn.lower(), tag))

    acl_mode = ""
    initiators: list[str] = []

    if parsed_targets and rtslib_mod is not None:
        try:
            root = rtslib_mod.RTSRoot()
            for tgt in list(root.targets):
                if getattr(tgt.fabric_module, "name", "") != "iscsi":
                    continue
                t_wwn = str(getattr(tgt, "wwn", "")).lower()
                for tpg in list(getattr(tgt, "tpgs", [])):
                    if (t_wwn, int(getattr(tpg, "tag", 1))) not in parsed_targets:
                        continue
                    gen_val = None
                    if hasattr(tpg, "get_attribute"):
                        try:
                            gen_val = str(tpg.get_attribute("generate_node_acls")).strip()
                        except Exception:
                            gen_val = None
                    if gen_val is None and hasattr(tpg, "dump"):
                        try:
                            dumped = tpg.dump() or {}
                            attrs = dumped.get("attributes") or {}
                            if "generate_node_acls" in attrs:
                                gen_val = str(attrs["generate_node_acls"]).strip()
                        except Exception:
                            gen_val = None
                    if gen_val == "1":
                        acl_mode = "demo"
                    elif gen_val == "0":
                        acl_mode = "static"
                    for acl in list(getattr(tpg, "node_acls", [])):
                        wwn = str(getattr(acl, "node_wwn", "")).strip().lower()
                        if wwn and wwn not in initiators:
                            initiators.append(wwn)
            if not acl_mode and parsed_targets:
                acl_mode = "static" if initiators else "demo"
            return acl_mode, initiators
        except Exception:
            pass

    if parsed_targets:
        iscsi_dir = configfs_root / "iscsi"
        found_tpg_dir = False
        for wwn, tag in parsed_targets:
            tpg_dir = iscsi_dir / wwn / f"tpgt_{tag}"
            if not tpg_dir.is_dir():
                continue
            found_tpg_dir = True
            gen_path = tpg_dir / "attrib" / "generate_node_acls"
            try:
                if gen_path.is_file():
                    gen_val = gen_path.read_text(encoding="utf-8", errors="ignore").strip()
                    if gen_val == "1":
                        acl_mode = "demo"
                    elif gen_val == "0":
                        acl_mode = "static"
            except OSError:
                pass
            acls_dir = tpg_dir / "acls"
            try:
                if acls_dir.is_dir():
                    for entry in sorted(acls_dir.iterdir(), key=lambda p: p.name):
                        if entry.is_dir():
                            name = entry.name.strip().lower()
                            if name and name not in initiators:
                                initiators.append(name)
            except OSError:
                pass
        if found_tpg_dir:
            if not acl_mode:
                acl_mode = "static" if initiators else "demo"
            return acl_mode, initiators

    if saved_specs:
        for spec in saved_specs:
            for ls in spec.luns:
                for ml in ls.mapped_luns:
                    wwn = str(ml.initiator_wwn or "").strip().lower()
                    if wwn and wwn not in initiators:
                        initiators.append(wwn)
        acl_mode = "static" if initiators else "demo"
    return acl_mode, initiators


def get_master_iscsi_status(
    vg: str,
    master_lv: str,
    *,
    backup_file: Path = DEFAULT_MASTER_LIO_BACKUP_FILE,
    rtslib_mod: Any | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    backend: str | None = None,
    storage_backend: str | None = None,
) -> dict[str, Any]:
    """Inspect live LIO exposure + saved backup status for `vg/master_lv`."""
    eff_backend = backend if backend is not None else storage_backend
    exposed = False
    backstores: list[str] = []
    targets: list[str] = []
    active_sessions: list[str] = []
    used_configfs = False

    if rtslib_mod is None and _import_rtslib is _ORIG_IMPORT_RTSLIB:
        cf_detailed = _inspect_lio_clones_configfs_detailed(
            vg, (master_lv,), configfs_root=configfs_root, backend=eff_backend
        )
        if cf_detailed is not None:
            cf_sessions, cf_targets, cf_backstores = cf_detailed
            backstores = list(cf_backstores[master_lv])
            targets = list(cf_targets[master_lv])
            active_sessions = list(cf_sessions[master_lv])
            exposed = bool(backstores)
            used_configfs = True

    if not used_configfs:
        effective_rtslib = rtslib_mod if rtslib_mod is not None else _import_rtslib()
        if effective_rtslib is not None and (rtslib_mod is not None or configfs_root.is_dir()):
            backups, active_reasons = collect_lio_backups_for_lv(
                vg,
                master_lv,
                effective_rtslib,
                configfs_root=configfs_root,
                backend=eff_backend,
            )
            specs = [spec for _, _, spec in backups]
            exposed = bool(specs)
            backstores = [f"{spec.plugin}/{spec.name}" for spec in specs]
            targets = _collect_target_labels(specs)
            active_sessions = list(active_reasons)
        else:
            holders = find_lio_backstore_holders(
                vg, master_lv, configfs_root=configfs_root, backend=eff_backend
            )
            exposed = bool(holders)
            backstores = [name for name, _dev in holders]

    saved_specs: list[LioStorageBackup] = []
    try:
        saved_specs = load_lio_backup_file(backup_file, expected_vg=vg, expected_lv=master_lv)
    except Exception:
        saved_specs = []

    saved_backstores = [f"{spec.plugin}/{spec.name}" for spec in saved_specs]
    saved_targets = _collect_target_labels(saved_specs)

    effective_targets = targets if exposed else saved_targets
    acl_mode, initiator_iqns = _inspect_lio_tpg_acl_config(
        effective_targets,
        saved_specs=saved_specs,
        rtslib_mod=rtslib_mod,
        configfs_root=configfs_root,
    )

    state = "ACTIVE" if active_sessions else ("EXPOSED" if exposed else "UNEXPOSED")
    return {
        "exposed": exposed,
        "state": state,
        "backstores": backstores,
        "targets": targets,
        "active_sessions": active_sessions,
        "has_saved_backup": bool(saved_specs),
        "saved_backstores": saved_backstores,
        "saved_targets": saved_targets,
        "acl_mode": acl_mode,
        "initiator_iqns": initiator_iqns,
        "backup_file": str(backup_file),
        "can_expose": (not exposed) and bool(saved_specs),
        "can_unexpose": exposed and not bool(active_sessions),
    }


def unexpose_master_lio(
    cfg: Any,
    logger: nc.RunLogger,
    *,
    backup_file: Path = DEFAULT_MASTER_LIO_BACKUP_FILE,
    rtslib_mod: Any | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
) -> dict[str, Any]:
    """
    Save current LIO backstore/LUN/ACL config for `cfg.vg/cfg.master_lv`,
    detach it from LIO (if idle), and persist `saveconfig.json`.
    """
    effective_rtslib = rtslib_mod if rtslib_mod is not None else _import_rtslib()
    if effective_rtslib is None or (rtslib_mod is None and not configfs_root.is_dir()):
        raise RuntimeError(
            "LIO iSCSI subsystem (rtslib_fb / configfs) is not available on this host."
        )

    master_backend = getattr(cfg, "storage_backend", None)
    backups, active_reasons = collect_lio_backups_for_lv(
        cfg.vg,
        cfg.master_lv,
        effective_rtslib,
        configfs_root=configfs_root,
        backend=master_backend,
    )
    if not backups:
        return {
            "changed": False,
            "exposed": False,
            "backstores": [],
            "targets": [],
            "backup_file": str(backup_file),
            "detail": f"{cfg.vg}/{cfg.master_lv} is already unexposed in LIO.",
        }

    if active_reasons:
        detail = "; ".join(active_reasons)
        raise nc.SafetyAbortError(
            f"Master LV {cfg.vg}/{cfg.master_lv} has active LIO iSCSI session(s): {detail}. "
            "Disconnect the iSCSI client before unexposing."
        )

    specs = [spec for _, _, spec in backups]
    save_lio_backup_file(backup_file, cfg.vg, cfg.master_lv, specs)
    so_names = ", ".join(spec.name for spec in specs)
    logger.log(
        f"[ISCSI] Saved LIO target metadata for {cfg.vg}/{cfg.master_lv} to {backup_file}."
    )

    detached_specs: list[LioStorageBackup] = []
    try:
        for so, lun_objs, spec in backups:
            detached_specs.append(spec)
            try:
                for lun in lun_objs:
                    lun.delete()
                so.delete()
            except BaseException:
                try:
                    if hasattr(so, "delete"):
                        so.delete()
                except Exception:
                    pass
                raise
    except BaseException:
        for spec in detached_specs:
            try:
                restore_lio_storage_object(
                    effective_rtslib, spec, logger, log_prefix="[ISCSI]"
                )
            except Exception:
                pass
        raise

    nc.udev_settle()
    master_backend = getattr(cfg, "storage_backend", None)
    for _ in range(20):
        lv_info = nc.query_lv_info(cfg.vg, cfg.master_lv, backend=master_backend)
        if lv_info is None or not lv_info.is_open:
            break
        time.sleep(0.25)

    try:
        effective_rtslib.RTSRoot().save_to_file()
    except Exception as save_exc:
        logger.log(f"[WARN] Could not persist LIO saveconfig.json: {save_exc}")

    logger.log(
        f"[ISCSI] Unexposed LIO backstore(s) [{so_names}] for {cfg.vg}/{cfg.master_lv}."
    )
    return {
        "changed": True,
        "exposed": False,
        "backstores": [f"{spec.plugin}/{spec.name}" for spec in specs],
        "targets": _collect_target_labels(specs),
        "backup_file": str(backup_file),
        "detail": f"Unexposed LIO backstore(s) [{so_names}] and saved target config.",
    }


def expose_master_lio(
    cfg: Any,
    logger: nc.RunLogger,
    *,
    backup_file: Path = DEFAULT_MASTER_LIO_BACKUP_FILE,
    rtslib_mod: Any | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
) -> dict[str, Any]:
    """
    Verify master quiescence and restore previously saved LIO backstore/LUN/ACL
    configuration for `cfg.vg/cfg.master_lv`, then persist `saveconfig.json`.
    """
    effective_rtslib = rtslib_mod if rtslib_mod is not None else _import_rtslib()
    if effective_rtslib is None or (rtslib_mod is None and not configfs_root.is_dir()):
        raise RuntimeError(
            "LIO iSCSI subsystem (rtslib_fb / configfs) is not available on this host."
        )

    master_backend = getattr(cfg, "storage_backend", None)
    backups, _active = collect_lio_backups_for_lv(
        cfg.vg,
        cfg.master_lv,
        effective_rtslib,
        configfs_root=configfs_root,
        backend=master_backend,
    )
    if backups:
        specs = [spec for _, _, spec in backups]
        return {
            "changed": False,
            "exposed": True,
            "backstores": [f"{spec.plugin}/{spec.name}" for spec in specs],
            "targets": _collect_target_labels(specs),
            "backup_file": str(backup_file),
            "detail": f"{cfg.vg}/{cfg.master_lv} is already exposed in LIO.",
        }

    saved_specs = load_lio_backup_file(
        backup_file,
        expected_vg=cfg.vg,
        expected_lv=cfg.master_lv,
    )
    if not saved_specs:
        raise nc.SafetyAbortError(
            f"No saved LIO target backup found at {backup_file}. "
            f"Configure an LIO target for {cfg.vg}/{cfg.master_lv} in targetcli first."
        )

    try:
        import win_redirects as wr

        wr.recover_swapped_links_if_needed(
            cfg, logger, base=getattr(cfg, "clone_state_dir", None)
        )
    except nc.SafetyAbortError:
        raise
    except Exception as exc:
        raise nc.SafetyAbortError(
            f"Cannot expose {cfg.vg}/{cfg.master_lv}: pre-expose Windows link recovery failed ({exc}). "
            "Recover swapped Windows links before exposing master over iSCSI."
        ) from exc

    verify_master_quiescent(cfg)

    for spec in saved_specs:
        spec.dev = normalize_clone_backing_dev(
            spec.dev, cfg.vg, cfg.master_lv, backend=master_backend
        )
        restore_lio_storage_object(effective_rtslib, spec, logger, log_prefix="[ISCSI]")

    try:
        effective_rtslib.RTSRoot().save_to_file()
    except Exception as save_exc:
        logger.log(f"[WARN] Could not persist LIO saveconfig.json: {save_exc}")

    so_names = ", ".join(spec.name for spec in saved_specs)
    logger.log(
        f"[ISCSI] Exposed LIO backstore(s) [{so_names}] for {cfg.vg}/{cfg.master_lv}."
    )
    return {
        "changed": True,
        "exposed": True,
        "backstores": [f"{spec.plugin}/{spec.name}" for spec in saved_specs],
        "targets": _collect_target_labels(saved_specs),
        "backup_file": str(backup_file),
        "detail": f"Exposed LIO backstore(s) [{so_names}] for {cfg.vg}/{cfg.master_lv}.",
    }


# ---------------------------------------------------------------------------
# Clone Target Provisioning, Removal & Target IQN Migration
# ---------------------------------------------------------------------------

_ISCSI_IQN_RE = re.compile(
    r"^iqn\.\d{4}-(0[1-9]|1[0-2])\.[a-z0-9-]+(?:\.[a-z0-9-]+)*(?::[a-z0-9.:_-]+)?$"
)
_ISCSI_EUI_NAA_RE = re.compile(r"^(?:eui\.[0-9a-f]{16}|naa\.[0-9a-f]{16,32})$")
_LIO_BACKSTORE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_iscsi_iqn(raw: str, label: str = "iSCSI IQN") -> str:
    """Validate and normalize an RFC 3720/3722 iSCSI Qualified Name (or EUI/NAA)."""
    cleaned = (raw or "").strip().lower()
    if not cleaned or len(cleaned) > 223:
        raise ValueError(
            f"Invalid {label} {raw!r}: must be 11-223 characters (e.g. 'iqn.2026-01.lan.nas-host:game-pc1')."
        )
    if not (_ISCSI_IQN_RE.match(cleaned) or _ISCSI_EUI_NAA_RE.match(cleaned)):
        raise ValueError(
            f"Invalid {label} {raw!r}: expected lowercase RFC 3720 format 'iqn.YYYY-MM.reverse.domain[:identifier]'."
        )
    return cleaned


def validate_backstore_name(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not _LIO_BACKSTORE_NAME_RE.match(cleaned):
        raise ValueError(
            f"Invalid LIO backstore name {raw!r}: use 1-64 characters matching [A-Za-z0-9._-]."
        )
    return cleaned


def suggest_backstore_name(clone_lv: str) -> str:
    base = clone_lv.strip()
    if base.startswith("lv_"):
        base = base[3:]
    sanitized = re.sub(r"[^A-Za-z0-9._-]", "_", base).lstrip("._-")
    return sanitized[:64] or "game_clone"


DEFAULT_CLONE_INITIATOR_PREFIX = "iqn.1991-05.com.microsoft:pc"


def clone_index_from_lv(clone_lv: str) -> int:
    """Return the numeric PC index from a clone LV name (`lv_game_pc3` -> 3), or 0."""
    match = re.match(r"^lv_game_pc(\d+)$", (clone_lv or "").strip(), re.IGNORECASE)
    return int(match.group(1)) if match else 0


def clone_index_from_target_iqn(target_iqn: str) -> int:
    """Return the trailing number of an iSCSI target IQN (`...:game-pc3` -> 3), or 0."""
    raw = (target_iqn or "").strip()
    match = re.search(r"(?:iqn|eui|naa)\.[^\s/()]+", raw, re.IGNORECASE)
    token = match.group(0) if match else raw
    num = re.search(r"(\d+)$", token)
    return int(num.group(1)) if num else 0


def suggest_clone_initiator_iqn(
    clone_lv: str,
    configured_clones: Sequence[str] = (),
    *,
    target_iqn: str = "",
) -> str:
    """
    Default per-clone client initiator IQN: `iqn.1991-05.com.microsoft:pc<N>`.

    The number follows the served target IQN's trailing digits
    (`...:game-pc3` -> `pc3`), then the clone's own `lv_game_pc<N>` index.
    When neither has a number, assigns the next index after the highest
    configured clone (1 when none exist).
    """
    idx = clone_index_from_target_iqn(target_iqn) or clone_index_from_lv(clone_lv)
    if idx <= 0:
        highest = 0
        for c in configured_clones:
            highest = max(highest, clone_index_from_lv(str(c)))
        idx = highest + 1
    return f"{DEFAULT_CLONE_INITIATOR_PREFIX}{idx}"


def suggest_clone_iqn(
    clone_lv: str,
    existing_targets: Sequence[str] = (),
    hostname: str = "",
) -> str:
    """Build a sensible default iSCSI target IQN matching existing host targets."""
    suffix = clone_lv.strip()
    if suffix.startswith("lv_"):
        suffix = suffix[3:]
    suffix_clean = (
        re.sub(r"[^a-z0-9.:-]", "-", suffix.lower().replace("_", "-")).strip("-._:")
        or "game-clone"
    )

    prefix = ""
    for raw_tgt in existing_targets:
        token = str(raw_tgt or "").strip()
        if token.startswith("tgt:"):
            token = token[4:].strip()
        token = token.split("/", 1)[0].split(None, 1)[0].strip().lower()
        if token.startswith("iqn.") and ":" in token:
            candidate_prefix = token.split(":", 1)[0]
            if _ISCSI_IQN_RE.match(f"{candidate_prefix}:{suffix_clean}"):
                prefix = candidate_prefix
                break

    if not prefix:
        raw_host = (hostname or os.uname().nodename or "nas-host").strip().lower()
        safe_host = re.sub(r"[^a-z0-9-]", "-", raw_host).strip("-") or "nas-host"
        prefix = f"iqn.2026-01.lan.{safe_host}"

    return f"{prefix}:{suffix_clean}"


def _extract_iqn_from_target_label(label: str) -> str:
    cleaned = (label or "").strip()
    if cleaned.startswith("tgt:"):
        cleaned = cleaned[4:].strip()
    cleaned = cleaned.split(None, 1)[0]
    if "/tpg" in cleaned:
        cleaned = cleaned.split("/tpg", 1)[0]
    return cleaned


def _ensure_tpg_portal(rtslib_mod: Any, tpg: Any, ip_addr: str, port: int) -> None:
    if not hasattr(rtslib_mod, "NetworkPortal"):
        return
    existing = list(getattr(tpg, "network_portals", []))
    for p in existing:
        p_ip = str(getattr(p, "ip_address", "")).strip("[]")
        p_port = int(getattr(p, "port", 0) or 0)
        if p_ip == ip_addr.strip("[]") and p_port == int(port):
            return
    _call_with_supported_kwargs(rtslib_mod.NetworkPortal, tpg, ip_addr, int(port))


def _set_tpg_enable(tpg: Any, enabled: bool) -> None:
    try:
        tpg.enable = bool(enabled)
    except Exception:
        pass


def _copy_tpg_settings(src_tpg: Any, dst_tpg: Any, rtslib_mod: Any) -> None:
    """Copy portals, attributes, parameters, and CHAP credentials from `src_tpg` to `dst_tpg`."""
    tpg_dump = src_tpg.dump() if hasattr(src_tpg, "dump") else {}
    if not isinstance(tpg_dump, Mapping):
        tpg_dump = {}

    # 1. Network portals
    copied_portal = False
    for portal in list(getattr(src_tpg, "network_portals", [])):
        ip_addr = str(getattr(portal, "ip_address", "") or "").strip()
        port = int(getattr(portal, "port", 3260) or 3260)
        if ip_addr:
            try:
                _ensure_tpg_portal(rtslib_mod, dst_tpg, ip_addr, port)
                copied_portal = True
            except Exception:
                pass
    if not copied_portal:
        for p_dict in tpg_dump.get("portals") or []:
            if isinstance(p_dict, Mapping) and p_dict.get("ip_address"):
                try:
                    _ensure_tpg_portal(
                        rtslib_mod,
                        dst_tpg,
                        str(p_dict["ip_address"]),
                        int(p_dict.get("port") or 3260),
                    )
                except Exception:
                    pass

    # 2. TPG attributes & parameters
    attrs = tpg_dump.get("attributes")
    if not isinstance(attrs, Mapping):
        attrs = getattr(src_tpg, "attributes", {})
    if isinstance(attrs, Mapping) and hasattr(dst_tpg, "set_attribute"):
        for k, v in attrs.items():
            try:
                dst_tpg.set_attribute(str(k), str(v))
            except Exception:
                pass

    params = tpg_dump.get("parameters")
    if not isinstance(params, Mapping):
        params = getattr(src_tpg, "parameters", {})
    if isinstance(params, Mapping) and hasattr(dst_tpg, "set_parameter"):
        for k, v in params.items():
            try:
                dst_tpg.set_parameter(str(k), str(v))
            except Exception:
                pass

    # 3. Optional TPG-level discovery/session CHAP fields
    for chap_attr in ("chap_userid", "chap_password", "chap_mutual_userid", "chap_mutual_password"):
        val = getattr(src_tpg, chap_attr, None)
        if val:
            try:
                setattr(dst_tpg, chap_attr, val)
            except Exception:
                pass


def provision_lio_clone_target(
    vg: str,
    clone_lv: str,
    target_iqn: str,
    logger: nc.RunLogger,
    *,
    backstore_name: str = "",
    portal_ip: str = "0.0.0.0",
    portal_port: int = 3260,
    acl_mode: str = "demo",
    initiator_iqns: Sequence[str] = (),
    rtslib_mod: Any | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    backend: str | None = None,
    storage_backend: str | None = None,
) -> dict[str, Any]:
    """
    Create an LIO block backstore, iSCSI target, TPG1, portal, LUN0, and ACL
    configuration for `<vg>/<clone_lv>`, persisting `saveconfig.json`.
    """
    eff_backend = backend if backend is not None else storage_backend
    norm_iqn = validate_iscsi_iqn(target_iqn, "Target IQN")
    norm_bs = validate_backstore_name(backstore_name or suggest_backstore_name(clone_lv))
    norm_acl_mode = (acl_mode or "demo").strip().lower()
    if norm_acl_mode not in {"demo", "static"}:
        raise ValueError(f"Unsupported ACL mode {acl_mode!r} (expected 'demo' or 'static').")
    norm_initiators = [
        validate_iscsi_iqn(item, "Initiator IQN")
        for item in initiator_iqns
        if str(item or "").strip()
    ]
    if norm_acl_mode == "static" and not norm_initiators:
        # Default the client initiator to match the target IQN's PC number.
        norm_initiators = [suggest_clone_initiator_iqn(clone_lv, target_iqn=norm_iqn)]
    if not (1 <= int(portal_port) <= 65535):
        raise ValueError(f"Invalid iSCSI portal port: {portal_port}.")
    norm_portal_ip = (portal_ip or "0.0.0.0").strip()
    if not norm_portal_ip or any(ch in norm_portal_ip for ch in (" ", "\t", "\n", "/")):
        raise ValueError(f"Invalid iSCSI portal IP address: {portal_ip!r}.")

    effective_rtslib = rtslib_mod if rtslib_mod is not None else _import_rtslib()
    if effective_rtslib is None or (rtslib_mod is None and not configfs_root.is_dir()):
        raise RuntimeError(
            "LIO iSCSI subsystem (rtslib_fb / configfs) is not available on this host."
        )

    dev_path = _volume_dev_path(vg, clone_lv, backend=eff_backend)
    root = effective_rtslib.RTSRoot()
    clone_ids = _clone_dev_identities(vg, clone_lv, backend=eff_backend)

    for so in list(root.storage_objects):
        so_name = str(getattr(so, "name", ""))
        udev_path = str(getattr(so, "udev_path", "") or "")
        if so_name == norm_bs:
            raise ValueError(
                f"LIO backstore {norm_bs!r} already exists (device: {udev_path or 'unknown'})."
            )
        if udev_path and (clone_ids & nc.canonical_dev_identities(udev_path)):
            raise ValueError(
                f"Clone {vg}/{clone_lv} is already attached to LIO backstore {so_name!r}."
            )

    for tgt in list(root.targets):
        if str(getattr(tgt, "wwn", "")).lower() == norm_iqn:
            raise ValueError(
                f"LIO iSCSI target {norm_iqn!r} already exists; choose a unique IQN per clone."
            )

    created_so = None
    created_target = None
    try:
        created_so = _call_with_supported_kwargs(
            effective_rtslib.BlockStorageObject,
            name=norm_bs,
            dev=dev_path,
            readonly=False,
        )
        fabric = effective_rtslib.FabricModule("iscsi")
        created_target = _call_with_supported_kwargs(
            effective_rtslib.Target,
            fabric,
            wwn=norm_iqn,
        )
        tpg = _call_with_supported_kwargs(effective_rtslib.TPG, created_target, tag=1)
        _ensure_tpg_portal(effective_rtslib, tpg, norm_portal_ip, int(portal_port))
        _set_tpg_enable(tpg, True)
        effective_rtslib.LUN(tpg, storage_object=created_so, lun=0)

        if hasattr(tpg, "set_attribute"):
            tpg.set_attribute("authentication", "0")
            tpg.set_attribute("cache_dynamic_acls", "0")
            if norm_acl_mode == "demo":
                tpg.set_attribute("generate_node_acls", "1")
                tpg.set_attribute("demo_mode_write_protect", "0")
            else:
                tpg.set_attribute("generate_node_acls", "0")
                tpg.set_attribute("demo_mode_write_protect", "1")

        if norm_acl_mode == "static":
            for init_iqn in norm_initiators:
                acl = _call_with_supported_kwargs(effective_rtslib.NodeACL, tpg, init_iqn)
                has_lun0 = any(
                    int(getattr(ml, "mapped_lun", -1)) == 0
                    and _extract_mapped_tpg_lun_index(ml) == 0
                    for ml in list(getattr(acl, "mapped_luns", []))
                )
                if not has_lun0:
                    _call_with_supported_kwargs(
                        effective_rtslib.MappedLUN,
                        acl,
                        mapped_lun=0,
                        tpg_lun=0,
                        write_protect=False,
                    )

        effective_rtslib.RTSRoot().save_to_file()
    except BaseException:
        if created_target is not None and hasattr(created_target, "delete"):
            try:
                created_target.delete()
            except Exception:
                pass
        if created_so is not None and hasattr(created_so, "delete"):
            try:
                created_so.delete()
            except Exception:
                pass
        raise

    logger.log(
        f"[ISCSI] Provisioned LIO target {norm_iqn}/tpg1 -> block/{norm_bs} ({dev_path}, acl_mode={norm_acl_mode})."
    )
    return {
        "backend": "lio",
        "backstore": f"block/{norm_bs}",
        "target_iqn": norm_iqn,
        "target": f"{norm_iqn}/tpg1",
        "portal": f"{norm_portal_ip}:{int(portal_port)}",
        "acl_mode": norm_acl_mode,
        "initiator_iqns": norm_initiators,
    }


def provision_master_lio_target(
    vg: str,
    master_lv: str,
    target_iqn: str,
    backup_file: Path,
    logger: nc.RunLogger,
    *,
    backstore_name: str = "",
    portal_ip: str = "0.0.0.0",
    portal_port: int = 3260,
    acl_mode: str = "demo",
    initiator_iqns: Sequence[str] = (),
    expose_now: bool = False,
    rtslib_mod: Any | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    backend: str | None = None,
    storage_backend: str | None = None,
) -> dict[str, Any]:
    """
    Provision an LIO block backstore + iSCSI target for the master LV (`<vg>/<master_lv>`),
    save its backup specification (`backup_file`), and optionally unexpose it right away so host
    updates remain safe until an iSCSI client or VM explicitly exposes it.
    """
    eff_backend = backend if backend is not None else storage_backend
    if backup_file.is_file():
        try:
            existing_specs = load_lio_backup_file(
                backup_file, expected_vg=vg, expected_lv=master_lv
            )
        except Exception:
            existing_specs = []
        if existing_specs:
            raise ValueError(
                f"Master {vg}/{master_lv} already has a saved LIO target backup ({backup_file}); "
                "expose it or rename its IQN instead."
            )

    effective_rtslib = rtslib_mod if rtslib_mod is not None else _import_rtslib()
    eff_bs = validate_backstore_name(backstore_name or suggest_backstore_name(master_lv))
    info = provision_lio_clone_target(
        vg,
        master_lv,
        target_iqn,
        logger,
        backstore_name=eff_bs,
        portal_ip=portal_ip,
        portal_port=portal_port,
        acl_mode=acl_mode,
        initiator_iqns=initiator_iqns,
        rtslib_mod=effective_rtslib,
        configfs_root=configfs_root,
        backend=eff_backend,
    )
    backups, _ = collect_lio_backups_for_lv(
        vg,
        master_lv,
        effective_rtslib,
        configfs_root=configfs_root,
        backend=eff_backend,
    )
    specs = [spec for _, _, spec in backups]
    save_lio_backup_file(backup_file, vg, master_lv, specs)

    if not expose_now:
        unexpose_master_lio(
            SimpleNamespace(vg=vg, master_lv=master_lv, storage_backend=eff_backend),
            logger,
            backup_file=backup_file,
            rtslib_mod=effective_rtslib,
            configfs_root=configfs_root,
        )

    return {
        **info,
        "backstore_name": eff_bs,
        "exposed": bool(expose_now),
        "backup_file": str(backup_file),
        "saved_targets": _collect_target_labels(specs),
        "detail": (
            f"Provisioned master iSCSI target {info['target_iqn']} ({vg}/{master_lv}) "
            + ("and left exposed." if expose_now else "and saved unexposed backup for safe updates.")
        ),
    }


def _apply_tpg_initiator_acls(
    rtslib_mod: Any,
    tpg: Any,
    acl_mode: str,
    initiator_iqns: Sequence[str],
    *,
    lun_indices: Sequence[int] = (),
) -> None:
    """
    Apply ACL mode ('demo' or 'static') and allowed initiator IQNs to an LIO TPG.
    When `lun_indices` is non-empty (volume currently exposed), ensures each static
    NodeACL has MappedLUN entries for those LUNs and removes unsolicited mappings.
    """
    if hasattr(tpg, "set_attribute"):
        tpg.set_attribute("authentication", "0")
        tpg.set_attribute("cache_dynamic_acls", "0")
        if acl_mode == "demo":
            tpg.set_attribute("generate_node_acls", "1")
            tpg.set_attribute("demo_mode_write_protect", "0")
        else:
            tpg.set_attribute("generate_node_acls", "0")
            tpg.set_attribute("demo_mode_write_protect", "1")

    wanted_set = set(initiator_iqns) if acl_mode == "static" else set()
    lun_set = set(int(i) for i in lun_indices)

    for acl in list(getattr(tpg, "node_acls", [])):
        wwn = str(getattr(acl, "node_wwn", "")).strip().lower()
        if wwn in wanted_set:
            continue
        other_luns = [
            ml
            for ml in list(getattr(acl, "mapped_luns", []))
            if lun_set and _extract_mapped_tpg_lun_index(ml) not in lun_set
        ]
        if other_luns:
            for ml in list(getattr(acl, "mapped_luns", [])):
                if _extract_mapped_tpg_lun_index(ml) in lun_set and hasattr(ml, "delete"):
                    ml.delete()
        elif hasattr(acl, "delete"):
            acl.delete()

    if acl_mode == "static":
        existing_acls = {
            str(getattr(a, "node_wwn", "")).strip().lower(): a
            for a in list(getattr(tpg, "node_acls", []))
        }
        for init_iqn in initiator_iqns:
            acl = existing_acls.get(init_iqn)
            if acl is None:
                acl = _call_with_supported_kwargs(rtslib_mod.NodeACL, tpg, init_iqn)
                existing_acls[init_iqn] = acl
            for lun_idx in lun_indices:
                has_lun = any(
                    _extract_mapped_tpg_lun_index(ml) == int(lun_idx)
                    for ml in list(getattr(acl, "mapped_luns", []))
                )
                if not has_lun:
                    _call_with_supported_kwargs(
                        rtslib_mod.MappedLUN,
                        acl,
                        mapped_lun=int(lun_idx),
                        tpg_lun=int(lun_idx),
                        write_protect=False,
                    )


def set_master_initiator_acls(
    vg: str,
    master_lv: str,
    acl_mode: str,
    logger: nc.RunLogger,
    *,
    initiator_iqns: Sequence[str] = (),
    target_iqn: str = "",
    disconnect_clients: bool = False,
    backup_file: Path = DEFAULT_MASTER_LIO_BACKUP_FILE,
    rtslib_mod: Any | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    backend: str | None = None,
    storage_backend: str | None = None,
) -> dict[str, Any]:
    """
    Update the allowed iSCSI client initiator IQN(s) and ACL mode ('static' or 'demo')
    for the master volume (`<vg>/<master_lv>`), supporting both live exposed LIO targets
    and unexposed targets stored in `backup_file`.
    """
    eff_backend = backend if backend is not None else storage_backend
    norm_acl_mode = (acl_mode or "static").strip().lower()
    if norm_acl_mode not in {"demo", "static"}:
        raise ValueError(f"Unsupported ACL mode {acl_mode!r} (expected 'demo' or 'static').")

    norm_initiators: list[str] = []
    if norm_acl_mode == "static":
        for item in initiator_iqns:
            s = str(item or "").strip()
            if not s:
                continue
            iqn = validate_iscsi_iqn(s, "Initiator IQN")
            if iqn not in norm_initiators:
                norm_initiators.append(iqn)
        if not norm_initiators:
            raise ValueError("Static ACL mode requires at least one client initiator IQN.")

    norm_target_iqn = (
        validate_iscsi_iqn(target_iqn, "Target IQN") if (target_iqn or "").strip() else ""
    )

    effective_rtslib = rtslib_mod if rtslib_mod is not None else _import_rtslib()
    if effective_rtslib is None or (rtslib_mod is None and not configfs_root.is_dir()):
        raise RuntimeError(
            "LIO iSCSI subsystem (rtslib_fb / configfs) is not available on this host."
        )

    root = effective_rtslib.RTSRoot()
    targets_by_wwn = {
        str(getattr(t, "wwn", "")).lower(): t
        for t in list(root.targets)
        if getattr(t.fabric_module, "name", "") == "iscsi"
    }

    backups, active_reasons = collect_lio_backups_for_lv(
        vg,
        master_lv,
        effective_rtslib,
        configfs_root=configfs_root,
        backend=eff_backend,
    )

    # Case 1: Master is currently exposed in LIO
    if backups:
        attached_by_iqn: dict[str, dict[int, list[int]]] = {}
        for _, _, spec in backups:
            for ls in spec.luns:
                if ls.fabric != "iscsi":
                    continue
                w = ls.target_wwn.lower()
                tpg_map = attached_by_iqn.setdefault(w, {})
                lun_list = tpg_map.setdefault(int(ls.tpg_tag), [])
                if int(ls.lun_index) not in lun_list:
                    lun_list.append(int(ls.lun_index))

        attached_iqns = list(attached_by_iqn.keys())
        if not attached_iqns:
            raise ValueError(
                f"Master {vg}/{master_lv} has an LIO backstore but is not attached to any iSCSI target."
            )
        if norm_target_iqn:
            if norm_target_iqn not in attached_iqns:
                raise ValueError(
                    f"Target {norm_target_iqn!r} is not attached to {vg}/{master_lv} "
                    f"(attached: {', '.join(attached_iqns)})."
                )
            chosen_iqn = norm_target_iqn
        elif len(attached_iqns) == 1:
            chosen_iqn = attached_iqns[0]
        else:
            raise ValueError(
                f"Master {vg}/{master_lv} is attached to multiple targets ({', '.join(attached_iqns)}); "
                "specify --target-iqn."
            )

        chosen_active = [
            r for r in active_reasons if r.lower().startswith(f"{chosen_iqn}/")
        ]
        if chosen_active and not disconnect_clients:
            raise nc.SafetyAbortError(
                f"Master {vg}/{master_lv} has active iSCSI session(s) on {chosen_iqn}: "
                f"{'; '.join(chosen_active)}. Disconnect clients first."
            )

        target_obj = targets_by_wwn.get(chosen_iqn)
        if target_obj is None:
            raise RuntimeError(f"LIO target {chosen_iqn!r} not found in RTSRoot.")

        disconnect_cm: Any = (
            CloneClientDisconnect(
                vg,
                master_lv,
                logger,
                rtslib_mod=effective_rtslib,
                configfs_root=configfs_root,
                storage_backend=eff_backend,
            )
            if (chosen_active and disconnect_clients)
            else None
        )
        if disconnect_cm is not None:
            disconnect_cm.__enter__()
        try:
            tpg_luns = attached_by_iqn[chosen_iqn]
            for tpg in list(getattr(target_obj, "tpgs", [])):
                tag = int(getattr(tpg, "tag", 1))
                if tag in tpg_luns:
                    _apply_tpg_initiator_acls(
                        effective_rtslib,
                        tpg,
                        norm_acl_mode,
                        norm_initiators,
                        lun_indices=tpg_luns[tag],
                    )
            effective_rtslib.RTSRoot().save_to_file()
        finally:
            if disconnect_cm is not None:
                disconnect_cm.__exit__(None, None, None)

        # Keep saved backup file (if any) synchronized
        if backup_file is not None and backup_file.is_file():
            try:
                saved = load_lio_backup_file(backup_file, expected_vg=vg, expected_lv=master_lv)
                updated_any = False
                for s in saved:
                    for ls in s.luns:
                        if ls.target_wwn.lower() == chosen_iqn:
                            ls.mapped_luns = (
                                [
                                    LioMappedLunSpec(
                                        initiator_wwn=iqn,
                                        mapped_lun=ls.lun_index,
                                        write_protect=False,
                                    )
                                    for iqn in norm_initiators
                                ]
                                if norm_acl_mode == "static"
                                else []
                            )
                            updated_any = True
                if updated_any:
                    save_lio_backup_file(backup_file, vg, master_lv, saved)
            except Exception:
                pass

        acl_desc = (
            f"static ({', '.join(norm_initiators)})"
            if norm_acl_mode == "static"
            else "demo (open to any initiator)"
        )
        logger.log(
            f"[ISCSI] Updated master LIO initiator ACLs for {vg}/{master_lv} ({chosen_iqn}): {acl_desc}."
        )
        return {
            "changed": True,
            "backend": "lio",
            "exposed": True,
            "vg": vg,
            "lv": master_lv,
            "target_iqn": chosen_iqn,
            "acl_mode": norm_acl_mode,
            "initiator_iqns": norm_initiators,
            "detail": f"Updated master iSCSI initiator ACLs for {chosen_iqn} to {acl_desc}.",
        }

    # Case 2: Master is unexposed with a saved LIO backup
    if backup_file is not None and backup_file.is_file():
        saved = load_lio_backup_file(backup_file, expected_vg=vg, expected_lv=master_lv)
        saved_iqns: list[str] = []
        saved_tags_by_iqn: dict[str, set[int]] = {}
        for s in saved:
            for ls in s.luns:
                w = ls.target_wwn.lower()
                if w not in saved_iqns:
                    saved_iqns.append(w)
                saved_tags_by_iqn.setdefault(w, set()).add(int(ls.tpg_tag))
        if saved_iqns:
            chosen_iqn = norm_target_iqn or (saved_iqns[0] if len(saved_iqns) == 1 else "")
            if not chosen_iqn or chosen_iqn not in saved_iqns:
                raise ValueError(
                    f"Saved backup for {vg}/{master_lv} references {', '.join(saved_iqns)}; "
                    "specify a matching --target-iqn."
                )

            shell_target = targets_by_wwn.get(chosen_iqn)
            if shell_target is not None:
                wanted_tags = saved_tags_by_iqn.get(chosen_iqn, {1})
                for tpg in list(getattr(shell_target, "tpgs", [])):
                    if int(getattr(tpg, "tag", 1)) in wanted_tags:
                        _apply_tpg_initiator_acls(
                            effective_rtslib,
                            tpg,
                            norm_acl_mode,
                            norm_initiators,
                            lun_indices=(),
                        )
                effective_rtslib.RTSRoot().save_to_file()

            for s in saved:
                for ls in s.luns:
                    if ls.target_wwn.lower() == chosen_iqn:
                        ls.mapped_luns = (
                            [
                                LioMappedLunSpec(
                                    initiator_wwn=iqn,
                                    mapped_lun=ls.lun_index,
                                    write_protect=False,
                                )
                                for iqn in norm_initiators
                            ]
                            if norm_acl_mode == "static"
                            else []
                        )
            save_lio_backup_file(backup_file, vg, master_lv, saved)

            acl_desc = (
                f"static ({', '.join(norm_initiators)})"
                if norm_acl_mode == "static"
                else "demo (open to any initiator)"
            )
            logger.log(
                f"[ISCSI] Updated saved master LIO initiator ACLs for {vg}/{master_lv} ({chosen_iqn}): {acl_desc}."
            )
            return {
                "changed": True,
                "backend": "lio-backup",
                "exposed": False,
                "vg": vg,
                "lv": master_lv,
                "target_iqn": chosen_iqn,
                "acl_mode": norm_acl_mode,
                "initiator_iqns": norm_initiators,
                "detail": f"Updated saved master iSCSI initiator ACLs for {chosen_iqn} to {acl_desc}.",
            }

    raise ValueError(
        f"Master {vg}/{master_lv} has no live or saved LIO iSCSI target configured. Setup master iSCSI first."
    )


def set_clone_initiator_acls(
    vg: str,
    clone_lv: str,
    acl_mode: str,
    logger: nc.RunLogger,
    *,
    initiator_iqns: Sequence[str] = (),
    target_iqn: str = "",
    disconnect_clients: bool = False,
    rtslib_mod: Any | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    backend: str | None = None,
    storage_backend: str | None = None,
) -> dict[str, Any]:
    """
    Update the allowed iSCSI client initiator IQN(s) and ACL mode ('static' or 'demo')
    for a served clone volume (`<vg>/<clone_lv>`).
    """
    eff_backend = backend if backend is not None else storage_backend
    norm_acl_mode = (acl_mode or "static").strip().lower()
    if norm_acl_mode not in {"demo", "static"}:
        raise ValueError(f"Unsupported ACL mode {acl_mode!r} (expected 'demo' or 'static').")

    norm_initiators: list[str] = []
    if norm_acl_mode == "static":
        for item in initiator_iqns:
            s = str(item or "").strip()
            if not s:
                continue
            iqn = validate_iscsi_iqn(s, "Initiator IQN")
            if iqn not in norm_initiators:
                norm_initiators.append(iqn)

    norm_target_iqn = (
        validate_iscsi_iqn(target_iqn, "Target IQN") if (target_iqn or "").strip() else ""
    )

    effective_rtslib = rtslib_mod if rtslib_mod is not None else _import_rtslib()
    if effective_rtslib is None or (rtslib_mod is None and not configfs_root.is_dir()):
        raise RuntimeError(
            "LIO iSCSI subsystem (rtslib_fb / configfs) is not available on this host."
        )

    backups, active_reasons = collect_lio_backups_for_lv(
        vg,
        clone_lv,
        effective_rtslib,
        configfs_root=configfs_root,
        backend=eff_backend,
    )
    if not backups:
        raise ValueError(
            f"Clone {vg}/{clone_lv} is not served over LIO iSCSI yet. "
            "Serve the clone first, then edit its initiator ACLs."
        )

    attached_by_iqn: dict[str, dict[int, list[int]]] = {}
    for _so, _luns, spec in backups:
        for ls in spec.luns:
            if ls.fabric != "iscsi":
                continue
            w = ls.target_wwn.lower()
            tpg_map = attached_by_iqn.setdefault(w, {})
            lun_list = tpg_map.setdefault(int(ls.tpg_tag), [])
            if int(ls.lun_index) not in lun_list:
                lun_list.append(int(ls.lun_index))

    attached_iqns = list(attached_by_iqn.keys())
    if not attached_iqns:
        raise ValueError(
            f"Clone {vg}/{clone_lv} has an LIO backstore but is not attached to any iSCSI target."
        )
    if norm_target_iqn:
        if norm_target_iqn not in attached_iqns:
            raise ValueError(
                f"Target {norm_target_iqn!r} is not attached to {vg}/{clone_lv} "
                f"(attached: {', '.join(attached_iqns)})."
            )
        chosen_iqn = norm_target_iqn
    elif len(attached_iqns) == 1:
        chosen_iqn = attached_iqns[0]
    else:
        raise ValueError(
            f"Clone {vg}/{clone_lv} is attached to multiple targets ({', '.join(attached_iqns)}); "
            "specify --target-iqn."
        )

    if norm_acl_mode == "static" and not norm_initiators:
        # Default the client initiator to match the target IQN's PC number.
        norm_initiators = [suggest_clone_initiator_iqn(clone_lv, target_iqn=chosen_iqn)]

    chosen_active = [
        r for r in active_reasons if r.lower().startswith(f"{chosen_iqn}/")
    ]
    if chosen_active and not disconnect_clients:
        raise nc.SafetyAbortError(
            f"Clone {vg}/{clone_lv} has active iSCSI session(s) on {chosen_iqn}: "
            f"{'; '.join(chosen_active)}. Disconnect the client first."
        )

    root = effective_rtslib.RTSRoot()
    targets_by_wwn = {
        str(getattr(t, "wwn", "")).lower(): t
        for t in list(root.targets)
        if getattr(t.fabric_module, "name", "") == "iscsi"
    }
    target_obj = targets_by_wwn.get(chosen_iqn)
    if target_obj is None:
        raise RuntimeError(f"LIO target {chosen_iqn!r} not found in RTSRoot.")

    disconnect_cm: Any = (
        CloneClientDisconnect(
            vg,
            clone_lv,
            logger,
            rtslib_mod=effective_rtslib,
            configfs_root=configfs_root,
            storage_backend=eff_backend,
        )
        if (chosen_active and disconnect_clients)
        else None
    )
    if disconnect_cm is not None:
        disconnect_cm.__enter__()
    try:
        tpg_luns = attached_by_iqn[chosen_iqn]
        for tpg in list(getattr(target_obj, "tpgs", [])):
            tag = int(getattr(tpg, "tag", 1))
            if tag in tpg_luns:
                _apply_tpg_initiator_acls(
                    effective_rtslib,
                    tpg,
                    norm_acl_mode,
                    norm_initiators,
                    lun_indices=tpg_luns[tag],
                )
        effective_rtslib.RTSRoot().save_to_file()
    finally:
        if disconnect_cm is not None:
            disconnect_cm.__exit__(None, None, None)

    acl_desc = (
        f"static ({', '.join(norm_initiators)})"
        if norm_acl_mode == "static"
        else "demo (open to any initiator)"
    )
    logger.log(
        f"[ISCSI] Updated clone LIO initiator ACLs for {vg}/{clone_lv} ({chosen_iqn}): {acl_desc}."
    )
    return {
        "changed": True,
        "backend": "lio",
        "vg": vg,
        "lv": clone_lv,
        "target_iqn": chosen_iqn,
        "acl_mode": norm_acl_mode,
        "initiator_iqns": norm_initiators,
        "detail": f"Updated iSCSI initiator ACLs for {clone_lv} ({chosen_iqn}) to {acl_desc}.",
    }


def deprovision_clone_target(
    vg: str,
    clone_lv: str,
    logger: nc.RunLogger,
    *,
    disconnect_clients: bool = False,
    rtslib_mod: Any | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    backend: str | None = None,
    storage_backend: str | None = None,
) -> dict[str, Any]:
    """
    Remove LIO / `tgt` iSCSI exports for `<vg>/<clone_lv>`, deleting empty targets
    and persisting `saveconfig.json`.
    """
    eff_backend = backend if backend is not None else storage_backend
    effective_rtslib = rtslib_mod if rtslib_mod is not None else _import_rtslib()
    removed_backstores: list[str] = []
    removed_targets: list[str] = []

    disconnect_cm: Any = (
        CloneClientDisconnect(
            vg,
            clone_lv,
            logger,
            rtslib_mod=effective_rtslib,
            configfs_root=configfs_root,
            storage_backend=eff_backend,
        )
        if disconnect_clients
        else None
    )

    if disconnect_cm is not None:
        disconnect_cm.__enter__()
    try:
        # 1. LIO cleanup
        if effective_rtslib is not None and (rtslib_mod is not None or configfs_root.is_dir()):
            backups, active_reasons = collect_lio_backups_for_lv(
                vg,
                clone_lv,
                effective_rtslib,
                configfs_root=configfs_root,
                backend=eff_backend,
            )
            if active_reasons and not disconnect_clients:
                raise nc.SafetyAbortError(
                    f"Clone {vg}/{clone_lv} has active LIO iSCSI session(s): "
                    f"{'; '.join(active_reasons)}. Disconnect client first or enable client disconnect."
                )
            if backups:
                affected_wwns: set[str] = set()
                for so, lun_objs, spec in backups:
                    for lun_spec in spec.luns:
                        affected_wwns.add(lun_spec.target_wwn)
                    for lun in lun_objs:
                        lun.delete()
                    so.delete()
                    removed_backstores.append(f"{spec.plugin}/{spec.name}")

                root = effective_rtslib.RTSRoot()
                for tgt in list(root.targets):
                    if str(getattr(tgt, "wwn", "")) not in affected_wwns:
                        continue
                    has_remaining_luns = any(
                        list(getattr(tpg, "luns", []))
                        for tpg in list(getattr(tgt, "tpgs", []))
                    )
                    if not has_remaining_luns and hasattr(tgt, "delete"):
                        tgt.delete()
                        removed_targets.append(str(tgt.wwn))

                # Clear any disabled TPG enable paths that belonged to deleted targets so
                # CloneClientDisconnect.__exit__ does not write to removed configfs dirs.
                if disconnect_cm is not None:
                    disconnect_cm._lio_enable_paths = [
                        p for p in disconnect_cm._lio_enable_paths if p.exists()
                    ]

                try:
                    effective_rtslib.RTSRoot().save_to_file()
                except Exception as save_exc:
                    logger.log(f"[WARN] Could not persist LIO saveconfig.json: {save_exc}")
                nc.udev_settle()

        # 2. tgt cleanup
        if shutil.which("tgtadm"):
            res = nc.run_capture(
                ["tgtadm", "--lld", "iscsi", "--op", "show", "--mode", "target"],
                timeout=30,
            )
            if res.returncode == 0:
                target_ids = _clone_dev_identities(vg, clone_lv, backend=eff_backend)
                all_luns = parse_tgtadm_targets(res.stdout)
                matched = [
                    spec
                    for spec in all_luns
                    if target_ids & nc.canonical_dev_identities(spec.backing_store)
                ]
                busy = [s for s in matched if s.active_sessions]
                if busy and not disconnect_clients:
                    desc = "; ".join(f"{s.target_iqn} ({len(s.active_sessions)} session(s))" for s in busy)
                    raise nc.SafetyAbortError(
                        f"Clone {vg}/{clone_lv} has active tgt iSCSI session(s): {desc}."
                    )
                tids_touched: set[int] = set()
                for spec in matched:
                    nc.run_capture(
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
                    tids_touched.add(spec.tid)
                for tid in sorted(tids_touched):
                    other_luns = [
                        s
                        for s in all_luns
                        if s.tid == tid
                        and s.lun > 0
                        and not (target_ids & nc.canonical_dev_identities(s.backing_store))
                    ]
                    if not other_luns:
                        del_tgt = nc.run_capture(
                            [
                                "tgtadm",
                                "--lld",
                                "iscsi",
                                "--op",
                                "delete",
                                "--mode",
                                "target",
                                "--tid",
                                str(tid),
                            ],
                            timeout=30,
                        )
                        if del_tgt.returncode == 0:
                            iqn_name = next((s.target_iqn for s in matched if s.tid == tid), f"tid={tid}")
                            removed_targets.append(f"tgt:{iqn_name}")
    finally:
        if disconnect_cm is not None:
            disconnect_cm.__exit__(None, None, None)

    return {
        "removed_backstores": removed_backstores,
        "removed_targets": removed_targets,
    }


def _migrate_single_lio_target_iqn(
    rtslib_mod: Any,
    old_target: Any,
    new_iqn: str,
    *,
    filter_storage_objects: set[tuple[str, str]] | None = None,
    tpg_enable_override: Mapping[int, bool] | None = None,
) -> None:
    """
    Recreate `old_target` under `new_iqn`, preserving TPG tags, portals, attributes,
    parameters, CHAP settings, live `storage_object`s (and their exact WWNs!), NodeACLs,
    and MappedLUNs, with rollback if an error occurs mid-migration.
    """
    fabric_name = str(getattr(getattr(old_target, "fabric_module", None), "name", "iscsi") or "iscsi")
    fabric = rtslib_mod.FabricModule(fabric_name)
    new_target = _call_with_supported_kwargs(rtslib_mod.Target, fabric, wwn=new_iqn)

    moved_old_luns: list[tuple[Any, Any, int, list[LioMappedLunSpec]]] = []
    other_luns_remain = False

    try:
        for old_tpg in list(getattr(old_target, "tpgs", [])):
            tag = int(getattr(old_tpg, "tag", 1))
            old_tpg_dump = old_tpg.dump() if hasattr(old_tpg, "dump") else {}
            if tpg_enable_override is not None and tag in tpg_enable_override:
                was_enabled = bool(tpg_enable_override[tag])
            else:
                was_enabled = bool(
                    getattr(
                        old_tpg,
                        "enable",
                        old_tpg_dump.get("enable", True) if isinstance(old_tpg_dump, Mapping) else True,
                    )
                )

            all_old_luns = list(getattr(old_tpg, "luns", []))
            luns_to_move: list[Any] = []
            for lun in all_old_luns:
                so = getattr(lun, "storage_object", None)
                if so is None:
                    continue
                so_key = (str(getattr(so, "plugin", "")), str(getattr(so, "name", "")))
                if filter_storage_objects is None or so_key in filter_storage_objects:
                    luns_to_move.append(lun)
                else:
                    other_luns_remain = True

            if filter_storage_objects is not None and not luns_to_move and all_old_luns:
                continue

            new_tpg = _call_with_supported_kwargs(rtslib_mod.TPG, new_target, tag=tag)
            _copy_tpg_settings(old_tpg, new_tpg, rtslib_mod)

            old_acls = list(getattr(old_tpg, "node_acls", []))
            new_acls_by_wwn: dict[str, Any] = {}
            for old_acl in old_acls:
                acl_wwn = str(getattr(old_acl, "node_wwn", ""))
                if not acl_wwn:
                    continue
                new_acl = _call_with_supported_kwargs(rtslib_mod.NodeACL, new_tpg, acl_wwn)
                for chap_attr in (
                    "chap_userid",
                    "chap_password",
                    "chap_mutual_userid",
                    "chap_mutual_password",
                ):
                    cval = getattr(old_acl, chap_attr, None)
                    if cval:
                        try:
                            setattr(new_acl, chap_attr, cval)
                        except Exception:
                            pass
                new_acls_by_wwn[acl_wwn] = new_acl

            for old_lun in luns_to_move:
                lun_idx = int(old_lun.lun)
                so = old_lun.storage_object
                mapped_specs: list[LioMappedLunSpec] = []
                for old_acl in old_acls:
                    acl_wwn = str(getattr(old_acl, "node_wwn", ""))
                    for ml in list(getattr(old_acl, "mapped_luns", [])):
                        if _extract_mapped_tpg_lun_index(ml) == lun_idx:
                            mapped_specs.append(
                                LioMappedLunSpec(
                                    initiator_wwn=acl_wwn,
                                    mapped_lun=int(ml.mapped_lun),
                                    write_protect=bool(getattr(ml, "write_protect", False)),
                                )
                            )

                old_lun.delete()
                moved_old_luns.append((old_tpg, so, lun_idx, mapped_specs))

                rtslib_mod.LUN(new_tpg, storage_object=so, lun=lun_idx)

                # Reconcile NodeACL MappedLUNs on new_tpg
                wanted_by_wwn: dict[str, dict[int, LioMappedLunSpec]] = {}
                for ml_spec in mapped_specs:
                    wanted_by_wwn.setdefault(ml_spec.initiator_wwn, {})[ml_spec.mapped_lun] = ml_spec

                for acl_wwn, new_acl in new_acls_by_wwn.items():
                    wanted_for_acl = wanted_by_wwn.get(acl_wwn, {})
                    for ml in list(getattr(new_acl, "mapped_luns", [])):
                        if _extract_mapped_tpg_lun_index(ml) != lun_idx:
                            continue
                        if int(ml.mapped_lun) not in wanted_for_acl and hasattr(ml, "delete"):
                            ml.delete()
                    for mapped_idx, ml_spec in wanted_for_acl.items():
                        existing_ml = next(
                            (
                                ml
                                for ml in list(getattr(new_acl, "mapped_luns", []))
                                if int(ml.mapped_lun) == mapped_idx
                                and _extract_mapped_tpg_lun_index(ml) == lun_idx
                            ),
                            None,
                        )
                        if existing_ml is not None:
                            try:
                                existing_ml.write_protect = ml_spec.write_protect
                            except Exception:
                                pass
                        else:
                            _call_with_supported_kwargs(
                                rtslib_mod.MappedLUN,
                                new_acl,
                                mapped_lun=ml_spec.mapped_lun,
                                tpg_lun=lun_idx,
                                write_protect=ml_spec.write_protect,
                            )

            _set_tpg_enable(new_tpg, was_enabled)
    except BaseException:
        # Roll back: delete new_target first, then re-attach any moved LUNs onto old_tpg
        if hasattr(new_target, "delete"):
            try:
                new_target.delete()
            except Exception:
                pass
        for old_tpg, so, lun_idx, mapped_specs in moved_old_luns:
            try:
                rtslib_mod.LUN(old_tpg, storage_object=so, lun=lun_idx)
                for old_acl in list(getattr(old_tpg, "node_acls", [])):
                    acl_wwn = str(getattr(old_acl, "node_wwn", ""))
                    for ml_spec in mapped_specs:
                        if ml_spec.initiator_wwn == acl_wwn:
                            has_ml = any(
                                int(ml.mapped_lun) == ml_spec.mapped_lun
                                and _extract_mapped_tpg_lun_index(ml) == lun_idx
                                for ml in list(getattr(old_acl, "mapped_luns", []))
                            )
                            if not has_ml:
                                _call_with_supported_kwargs(
                                    rtslib_mod.MappedLUN,
                                    old_acl,
                                    mapped_lun=ml_spec.mapped_lun,
                                    tpg_lun=lun_idx,
                                    write_protect=ml_spec.write_protect,
                                )
            except Exception:
                pass
        raise

    if not other_luns_remain and hasattr(old_target, "delete"):
        old_target.delete()


def change_lv_target_iqn(
    vg: str,
    lv_name: str,
    new_iqn: str,
    logger: nc.RunLogger,
    *,
    old_iqn: str = "",
    disconnect_clients: bool = False,
    backup_file: Path | None = None,
    rtslib_mod: Any | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    backend: str | None = None,
    storage_backend: str | None = None,
) -> dict[str, Any]:
    """
    Change the serving iSCSI target IQN for `<vg>/<lv_name>` (clone or master).

    Preserves exact backstore WWNs, TPG portals/attributes/parameters/CHAP, and
    NodeACL MappedLUNs across LIO (and `tgt` fallback), and updates `backup_file`
    (`master_lio_backup.json`) if present or when master is currently unexposed.
    """
    eff_backend = backend if backend is not None else storage_backend
    norm_new_iqn = validate_iscsi_iqn(new_iqn, "New target IQN")
    norm_old_iqn = validate_iscsi_iqn(old_iqn, "Current target IQN") if (old_iqn or "").strip() else ""

    effective_rtslib = rtslib_mod if rtslib_mod is not None else _import_rtslib()

    # 1. Check live LIO exports (or unexposed master shell target + backup_file)
    if effective_rtslib is not None and (rtslib_mod is not None or configfs_root.is_dir()):
        backups, active_reasons = collect_lio_backups_for_lv(
            vg, lv_name, effective_rtslib, configfs_root=configfs_root, backend=eff_backend
        )
        root = effective_rtslib.RTSRoot()
        targets_by_wwn = {str(getattr(t, "wwn", "")).lower(): t for t in list(root.targets)}

        if backups:
            attached_iqns: list[str] = []
            so_keys: set[tuple[str, str]] = set()
            for _so, _luns, spec in backups:
                so_keys.add((spec.plugin, spec.name))
                for lun_spec in spec.luns:
                    w = lun_spec.target_wwn.lower()
                    if w not in attached_iqns:
                        attached_iqns.append(w)

            if not attached_iqns:
                raise ValueError(
                    f"{vg}/{lv_name} has an LIO backstore but is not attached to any iSCSI target."
                )

            if norm_old_iqn:
                if norm_old_iqn not in attached_iqns:
                    raise ValueError(
                        f"Target {norm_old_iqn!r} is not attached to {vg}/{lv_name} "
                        f"(attached: {', '.join(attached_iqns)})."
                    )
                chosen_old_iqn = norm_old_iqn
            elif len(attached_iqns) == 1:
                chosen_old_iqn = attached_iqns[0]
            else:
                raise ValueError(
                    f"{vg}/{lv_name} is attached to multiple targets ({', '.join(attached_iqns)}); "
                    "specify --old-iqn to select which target to rename."
                )

            if chosen_old_iqn == norm_new_iqn:
                return {
                    "changed": False,
                    "backend": "lio",
                    "vg": vg,
                    "lv": lv_name,
                    "old_iqn": chosen_old_iqn,
                    "new_iqn": norm_new_iqn,
                    "detail": f"Target for {vg}/{lv_name} already uses IQN {norm_new_iqn}.",
                }

            if norm_new_iqn in targets_by_wwn:
                raise ValueError(f"Target IQN {norm_new_iqn!r} already exists in LIO.")

            # Filter active sessions to the chosen target
            chosen_active = [
                r for r in active_reasons if r.lower().startswith(f"{chosen_old_iqn}/")
            ]
            if chosen_active and not disconnect_clients:
                raise nc.SafetyAbortError(
                    f"{vg}/{lv_name} has active iSCSI session(s) on {chosen_old_iqn}: "
                    f"{'; '.join(chosen_active)}. Disconnect clients first."
                )

            old_target_obj = targets_by_wwn.get(chosen_old_iqn)
            if old_target_obj is None:
                raise RuntimeError(f"LIO target {chosen_old_iqn!r} not found in RTSRoot.")

            original_tpg_enabled: dict[int, bool] = {}
            for old_tpg in list(getattr(old_target_obj, "tpgs", [])):
                try:
                    tag = int(getattr(old_tpg, "tag", 1))
                except (TypeError, ValueError):
                    continue
                dump = old_tpg.dump() if hasattr(old_tpg, "dump") else {}
                original_tpg_enabled[tag] = bool(
                    getattr(
                        old_tpg,
                        "enable",
                        dump.get("enable", True) if isinstance(dump, Mapping) else True,
                    )
                )

            disconnect_cm: Any = (
                CloneClientDisconnect(
                    vg,
                    lv_name,
                    logger,
                    rtslib_mod=effective_rtslib,
                    configfs_root=configfs_root,
                    storage_backend=eff_backend,
                )
                if (chosen_active and disconnect_clients)
                else None
            )
            if disconnect_cm is not None:
                disconnect_cm.__enter__()
            try:
                _migrate_single_lio_target_iqn(
                    effective_rtslib,
                    old_target_obj,
                    norm_new_iqn,
                    filter_storage_objects=so_keys,
                    tpg_enable_override=original_tpg_enabled,
                )
                if disconnect_cm is not None:
                    disconnect_cm._lio_enable_paths = [
                        p for p in disconnect_cm._lio_enable_paths if p.exists()
                    ]
                effective_rtslib.RTSRoot().save_to_file()
            finally:
                if disconnect_cm is not None:
                    disconnect_cm.__exit__(None, None, None)

            # Keep saved backup file (if any) synchronized
            if backup_file is not None and backup_file.is_file():
                try:
                    saved = load_lio_backup_file(backup_file, expected_vg=vg, expected_lv=lv_name)
                    updated_any = False
                    for s in saved:
                        for ls in s.luns:
                            if ls.target_wwn.lower() == chosen_old_iqn:
                                ls.target_wwn = norm_new_iqn
                                updated_any = True
                    if updated_any:
                        save_lio_backup_file(backup_file, vg, lv_name, saved)
                except Exception:
                    pass

            logger.log(
                f"[ISCSI] Changed LIO target IQN for {vg}/{lv_name}: {chosen_old_iqn} -> {norm_new_iqn}."
            )
            return {
                "changed": True,
                "backend": "lio",
                "vg": vg,
                "lv": lv_name,
                "old_iqn": chosen_old_iqn,
                "new_iqn": norm_new_iqn,
                "detail": f"Changed LIO target IQN for {vg}/{lv_name} from {chosen_old_iqn} to {norm_new_iqn}.",
            }

        # Unexposed volume with saved LIO backup (e.g. unexposed lv_game_master)
        if backup_file is not None and backup_file.is_file():
            saved = load_lio_backup_file(backup_file, expected_vg=vg, expected_lv=lv_name)
            saved_iqns: list[str] = []
            for s in saved:
                for ls in s.luns:
                    w = ls.target_wwn.lower()
                    if w not in saved_iqns:
                        saved_iqns.append(w)
            if saved_iqns:
                chosen_old_iqn = norm_old_iqn or (saved_iqns[0] if len(saved_iqns) == 1 else "")
                if not chosen_old_iqn or chosen_old_iqn not in saved_iqns:
                    raise ValueError(
                        f"Saved backup for {vg}/{lv_name} references {', '.join(saved_iqns)}; "
                        "specify a matching --old-iqn."
                    )
                if chosen_old_iqn == norm_new_iqn:
                    return {
                        "changed": False,
                        "backend": "lio-backup",
                        "vg": vg,
                        "lv": lv_name,
                        "old_iqn": chosen_old_iqn,
                        "new_iqn": norm_new_iqn,
                        "detail": f"Saved LIO target for {vg}/{lv_name} already uses IQN {norm_new_iqn}.",
                    }
                if norm_new_iqn in targets_by_wwn:
                    raise ValueError(f"Target IQN {norm_new_iqn!r} already exists in LIO.")

                shell_target = targets_by_wwn.get(chosen_old_iqn)
                if shell_target is not None:
                    _migrate_single_lio_target_iqn(
                        effective_rtslib,
                        shell_target,
                        norm_new_iqn,
                        filter_storage_objects=None,
                    )
                    effective_rtslib.RTSRoot().save_to_file()

                for s in saved:
                    for ls in s.luns:
                        if ls.target_wwn.lower() == chosen_old_iqn:
                            ls.target_wwn = norm_new_iqn
                save_lio_backup_file(backup_file, vg, lv_name, saved)
                logger.log(
                    f"[ISCSI] Updated saved LIO backup IQN for {vg}/{lv_name}: {chosen_old_iqn} -> {norm_new_iqn}."
                )
                return {
                    "changed": True,
                    "backend": "lio-backup",
                    "vg": vg,
                    "lv": lv_name,
                    "old_iqn": chosen_old_iqn,
                    "new_iqn": norm_new_iqn,
                    "detail": f"Updated saved LIO target IQN for {vg}/{lv_name} from {chosen_old_iqn} to {norm_new_iqn}.",
                }

    # 2. Fallback: tgt (`tgtadm`)
    if shutil.which("tgtadm"):
        res = nc.run_capture(
            ["tgtadm", "--lld", "iscsi", "--op", "show", "--mode", "target"],
            timeout=30,
        )
        if res.returncode == 0:
            all_luns = parse_tgtadm_targets(res.stdout)
            target_ids = _clone_dev_identities(vg, lv_name, backend=eff_backend)
            matched = [
                spec
                for spec in all_luns
                if target_ids & nc.canonical_dev_identities(spec.backing_store)
            ]
            if matched:
                if any(s.target_iqn.lower() == norm_new_iqn for s in all_luns):
                    chosen = matched[0]
                    if chosen.target_iqn.lower() == norm_new_iqn:
                        return {
                            "changed": False,
                            "backend": "tgt",
                            "vg": vg,
                            "lv": lv_name,
                            "old_iqn": chosen.target_iqn,
                            "new_iqn": norm_new_iqn,
                            "detail": f"Target for {vg}/{lv_name} already uses IQN {norm_new_iqn}.",
                        }
                    raise ValueError(f"Target IQN {norm_new_iqn!r} already exists in tgt.")

                spec = matched[0]
                if norm_old_iqn and spec.target_iqn.lower() != norm_old_iqn:
                    raise ValueError(
                        f"Target {norm_old_iqn!r} does not match {spec.target_iqn!r} for {vg}/{lv_name}."
                    )
                if spec.active_sessions and not disconnect_clients:
                    raise nc.SafetyAbortError(
                        f"{vg}/{lv_name} has active tgt session(s) on {spec.target_iqn}. Disconnect clients first."
                    )

                tid_luns = [s for s in all_luns if s.tid == spec.tid]
                with (
                    CloneClientDisconnect(vg, lv_name, logger, storage_backend=eff_backend)
                    if (spec.active_sessions and disconnect_clients)
                    else _NullContext()
                ):
                    del_tgt = nc.run_capture(
                        [
                            "tgtadm",
                            "--lld",
                            "iscsi",
                            "--op",
                            "delete",
                            "--mode",
                            "target",
                            "--tid",
                            str(spec.tid),
                        ],
                        timeout=30,
                    )
                    if del_tgt.returncode != 0:
                        raise RuntimeError(
                            f"tgtadm delete target tid={spec.tid} failed: {(del_tgt.stderr or del_tgt.stdout).strip()}"
                        )
                    try:
                        new_tgt = nc.run_capture(
                            [
                                "tgtadm",
                                "--lld",
                                "iscsi",
                                "--op",
                                "new",
                                "--mode",
                                "target",
                                "--tid",
                                str(spec.tid),
                                "-T",
                                norm_new_iqn,
                            ],
                            timeout=30,
                        )
                        if new_tgt.returncode != 0:
                            raise RuntimeError(
                                f"tgtadm create target {norm_new_iqn} failed: {(new_tgt.stderr or new_tgt.stdout).strip()}"
                            )
                        for lun_spec in tid_luns:
                            if target_ids & nc.canonical_dev_identities(lun_spec.backing_store):
                                backing_dev = normalize_clone_backing_dev(
                                    lun_spec.backing_store, vg, lv_name, backend=eff_backend
                                )
                            else:
                                backing_dev = lun_spec.backing_store
                            add_lun = nc.run_capture(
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
                                    str(lun_spec.lun),
                                    "--backing-store",
                                    backing_dev,
                                ],
                                timeout=30,
                            )
                            if add_lun.returncode != 0:
                                raise RuntimeError(
                                    f"tgtadm add LUN tid={spec.tid} lun={lun_spec.lun} failed: "
                                    f"{(add_lun.stderr or add_lun.stdout).strip()}"
                                )
                            params: list[str] = []
                            if lun_spec.scsi_id:
                                params.append(f"scsi_id={lun_spec.scsi_id}")
                            if lun_spec.scsi_sn:
                                params.append(f"scsi_sn={lun_spec.scsi_sn}")
                            if params:
                                upd_lun = nc.run_capture(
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
                                        str(lun_spec.lun),
                                        "--params",
                                        ",".join(params),
                                    ],
                                    timeout=30,
                                )
                                if upd_lun.returncode != 0:
                                    logger.log(
                                        f"[WARN] tgtadm update LUN tid={spec.tid} lun={lun_spec.lun} "
                                        f"failed: {(upd_lun.stderr or upd_lun.stdout).strip()}"
                                    )
                        bind_res = nc.run_capture(
                            [
                                "tgtadm",
                                "--lld",
                                "iscsi",
                                "--op",
                                "bind",
                                "--mode",
                                "target",
                                "--tid",
                                str(spec.tid),
                                "-I",
                                "ALL",
                            ],
                            timeout=30,
                        )
                        if bind_res.returncode != 0:
                            raise RuntimeError(
                                f"tgtadm bind target tid={spec.tid} failed: {(bind_res.stderr or bind_res.stdout).strip()}"
                            )
                    except BaseException:
                        nc.run_capture(
                            [
                                "tgtadm",
                                "--lld",
                                "iscsi",
                                "--op",
                                "delete",
                                "--mode",
                                "target",
                                "--tid",
                                str(spec.tid),
                            ],
                            timeout=30,
                        )
                        nc.run_capture(
                            [
                                "tgtadm",
                                "--lld",
                                "iscsi",
                                "--op",
                                "new",
                                "--mode",
                                "target",
                                "--tid",
                                str(spec.tid),
                                "-T",
                                spec.target_iqn,
                            ],
                            timeout=30,
                        )
                        for lun_spec in tid_luns:
                            if target_ids & nc.canonical_dev_identities(lun_spec.backing_store):
                                rb_dev = normalize_clone_backing_dev(
                                    lun_spec.backing_store, vg, lv_name, backend=eff_backend
                                )
                            else:
                                rb_dev = lun_spec.backing_store
                            nc.run_capture(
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
                                    str(lun_spec.lun),
                                    "--backing-store",
                                    rb_dev,
                                ],
                                timeout=30,
                            )
                            rb_params: list[str] = []
                            if lun_spec.scsi_id:
                                rb_params.append(f"scsi_id={lun_spec.scsi_id}")
                            if lun_spec.scsi_sn:
                                rb_params.append(f"scsi_sn={lun_spec.scsi_sn}")
                            if rb_params:
                                nc.run_capture(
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
                                        str(lun_spec.lun),
                                        "--params",
                                        ",".join(rb_params),
                                    ],
                                    timeout=30,
                                )
                        nc.run_capture(
                            [
                                "tgtadm",
                                "--lld",
                                "iscsi",
                                "--op",
                                "bind",
                                "--mode",
                                "target",
                                "--tid",
                                str(spec.tid),
                                "-I",
                                "ALL",
                            ],
                            timeout=30,
                        )
                        raise
                return {
                    "changed": True,
                    "backend": "tgt",
                    "vg": vg,
                    "lv": lv_name,
                    "old_iqn": spec.target_iqn,
                    "new_iqn": norm_new_iqn,
                    "detail": f"Changed tgt target IQN for {vg}/{lv_name} from {spec.target_iqn} to {norm_new_iqn}.",
                }

    raise ValueError(
        f"No iSCSI target found for {vg}/{lv_name}. Expose or provision an iSCSI target first."
    )


class _NullContext:
    def __enter__(self) -> _NullContext:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        return None


# ---------------------------------------------------------------------------
# Reboot Auto-Serve Persistence (LIO + LVM / OpenZFS / mdadm)
# ---------------------------------------------------------------------------


def _default_clone_state_dir() -> Path:
    override = nc.resolve_env_value("NAS_CLONE_STATE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path("/var/lib/nas-game-updater")


def _boot_autostart_state_path(state_dir: Path | None = None) -> Path:
    base = Path(state_dir) if state_dir is not None else _default_clone_state_dir()
    return base / BOOT_AUTOSTART_STATE_FILENAME


def read_boot_autostart_state(state_dir: Path | None = None) -> dict[str, Any]:
    """Read persisted explicit reboot auto-serve preference (`user_disabled`)."""
    path = _boot_autostart_state_path(state_dir)
    default: dict[str, Any] = {
        "version": 1,
        "user_disabled": False,
        "updated_at": None,
    }
    if path.is_symlink() or not path.is_file():
        return default
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return default
    if not isinstance(raw, Mapping):
        return default
    return {
        "version": 1,
        "user_disabled": bool(raw.get("user_disabled", False)),
        "updated_at": raw.get("updated_at"),
    }


def is_boot_autostart_user_disabled(state_dir: Path | None = None) -> bool:
    """Return True only when the user explicitly unchecked reboot auto-serve."""
    return bool(read_boot_autostart_state(state_dir).get("user_disabled", False))


def _write_boot_autostart_state(
    state_dir: Path | None,
    *,
    user_disabled: bool,
) -> Path:
    path = _boot_autostart_state_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "user_disabled": bool(user_disabled),
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, indent=2)
            fp.write("\n")
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


def _atomic_write_text_file(path: Path, content: str, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlinked file: {path}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(content)
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _effective_unit_search_dirs(
    systemd_dir: Path,
    unit_search_dirs: Sequence[Path] | None = None,
) -> tuple[Path, ...]:
    if unit_search_dirs is not None:
        return tuple(Path(d) for d in unit_search_dirs)
    if systemd_dir == DEFAULT_SYSTEMD_DIR:
        return (
            DEFAULT_SYSTEMD_DIR,
            Path("/lib/systemd/system"),
            Path("/usr/lib/systemd/system"),
        )
    return (systemd_dir,)


def _find_systemd_unit_path(
    unit_name: str,
    search_dirs: Sequence[Path],
) -> Path | None:
    for d in search_dirs:
        cand = Path(d) / unit_name
        if cand.is_file() and not cand.is_symlink():
            return cand
        if cand.is_symlink():
            try:
                if cand.resolve().is_file():
                    return cand
            except OSError:
                pass
    return None


def resolve_lio_systemd_unit(
    systemd_dir: Path = DEFAULT_SYSTEMD_DIR,
    unit_search_dirs: Sequence[Path] | None = None,
) -> str:
    """Return the host's LIO restore systemd service unit name, or '' if absent."""
    search_dirs = _effective_unit_search_dirs(systemd_dir, unit_search_dirs)
    for unit_name in LIO_SYSTEMD_UNIT_CANDIDATES:
        if _find_systemd_unit_path(unit_name, search_dirs) is not None:
            return unit_name
    return ""


def _resolve_lio_saveconfig_path(
    rtslib_mod: Any | None = None,
    saveconfig_path: Path | None = None,
) -> Path:
    if saveconfig_path is not None:
        return Path(saveconfig_path)
    if rtslib_mod is not None:
        for obj in (getattr(rtslib_mod, "root", None), rtslib_mod):
            raw = getattr(obj, "default_save_file", None)
            if raw:
                return Path(str(raw))
    for cand in (
        Path("/etc/rtslib-fb-target/saveconfig.json"),
        Path("/etc/target/saveconfig.json"),
    ):
        if cand.is_file():
            return cand
    if Path("/etc/target").is_dir() and not Path("/etc/rtslib-fb-target").is_dir():
        return Path("/etc/target/saveconfig.json")
    return Path("/etc/rtslib-fb-target/saveconfig.json")


def _read_saveconfig_targets(saveconfig_path: Path) -> tuple[bool, set[str], set[str]]:
    """Return `(valid_file_exists, target_wwns_lower, storage_object_names)`."""
    if not saveconfig_path.is_file():
        return False, set(), set()
    try:
        data = json.loads(saveconfig_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return False, set(), set()
    if not isinstance(data, Mapping):
        return False, set(), set()
    targets: set[str] = set()
    for t in data.get("targets") or ():
        if isinstance(t, Mapping):
            wwn = str(t.get("wwn") or "").strip().lower()
            if wwn:
                targets.add(wwn)
    backstores: set[str] = set()
    for so in data.get("storage_objects") or ():
        if isinstance(so, Mapping):
            name = str(so.get("name") or "").strip()
            if name:
                backstores.add(name)
    return True, targets, backstores


def _is_unit_enabled_in_dir(unit_name: str, systemd_dir: Path) -> str:
    """Inspect `.wants` symlinks under an isolated test `systemd_dir`."""
    for target_name in (
        "multi-user.target.wants",
        "default.target.wants",
        "zfs.target.wants",
        "local-fs.target.wants",
        "sysinit.target.wants",
        "basic.target.wants",
    ):
        cand = systemd_dir / target_name / unit_name
        if cand.exists() or cand.is_symlink():
            return "enabled"
    return "disabled"


def _set_unit_enabled_in_dir(
    unit_name: str,
    systemd_dir: Path,
    search_dirs: Sequence[Path],
    *,
    enabled: bool,
) -> None:
    wants_dir = systemd_dir / "multi-user.target.wants"
    link_path = wants_dir / unit_name
    if enabled:
        unit_file = _find_systemd_unit_path(unit_name, search_dirs)
        if unit_file is not None:
            wants_dir.mkdir(parents=True, exist_ok=True)
            if not (link_path.exists() or link_path.is_symlink()):
                link_path.symlink_to(unit_file)
    else:
        for d in systemd_dir.glob("*.wants"):
            cand = d / unit_name
            if cand.exists() or cand.is_symlink():
                cand.unlink(missing_ok=True)


def _query_systemd_unit_state(
    unit_name: str,
    *,
    systemd_dir: Path,
    search_dirs: Sequence[Path],
    use_systemctl: bool | None = None,
) -> tuple[bool, str, bool]:
    """Return `(installed, unit_file_state, is_active)` for `unit_name`."""
    unit_path = _find_systemd_unit_path(unit_name, search_dirs)
    installed = unit_path is not None
    if not installed and systemd_dir == DEFAULT_SYSTEMD_DIR and shutil.which("systemctl"):
        res_cat = nc.run_capture(["systemctl", "cat", unit_name], timeout=10)
        installed = res_cat.returncode == 0
    if not installed:
        return False, "not-found", False

    eff_systemctl = (
        bool(use_systemctl)
        if use_systemctl is not None
        else (systemd_dir == DEFAULT_SYSTEMD_DIR and bool(shutil.which("systemctl")))
    )
    if eff_systemctl:
        en_res = nc.run_capture(["systemctl", "is-enabled", unit_name], timeout=10)
        state = (en_res.stdout or en_res.stderr or "").strip().splitlines()
        unit_state = state[-1].strip().lower() if state else ("enabled" if en_res.returncode == 0 else "disabled")
        act_res = nc.run_capture(["systemctl", "is-active", unit_name], timeout=10)
        is_active = act_res.returncode == 0
        return True, unit_state, is_active

    unit_state = _is_unit_enabled_in_dir(unit_name, systemd_dir)
    return True, unit_state, False


def _detect_md_arrays_present(mdstat_path: Path = Path("/proc/mdstat")) -> bool:
    if not mdstat_path.is_file():
        return False
    try:
        text = mdstat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(re.search(r"^md\d+\s*:", text, re.MULTILINE))


def _configfs_has_any_lio_targets(configfs_root: Path = DEFAULT_CONFIGFS_ROOT) -> bool:
    iscsi_dir = configfs_root / "iscsi"
    if not iscsi_dir.is_dir():
        return False
    try:
        with os.scandir(iscsi_dir) as it:
            for entry in it:
                if entry.name.startswith("iqn.") and entry.is_dir():
                    return True
    except OSError:
        return False
    return False


def get_iscsi_boot_persistence_status(
    vg: str,
    clones: Sequence[str],
    *,
    backend: str | None = None,
    storage_backend: str | None = None,
    lv_infos: Mapping[str, nc.LvInfo | None] | None = None,
    clone_statuses: Mapping[str, CloneServingStatus] | None = None,
    systemd_dir: Path = DEFAULT_SYSTEMD_DIR,
    unit_search_dirs: Sequence[Path] | None = None,
    state_dir: Path | None = None,
    saveconfig_path: Path | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    rtslib_mod: Any | None = None,
    zpool_cache_path: Path = Path("/etc/zfs/zpool.cache"),
    mdstat_path: Path = Path("/proc/mdstat"),
    use_systemctl: bool | None = None,
) -> dict[str, Any]:
    """
    Inspect whether all prerequisites for automatically serving iSCSI clones
    on every NAS reboot are configured (for both LVM thin clones and OpenZFS ZVOLs).
    """
    eff_backend = backend if backend is not None else storage_backend
    is_zfs = _is_zfs_backend(eff_backend)
    backend_name = "zfs" if is_zfs else "lvm"
    clean_clones = tuple(c for c in clones if c and c.strip() and c.strip().lower() != "none")
    search_dirs = _effective_unit_search_dirs(systemd_dir, unit_search_dirs)

    lio_unit = resolve_lio_systemd_unit(systemd_dir=systemd_dir, unit_search_dirs=search_dirs)
    lio_installed = bool(lio_unit)
    lio_state = "not-found"
    lio_enabled = False
    lio_active = False
    dropin_path = (
        systemd_dir / f"{lio_unit}.d" / LIO_BOOT_DROPIN_FILENAME
        if lio_unit
        else systemd_dir / f"{LIO_SYSTEMD_UNIT_CANDIDATES[0]}.d" / LIO_BOOT_DROPIN_FILENAME
    )
    dropin_installed = False

    if lio_installed:
        lio_installed, lio_state, lio_active = _query_systemd_unit_state(
            lio_unit,
            systemd_dir=systemd_dir,
            search_dirs=search_dirs,
            use_systemctl=use_systemctl,
        )
        lio_enabled = lio_state in {"enabled", "enabled-runtime"}
        if dropin_path.is_file():
            try:
                dropin_text = dropin_path.read_text(encoding="utf-8", errors="replace")
                dropin_installed = (
                    "zfs-volumes.target" in dropin_text
                    and "lvm2-monitor.service" in dropin_text
                )
            except OSError:
                dropin_installed = False

    resolved_saveconfig = _resolve_lio_saveconfig_path(
        rtslib_mod=rtslib_mod, saveconfig_path=saveconfig_path
    )
    saveconfig_exists, saved_targets, saved_backstores = _read_saveconfig_targets(resolved_saveconfig)

    if lv_infos is not None:
        resolved_lv_infos = dict(lv_infos)
    elif clean_clones:
        try:
            resolved_lv_infos = nc.get_lvs_info(vg, clean_clones, backend=backend_name)
        except OSError:
            resolved_lv_infos = {c: None for c in clean_clones}
    else:
        resolved_lv_infos = {}
    resolved_clone_statuses = (
        dict(clone_statuses)
        if clone_statuses is not None
        else (
            get_clone_serving_statuses(
                vg,
                clean_clones,
                rtslib_mod=rtslib_mod,
                configfs_root=configfs_root,
                lv_infos=resolved_lv_infos,
                backend=backend_name,
            )
            if clean_clones
            else {}
        )
    )

    served_lio_iqns: list[str] = []
    missing_from_saveconfig: list[str] = []
    unserved_existing_clones: list[str] = []
    tgt_clones: list[str] = []
    existing_clones: list[str] = []

    for c in clean_clones:
        st = resolved_clone_statuses.get(c)
        lv_info = resolved_lv_infos.get(c)
        lv_exists = bool(st.lv_exists) if st is not None else (lv_info is not None)
        if lv_exists:
            existing_clones.append(c)
        if st is not None and st.backend == "lio" and st.served:
            for t in st.targets:
                iqn = _extract_iqn_from_target_label(str(t))
                if iqn:
                    served_lio_iqns.append(iqn)
                    if saveconfig_exists and iqn.lower() not in saved_targets:
                        missing_from_saveconfig.append(c)
        elif st is not None and st.backend == "tgt" and st.served:
            tgt_clones.append(c)
        elif lv_exists and (st is None or (not st.served and st.serving_known)):
            unserved_existing_clones.append(c)

    if served_lio_iqns:
        saveconfig_ready = saveconfig_exists and not missing_from_saveconfig
    else:
        saveconfig_ready = saveconfig_exists

    issues: list[str] = []
    warnings: list[str] = []

    has_systemctl = bool(
        True
        if use_systemctl is True
        else (
            systemd_dir != DEFAULT_SYSTEMD_DIR
            or (use_systemctl is None and shutil.which("systemctl"))
        )
    )
    supported = bool(lio_installed and has_systemctl)
    if not has_systemctl:
        issues.append("systemd (systemctl) is not available on this host")
    elif not lio_installed:
        issues.append("LIO boot service (rtslib-fb-targetctl.service / target.service) is not installed; install targetcli-fb")
    else:
        if not lio_enabled:
            issues.append(f"{lio_unit} is {lio_state} (not enabled at boot)")
        if not dropin_installed:
            issues.append(f"Storage/network boot-ordering drop-in ({dropin_path.name}) is missing")

    if not saveconfig_exists:
        issues.append(f"LIO saved config ({resolved_saveconfig}) has not been saved yet")
    elif missing_from_saveconfig:
        issues.append(
            "LIO saveconfig.json is missing served clone(s): "
            + ", ".join(dict.fromkeys(missing_from_saveconfig))
        )

    if tgt_clones:
        warnings.append(
            "Clone(s) served via tgt (" + ", ".join(tgt_clones) + ") require static /etc/tgt/conf.d/ entries or migrating to LIO targetcli-fb."
        )
    if unserved_existing_clones:
        warnings.append(
            "Existing clone volume(s) not yet exposed via iSCSI: " + ", ".join(unserved_existing_clones)
        )

    md_arrays_present = _detect_md_arrays_present(mdstat_path)
    lvm_activation_skip_clones: list[str] = []
    lvm_inactive_clones: list[str] = []
    lvm_monitor_enabled: bool | None = None
    zfs_import_enabled: bool | None = None
    zfs_volumes_enabled: bool | None = None
    zfs_mdadm_order_ready: bool | None = None
    zfs_volmode_warnings: list[str] = []

    if is_zfs:
        cache_inst, cache_state, _ = _query_systemd_unit_state(
            "zfs-import-cache.service",
            systemd_dir=systemd_dir,
            search_dirs=search_dirs,
            use_systemctl=use_systemctl,
        )
        scan_inst, scan_state, _ = _query_systemd_unit_state(
            "zfs-import-scan.service",
            systemd_dir=systemd_dir,
            search_dirs=search_dirs,
            use_systemctl=use_systemctl,
        )
        zfs_tgt_inst, zfs_tgt_state, _ = _query_systemd_unit_state(
            "zfs.target",
            systemd_dir=systemd_dir,
            search_dirs=search_dirs,
            use_systemctl=use_systemctl,
        )
        zvols_inst, zvols_state, _ = _query_systemd_unit_state(
            "zfs-volumes.target",
            systemd_dir=systemd_dir,
            search_dirs=search_dirs,
            use_systemctl=use_systemctl,
        )
        if cache_inst or scan_inst:
            zfs_import_enabled = (
                cache_state in {"enabled", "enabled-runtime"}
                or scan_state in {"enabled", "enabled-runtime"}
            )
            if not zfs_import_enabled:
                issues.append("Neither zfs-import-cache.service nor zfs-import-scan.service is enabled")
        if zvols_inst:
            zfs_volumes_enabled = zvols_state in {"enabled", "enabled-runtime", "static", "indirect"}
            if not zfs_volumes_enabled:
                issues.append(f"zfs-volumes.target is {zvols_state}")
        if zfs_tgt_inst and zfs_tgt_state in {"disabled", "masked"}:
            issues.append(f"zfs.target is {zfs_tgt_state}")

        if md_arrays_present:
            md_after_ok = all(
                (systemd_dir / f"{u}.d" / "10-nas-after-mdadm.conf").is_file()
                for u in ("zfs-import-cache.service", "zfs-import-scan.service")
            )
            zfs_mdadm_order_ready = md_after_ok
            if not md_after_ok:
                issues.append("mdadm-before-ZFS import ordering drop-in is missing")

        for c in existing_clones:
            lv_info = resolved_lv_infos.get(c)
            if lv_info is not None and lv_info.volmode == "none":
                zfs_volmode_warnings.append(c)
        if zfs_volmode_warnings:
            issues.append(
                "ZFS clone(s) have volmode=none (no /dev/zvol block node on boot): "
                + ", ".join(zfs_volmode_warnings)
            )

        backend_boot_ready = bool(
            (zfs_import_enabled is not False)
            and (zfs_volumes_enabled is not False)
            and (not zfs_tgt_inst or zfs_tgt_state not in {"disabled", "masked"})
            and (zfs_mdadm_order_ready is not False)
            and not zfs_volmode_warnings
        )
    else:
        mon_inst, mon_state, _ = _query_systemd_unit_state(
            "lvm2-monitor.service",
            systemd_dir=systemd_dir,
            search_dirs=search_dirs,
            use_systemctl=use_systemctl,
        )
        if mon_inst:
            lvm_monitor_enabled = mon_state in {"enabled", "enabled-runtime", "static", "indirect"}
            if not lvm_monitor_enabled:
                issues.append(f"lvm2-monitor.service is {mon_state}")
        for c in existing_clones:
            lv_info = resolved_lv_infos.get(c)
            if lv_info is None:
                continue
            attr = str(lv_info.attr or "")
            if len(attr) >= 10 and attr[9] == "k":
                lvm_activation_skip_clones.append(c)
            if not lv_info.is_active:
                lvm_inactive_clones.append(c)
        if lvm_activation_skip_clones:
            issues.append(
                "LVM clone(s) have activation-skip flag 'k' (run lvchange -kn): "
                + ", ".join(lvm_activation_skip_clones)
            )
        if lvm_inactive_clones:
            issues.append(
                "LVM clone(s) are currently inactive: " + ", ".join(lvm_inactive_clones)
            )
        backend_boot_ready = bool(
            (lvm_monitor_enabled is not False)
            and not lvm_activation_skip_clones
            and not lvm_inactive_clones
        )

    autostart_state = read_boot_autostart_state(state_dir)
    user_disabled = bool(autostart_state.get("user_disabled", False))
    ready = bool(
        supported
        and lio_enabled
        and dropin_installed
        and backend_boot_ready
        and saveconfig_ready
    )

    return {
        "supported": supported,
        "ready": ready,
        "enabled": ready,
        "user_disabled": user_disabled,
        "storage_backend": backend_name,
        "service_unit": lio_unit,
        "service_installed": lio_installed,
        "service_state": lio_state,
        "service_enabled": lio_enabled,
        "service_active": lio_active,
        "dropin_path": str(dropin_path),
        "dropin_installed": dropin_installed,
        "saveconfig_path": str(resolved_saveconfig),
        "saveconfig_exists": saveconfig_exists,
        "saveconfig_ready": saveconfig_ready,
        "saved_targets_count": len(saved_targets),
        "saved_backstores_count": len(saved_backstores),
        "missing_from_saveconfig": list(dict.fromkeys(missing_from_saveconfig)),
        "unserved_existing_clones": unserved_existing_clones,
        "existing_clones_count": len(existing_clones),
        "backend_boot_ready": backend_boot_ready,
        "lvm_monitor_enabled": lvm_monitor_enabled,
        "lvm_activation_skip_clones": lvm_activation_skip_clones,
        "lvm_inactive_clones": lvm_inactive_clones,
        "zfs_import_enabled": zfs_import_enabled,
        "zfs_volumes_enabled": zfs_volumes_enabled,
        "zfs_mdadm_order_ready": zfs_mdadm_order_ready,
        "zfs_volmode_warnings": zfs_volmode_warnings,
        "issues": issues,
        "warnings": warnings,
    }


def _enable_systemd_unit(
    unit_name: str,
    *,
    systemd_dir: Path,
    search_dirs: Sequence[Path],
    use_systemctl: bool | None = None,
    commands: list[str],
    dry_run: bool,
    start_now: bool = False,
) -> None:
    eff_systemctl = (
        bool(use_systemctl)
        if use_systemctl is not None
        else (systemd_dir == DEFAULT_SYSTEMD_DIR and bool(shutil.which("systemctl")))
    )
    cmd = ["systemctl", "enable", *(("--now",) if start_now else ()), unit_name]
    commands.append(" ".join(shlex.quote(p) for p in cmd))
    if dry_run:
        return
    if eff_systemctl:
        res = nc.run_capture(cmd, timeout=30)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            raise RuntimeError(f"{' '.join(cmd)} failed: {detail}")
    else:
        _set_unit_enabled_in_dir(unit_name, systemd_dir, search_dirs, enabled=True)


def ensure_iscsi_boot_persistence(
    vg: str,
    clones: Sequence[str],
    *,
    backend: str | None = None,
    storage_backend: str | None = None,
    systemd_dir: Path = DEFAULT_SYSTEMD_DIR,
    unit_search_dirs: Sequence[Path] | None = None,
    state_dir: Path | None = None,
    saveconfig_path: Path | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    rtslib_mod: Any | None = None,
    zpool_cache_path: Path = Path("/etc/zfs/zpool.cache"),
    mdstat_path: Path = Path("/proc/mdstat"),
    use_systemctl: bool | None = None,
    logger: Any = None,
    dry_run: bool = False,
    clear_user_disabled: bool = True,
    save_lio_config: bool = True,
    best_effort: bool = False,
) -> dict[str, Any]:
    """
    Configure all prerequisites so served iSCSI clones automatically come online
    on every NAS reboot (works for both LVM thin clones and OpenZFS ZVOL clones):
      1. Write systemd ordering drop-in (`10-nas-storage-order.conf`) on
         `rtslib-fb-targetctl.service` / `target.service` waiting for LVM, mdadm,
         OpenZFS (`zfs-import.target`, `zfs-volumes.target`), network, and `udevadm settle`.
      2. Enable the LIO boot service (and start it only if configfs currently has
         no live targets while `saveconfig.json` already defines targets).
      3. LVM: enable `lvm2-monitor.service` (+ `mdmonitor.service` if MD arrays exist)
         and clear activation-skip (`lvchange -kn -ay`) on any existing clone LVs.
      4. OpenZFS: enable `zfs-import-cache.service` / `zfs-import-scan.service`,
         `zfs-volumes.target`, `zfs.target`, and `mdadm`->ZFS import ordering drop-ins.
      5. Save live LIO config (`saveconfig.json`).
    """
    eff_backend = backend if backend is not None else storage_backend
    is_zfs = _is_zfs_backend(eff_backend)
    backend_name = "zfs" if is_zfs else "lvm"
    clean_clones = tuple(c for c in clones if c and c.strip() and c.strip().lower() != "none")
    search_dirs = _effective_unit_search_dirs(systemd_dir, unit_search_dirs)
    commands: list[str] = []

    def _log(msg: str) -> None:
        if logger is not None and hasattr(logger, "log"):
            logger.log(msg)

    lio_unit = resolve_lio_systemd_unit(systemd_dir=systemd_dir, unit_search_dirs=search_dirs)
    if not lio_unit:
        msg = (
            "LIO boot service (rtslib-fb-targetctl.service or target.service) was not found. "
            "Install 'targetcli-fb' (Ubuntu/Debian) or 'targetcli' first."
        )
        if best_effort:
            st = get_iscsi_boot_persistence_status(
                vg,
                clean_clones,
                backend=backend_name,
                systemd_dir=systemd_dir,
                unit_search_dirs=search_dirs,
                state_dir=state_dir,
                saveconfig_path=saveconfig_path,
                configfs_root=configfs_root,
                rtslib_mod=rtslib_mod,
                zpool_cache_path=zpool_cache_path,
                mdstat_path=mdstat_path,
                use_systemctl=use_systemctl,
            )
            return {"ok": False, "dry_run": dry_run, "commands": commands, "detail": msg, **st}
        raise RuntimeError(msg)

    eff_systemctl = (
        bool(use_systemctl)
        if use_systemctl is not None
        else (systemd_dir == DEFAULT_SYSTEMD_DIR and bool(shutil.which("systemctl")))
    )
    dropin_path = systemd_dir / f"{lio_unit}.d" / LIO_BOOT_DROPIN_FILENAME
    commands.append(f"write {shlex.quote(str(dropin_path))}")
    if not dry_run:
        _atomic_write_text_file(dropin_path, LIO_BOOT_DROPIN_CONTENT, mode=0o644)

    commands.append("systemctl daemon-reload")
    if not dry_run and eff_systemctl:
        nc.run_capture(["systemctl", "daemon-reload"], timeout=30)

    resolved_saveconfig = _resolve_lio_saveconfig_path(
        rtslib_mod=rtslib_mod, saveconfig_path=saveconfig_path
    )
    saved_exists, saved_targets, _ = _read_saveconfig_targets(resolved_saveconfig)
    live_targets_exist = _configfs_has_any_lio_targets(configfs_root)
    _, _, lio_already_active = _query_systemd_unit_state(
        lio_unit,
        systemd_dir=systemd_dir,
        search_dirs=search_dirs,
        use_systemctl=use_systemctl,
    )
    should_start_now = bool(
        not lio_already_active and not live_targets_exist and saved_exists and saved_targets
    )
    _enable_systemd_unit(
        lio_unit,
        systemd_dir=systemd_dir,
        search_dirs=search_dirs,
        use_systemctl=use_systemctl,
        commands=commands,
        dry_run=dry_run,
        start_now=should_start_now,
    )

    md_arrays_present = _detect_md_arrays_present(mdstat_path)
    if is_zfs:
        import zfs_backend as zb

        cache_inst, _, _ = _query_systemd_unit_state(
            "zfs-import-cache.service",
            systemd_dir=systemd_dir,
            search_dirs=search_dirs,
            use_systemctl=use_systemctl,
        )
        scan_inst, _, _ = _query_systemd_unit_state(
            "zfs-import-scan.service",
            systemd_dir=systemd_dir,
            search_dirs=search_dirs,
            use_systemctl=use_systemctl,
        )
        use_cache = cache_inst and (zpool_cache_path.is_file() or not scan_inst)
        if use_cache:
            _enable_systemd_unit(
                "zfs-import-cache.service",
                systemd_dir=systemd_dir,
                search_dirs=search_dirs,
                use_systemctl=use_systemctl,
                commands=commands,
                dry_run=dry_run,
            )
        elif scan_inst:
            _enable_systemd_unit(
                "zfs-import-scan.service",
                systemd_dir=systemd_dir,
                search_dirs=search_dirs,
                use_systemctl=use_systemctl,
                commands=commands,
                dry_run=dry_run,
            )

        for z_unit in ("zfs-volumes.target", "zfs.target", "zfs-volume-wait.service"):
            z_inst, z_state, _ = _query_systemd_unit_state(
                z_unit,
                systemd_dir=systemd_dir,
                search_dirs=search_dirs,
                use_systemctl=use_systemctl,
            )
            if not z_inst:
                continue
            if z_state == "masked":
                commands.append(f"systemctl unmask {shlex.quote(z_unit)}")
                if not dry_run and eff_systemctl:
                    nc.run_capture(["systemctl", "unmask", z_unit], timeout=20)
            if z_state in {"disabled", "masked"}:
                _enable_systemd_unit(
                    z_unit,
                    systemd_dir=systemd_dir,
                    search_dirs=search_dirs,
                    use_systemctl=use_systemctl,
                    commands=commands,
                    dry_run=dry_run,
                )

        if md_arrays_present or cache_inst or scan_inst:
            md_order_res = zb.ensure_mdadm_zfs_boot_ordering(
                systemd_dir=systemd_dir,
                dry_run=dry_run,
            )
            commands.extend(md_order_res.get("commands") or [])
    else:
        mon_inst, mon_state, _ = _query_systemd_unit_state(
            "lvm2-monitor.service",
            systemd_dir=systemd_dir,
            search_dirs=search_dirs,
            use_systemctl=use_systemctl,
        )
        if mon_inst and mon_state in {"disabled", "masked"}:
            if mon_state == "masked" and not dry_run and eff_systemctl:
                nc.run_capture(["systemctl", "unmask", "lvm2-monitor.service"], timeout=20)
            _enable_systemd_unit(
                "lvm2-monitor.service",
                systemd_dir=systemd_dir,
                search_dirs=search_dirs,
                use_systemctl=use_systemctl,
                commands=commands,
                dry_run=dry_run,
            )

        if md_arrays_present:
            md_inst, md_state, _ = _query_systemd_unit_state(
                "mdmonitor.service",
                systemd_dir=systemd_dir,
                search_dirs=search_dirs,
                use_systemctl=use_systemctl,
            )
            if md_inst and md_state in {"disabled", "masked"}:
                _enable_systemd_unit(
                    "mdmonitor.service",
                    systemd_dir=systemd_dir,
                    search_dirs=search_dirs,
                    use_systemctl=use_systemctl,
                    commands=commands,
                    dry_run=dry_run,
                )

        if clean_clones:
            try:
                lv_map = nc.get_lvs_info(vg, clean_clones, backend="lvm")
            except OSError:
                lv_map = {}
            for c in clean_clones:
                lv_info = lv_map.get(c)
                if lv_info is None:
                    continue
                attr = str(lv_info.attr or "")
                has_skip = len(attr) >= 10 and attr[9] == "k"
                if has_skip or not lv_info.is_active:
                    lv_spec = f"{vg}/{c}"
                    lv_cmd = ["lvchange", "-kn", "-ay", lv_spec]
                    commands.append(" ".join(shlex.quote(p) for p in lv_cmd))
                    if not dry_run:
                        lv_res = nc.run_capture(lv_cmd, timeout=30)
                        if lv_res.returncode != 0:
                            detail = (lv_res.stderr or lv_res.stdout or f"exit {lv_res.returncode}").strip()
                            raise RuntimeError(f"lvchange -kn -ay {lv_spec} failed: {detail}")
                        _log(f"[BOOT] Cleared activation-skip and activated {lv_spec}.")
            if not dry_run:
                nc.udev_settle()

    if save_lio_config:
        effective_rtslib = rtslib_mod if rtslib_mod is not None else _import_rtslib()
        if effective_rtslib is not None and (rtslib_mod is not None or configfs_root.is_dir()):
            commands.append(f"targetcli saveconfig  # -> {resolved_saveconfig}")
            if not dry_run:
                try:
                    effective_rtslib.RTSRoot().save_to_file()
                except Exception as save_exc:
                    if not best_effort:
                        raise RuntimeError(f"Failed to persist LIO saveconfig.json: {save_exc}") from save_exc
                    _log(f"[WARN] Could not persist LIO saveconfig.json: {save_exc}")
        elif shutil.which("targetcli") and configfs_root.is_dir():
            commands.append("targetcli saveconfig")
            if not dry_run:
                tc_res = nc.run_capture(["targetcli", "saveconfig"], timeout=30)
                if tc_res.returncode != 0 and not best_effort:
                    raise RuntimeError(
                        f"targetcli saveconfig failed: {(tc_res.stderr or tc_res.stdout).strip()}"
                    )

    if clear_user_disabled and not dry_run:
        _write_boot_autostart_state(state_dir, user_disabled=False)

    status = get_iscsi_boot_persistence_status(
        vg,
        clean_clones,
        backend=backend_name,
        systemd_dir=systemd_dir,
        unit_search_dirs=search_dirs,
        state_dir=state_dir,
        saveconfig_path=saveconfig_path,
        configfs_root=configfs_root,
        rtslib_mod=rtslib_mod,
        zpool_cache_path=zpool_cache_path,
        mdstat_path=mdstat_path,
        use_systemctl=use_systemctl,
    )
    _log(
        f"[BOOT] Configured clone iSCSI auto-serve on reboot ({lio_unit}, backend={backend_name}, ready={status['ready']})."
    )
    return {
        "ok": True,
        "dry_run": dry_run,
        "commands": commands,
        "detail": (
            f"{'Dry-run preview: would configure' if dry_run else 'Enabled'} iSCSI clone auto-serve on every reboot "
            f"({lio_unit}, backend={backend_name})."
        ),
        **status,
    }


def disable_iscsi_boot_persistence(
    vg: str,
    clones: Sequence[str],
    *,
    backend: str | None = None,
    storage_backend: str | None = None,
    systemd_dir: Path = DEFAULT_SYSTEMD_DIR,
    unit_search_dirs: Sequence[Path] | None = None,
    state_dir: Path | None = None,
    saveconfig_path: Path | None = None,
    configfs_root: Path = DEFAULT_CONFIGFS_ROOT,
    rtslib_mod: Any | None = None,
    zpool_cache_path: Path = Path("/etc/zfs/zpool.cache"),
    mdstat_path: Path = Path("/proc/mdstat"),
    use_systemctl: bool | None = None,
    logger: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Disable automatic LIO clone serving on reboot without stopping currently active
    iSCSI targets or disconnecting gaming PCs.
    """
    eff_backend = backend if backend is not None else storage_backend
    is_zfs = _is_zfs_backend(eff_backend)
    backend_name = "zfs" if is_zfs else "lvm"
    clean_clones = tuple(c for c in clones if c and c.strip() and c.strip().lower() != "none")
    search_dirs = _effective_unit_search_dirs(systemd_dir, unit_search_dirs)
    commands: list[str] = []

    lio_unit = resolve_lio_systemd_unit(systemd_dir=systemd_dir, unit_search_dirs=search_dirs)
    eff_systemctl = (
        bool(use_systemctl)
        if use_systemctl is not None
        else (systemd_dir == DEFAULT_SYSTEMD_DIR and bool(shutil.which("systemctl")))
    )
    if lio_unit:
        cmd = ["systemctl", "disable", lio_unit]
        commands.append(" ".join(shlex.quote(p) for p in cmd))
        if not dry_run:
            if eff_systemctl:
                res = nc.run_capture(cmd, timeout=30)
                if res.returncode != 0:
                    detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
                    raise RuntimeError(f"systemctl disable {lio_unit} failed: {detail}")
            else:
                _set_unit_enabled_in_dir(lio_unit, systemd_dir, search_dirs, enabled=False)

    if not dry_run:
        _write_boot_autostart_state(state_dir, user_disabled=True)

    status = get_iscsi_boot_persistence_status(
        vg,
        clean_clones,
        backend=backend_name,
        systemd_dir=systemd_dir,
        unit_search_dirs=search_dirs,
        state_dir=state_dir,
        saveconfig_path=saveconfig_path,
        configfs_root=configfs_root,
        rtslib_mod=rtslib_mod,
        zpool_cache_path=zpool_cache_path,
        mdstat_path=mdstat_path,
        use_systemctl=use_systemctl,
    )
    if logger is not None and hasattr(logger, "log"):
        logger.log(
            f"[BOOT] Disabled clone iSCSI auto-serve on reboot ({lio_unit or 'lio'}; live sessions untouched)."
        )
    return {
        "ok": True,
        "dry_run": dry_run,
        "commands": commands,
        "detail": (
            f"{'Dry-run preview: would disable' if dry_run else 'Disabled'} iSCSI clone auto-serve on reboot "
            "(active iSCSI sessions remain untouched)."
        ),
        **status,
    }


# ---------------------------------------------------------------------------
# Standalone CLI
# ---------------------------------------------------------------------------


def _add_common_serving_flags(parser: argparse.ArgumentParser, *, is_subparser: bool = False) -> None:
    def _default(val: Any) -> Any:
        return argparse.SUPPRESS if is_subparser else val

    parser.add_argument(
        "--vg",
        default=_default(nc.resolve_default_vg()),
        help=f"LVM volume group (default: NAS_VG or {nc.DEFAULT_VG})",
    )
    parser.add_argument(
        "--master-lv",
        default=_default(nc.resolve_default_master_lv()),
        help=f"Master thin LV name (default: NAS_MASTER_LV or {nc.DEFAULT_MASTER_LV})",
    )
    parser.add_argument(
        "--clones",
        default=_default(nc.resolve_default_clones_csv()),
        help=f"Comma-separated thin clone LV names (default: NAS_CLONES or {','.join(nc.DEFAULT_CLONES)})",
    )
    parser.add_argument(
        "--mount-dir",
        default=_default(nc.resolve_default_mount_dir()),
        help=f"Linux host mountpoint for master LV (default: NAS_MOUNT_DIR or {nc.DEFAULT_MOUNT_DIR})",
    )
    parser.add_argument(
        "--vm-name",
        default=_default(nc.resolve_default_vm_name()),
        help=f"Incus VM sharing master LV (default: NAS_VM_NAME or {nc.DEFAULT_VM_NAME})",
    )
    parser.add_argument(
        "--run-as",
        default=_default(nc.resolve_default_run_as()),
        help="Non-root user used for Incus queries (default: from .env NAS_RUN_AS_USER / auto-detected)",
    )
    parser.add_argument(
        "--master-lio-backup",
        default=_default(str(DEFAULT_MASTER_LIO_BACKUP_FILE)),
        help=f"Master LIO metadata backup file (default: {DEFAULT_MASTER_LIO_BACKUP_FILE})",
    )
    parser.add_argument(
        "--storage-backend",
        default=_default(nc.resolve_default_storage_backend()),
        choices=nc.SUPPORTED_STORAGE_BACKENDS,
        help="Storage backend: lvm or zfs (default: NAS_STORAGE_BACKEND or lvm)",
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Inspect and manage iSCSI/LVM/ZFS serving status for NAS game clones "
            "and master volume quiescence."
        )
    )
    _add_common_serving_flags(parser, is_subparser=False)
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit JSON output (for status)",
    )
    parser.add_argument(
        "--include-master",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Include master LV quiescence info in status output",
    )

    common_parent = argparse.ArgumentParser(add_help=False)
    _add_common_serving_flags(common_parent, is_subparser=True)

    subparsers = parser.add_subparsers(dest="command")

    p_status = subparsers.add_parser(
        "status",
        parents=[common_parent],
        help="Show serving state (IDLE/ACTIVE), backend, and targets for clones (default)",
    )
    p_status.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit JSON output",
    )
    p_status.add_argument(
        "--include-master",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Include master LV quiescence status",
    )

    p_check_clone = subparsers.add_parser(
        "check-clone",
        parents=[common_parent],
        help="Check whether a single clone is IDLE (exit 0) or ACTIVE/busy (exit 1)",
    )
    p_check_clone.add_argument("clone_lv", help="Clone LV name (e.g. lv_game_pc1)")

    subparsers.add_parser(
        "check-master",
        parents=[common_parent],
        help="Verify lv_game_master is unmounted, closed, and tiny10 is STOPPED (exit 0 if quiescent)",
    )
    subparsers.add_parser(
        "expose-master",
        parents=[common_parent],
        help="Verify master quiescence and restore saved LIO iSCSI export for lv_game_master",
    )
    subparsers.add_parser(
        "unexpose-master",
        parents=[common_parent],
        help="Save LIO metadata and detach idle LIO iSCSI export for lv_game_master",
    )
    p_boot_status = subparsers.add_parser(
        "boot-status",
        parents=[common_parent],
        help="Check whether iSCSI clone reboot auto-serve is configured (LVM & OpenZFS)",
    )
    p_boot_status.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit JSON output",
    )
    p_boot_enable = subparsers.add_parser(
        "ensure-boot-persistence",
        parents=[common_parent],
        help="Enable LIO boot service, storage/network boot ordering, LVM/ZFS activation, and saveconfig.json",
    )
    p_boot_enable.add_argument("--dry-run", action="store_true", help="Preview changes without modifying host")
    p_boot_enable.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output")
    p_boot_disable = subparsers.add_parser(
        "disable-boot-persistence",
        parents=[common_parent],
        help="Disable LIO boot auto-start without stopping active targets",
    )
    p_boot_disable.add_argument("--dry-run", action="store_true", help="Preview changes without modifying host")
    p_boot_disable.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output")
    return parser


def _cmd_status(args: argparse.Namespace, clones: tuple[str, ...]) -> int:
    storage_backend = getattr(args, "storage_backend", None) or nc.resolve_default_storage_backend()
    statuses = get_clone_serving_statuses(args.vg, clones, backend=storage_backend) if clones else {}
    as_json = bool(getattr(args, "json", False))
    include_master = bool(getattr(args, "include_master", False))

    master_payload: dict[str, Any] | None = None
    if include_master:
        cfg = ServingConfig(
            vg=args.vg,
            master_lv=args.master_lv,
            clones=clones,
            mount_dir=Path(args.mount_dir),
            vm_name=args.vm_name,
            run_as_user=args.run_as,
            storage_backend=storage_backend,
        )
        try:
            verify_master_quiescent(cfg)
            master_payload = {"quiescent": True, "detail": "STOPPED and closed"}
        except nc.SafetyAbortError as exc:
            master_payload = {"quiescent": False, "detail": str(exc)}
        master_payload["iscsi"] = get_master_iscsi_status(
            args.vg,
            args.master_lv,
            backup_file=Path(args.master_lio_backup),
            backend=storage_backend,
        )

    if as_json:
        payload: dict[str, Any] = {
            "vg": args.vg,
            "storage_backend": storage_backend,
            "clones": [statuses[c].to_dict() for c in clones],
        }
        if master_payload is not None:
            payload["master"] = master_payload
        print(json.dumps(payload, indent=2))
        return 0

    kind_lbl = "ZFS" if _is_zfs_backend(storage_backend) else "LVM"
    print(f"{kind_lbl} Clone Serving Status (vg={args.vg}):")
    if not clones:
        print("  (no clones configured)")
    for c in clones:
        st = statuses[c]
        targets_str = ", ".join(st.targets) if st.targets else "-"
        sess_str = "; ".join(st.active_sessions) if st.active_sessions else "-"
        lv_desc = st.lv_attr if st.lv_exists else "missing"
        print(
            f"  {st.clone_lv:<14} | {st.state:<6} | backend={st.backend:<10} "
            f"| lv={lv_desc:<10} | targets={targets_str} | sessions={sess_str}"
        )
    if master_payload is not None:
        state_lbl = "QUIESCENT" if master_payload["quiescent"] else "BUSY"
        print(f"Master ({args.vg}/{args.master_lv}): {state_lbl} ({master_payload['detail']})")
    return 0


def _cmd_check_clone(args: argparse.Namespace) -> int:
    storage_backend = getattr(args, "storage_backend", None) or nc.resolve_default_storage_backend()
    statuses = get_clone_serving_statuses(args.vg, (args.clone_lv,), backend=storage_backend)
    st = statuses[args.clone_lv]
    if not st.is_idle:
        sess = "; ".join(st.active_sessions)
        print(
            f"{st.vg}/{st.clone_lv}: {st.state} (backend={st.backend}, sessions={sess})",
        )
        return 1
    if st.lv_open:
        print(
            f"{st.vg}/{st.clone_lv}: BUSY (LV is open externally, attr={st.lv_attr})",
        )
        return 1
    print(f"{st.vg}/{st.clone_lv}: {st.state} (backend={st.backend})")
    return 0


def _cmd_check_master(args: argparse.Namespace, clones: tuple[str, ...]) -> int:
    storage_backend = getattr(args, "storage_backend", None) or nc.resolve_default_storage_backend()
    cfg = ServingConfig(
        vg=args.vg,
        master_lv=args.master_lv,
        clones=clones,
        mount_dir=Path(args.mount_dir),
        vm_name=args.vm_name,
        run_as_user=args.run_as,
        storage_backend=storage_backend,
    )
    try:
        verify_master_quiescent(cfg)
    except nc.SafetyAbortError as exc:
        print(f"[BUSY] {exc}", file=sys.stderr)
        return 1
    print(f"[QUIESCENT] {cfg.vg}/{cfg.master_lv} is unmounted, closed, and VM '{cfg.vm_name}' is STOPPED.")
    return 0


def _cmd_toggle_master(
    args: argparse.Namespace,
    clones: tuple[str, ...],
    *,
    expose: bool,
) -> int:
    if os.geteuid() != 0:
        print(
            "[ERROR] Must run as root (via sudo) to modify LIO iSCSI target exposure.",
            file=sys.stderr,
        )
        return 1

    lock = nc.ExclusiveLock(Path(nc.DEFAULT_LOCK_FILE))
    if not lock.acquire():
        print(
            f"[ERROR] Another updater/refresh process holds {lock.active_path}.",
            file=sys.stderr,
        )
        return 1

    storage_backend = getattr(args, "storage_backend", None) or nc.resolve_default_storage_backend()
    cfg = ServingConfig(
        vg=args.vg,
        master_lv=args.master_lv,
        clones=clones,
        mount_dir=Path(args.mount_dir),
        vm_name=args.vm_name,
        run_as_user=args.run_as,
        storage_backend=storage_backend,
    )
    logger = nc.RunLogger(SCRIPT_DIR / "logs", file_prefix="serving")
    backup_file = Path(args.master_lio_backup)
    try:
        if expose:
            res = expose_master_lio(cfg, logger, backup_file=backup_file)
        else:
            res = unexpose_master_lio(cfg, logger, backup_file=backup_file)
        print(res["detail"])
        return 0
    except nc.SafetyAbortError as exc:
        print(f"[BUSY] {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    finally:
        logger.close()
        lock.release()


def _cmd_boot_status(args: argparse.Namespace, clones: tuple[str, ...]) -> int:
    storage_backend = getattr(args, "storage_backend", None) or nc.resolve_default_storage_backend()
    st = get_iscsi_boot_persistence_status(
        args.vg,
        clones,
        backend=storage_backend,
    )
    if bool(getattr(args, "json", False)):
        print(json.dumps(st, indent=2))
        return 0
    state_lbl = "READY" if st["ready"] else ("DISABLED" if st["user_disabled"] else "INCOMPLETE")
    print(
        f"iSCSI Reboot Auto-Serve: {state_lbl} "
        f"(backend={st['storage_backend']}, unit={st['service_unit'] or 'missing'}, "
        f"enabled={st['service_enabled']}, dropin={st['dropin_installed']}, "
        f"saveconfig={st['saveconfig_ready']})"
    )
    for item in st.get("issues") or ():
        print(f"  [ISSUE] {item}")
    for item in st.get("warnings") or ():
        print(f"  [WARN]  {item}")
    return 0 if st["ready"] else 1


def _cmd_boot_toggle(args: argparse.Namespace, clones: tuple[str, ...], *, enable: bool) -> int:
    is_dry = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))
    if not is_dry and os.geteuid() != 0:
        print(
            "[ERROR] Must run as root (via sudo) to configure iSCSI boot persistence.",
            file=sys.stderr,
        )
        return 1

    storage_backend = getattr(args, "storage_backend", None) or nc.resolve_default_storage_backend()
    lock: nc.ExclusiveLock | None = None
    if not is_dry:
        lock = nc.ExclusiveLock(Path(nc.DEFAULT_LOCK_FILE))
        if not lock.acquire():
            print(
                f"[ERROR] Another updater/refresh process holds {lock.active_path}.",
                file=sys.stderr,
            )
            return 1

    logger = nc.RunLogger(SCRIPT_DIR / "logs", file_prefix="serving")
    try:
        if enable:
            res = ensure_iscsi_boot_persistence(
                args.vg,
                clones,
                backend=storage_backend,
                logger=logger,
                dry_run=is_dry,
            )
        else:
            res = disable_iscsi_boot_persistence(
                args.vg,
                clones,
                backend=storage_backend,
                logger=logger,
                dry_run=is_dry,
            )
        if as_json:
            print(json.dumps(res, indent=2))
        else:
            print(res["detail"])
            for item in res.get("issues") or ():
                print(f"  [ISSUE] {item}")
            for item in res.get("warnings") or ():
                print(f"  [WARN]  {item}")
        return 0
    except Exception as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    finally:
        logger.close()
        if lock is not None:
            lock.release()


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    raw_clones = str(args.clones or "").strip()
    if raw_clones.lower() == nc.EMPTY_CLONES_SENTINEL:
        clones: tuple[str, ...] = ()
    else:
        clones = tuple(c.strip() for c in raw_clones.split(",") if c.strip())

    cmd = args.command or "status"
    if cmd not in {"status", "boot-status", "ensure-boot-persistence", "disable-boot-persistence"} and not clones:
        parser.error("--clones must specify at least one LV name.")

    if cmd == "status":
        return _cmd_status(args, clones)
    if cmd == "check-clone":
        return _cmd_check_clone(args)
    if cmd == "check-master":
        return _cmd_check_master(args, clones)
    if cmd == "expose-master":
        return _cmd_toggle_master(args, clones, expose=True)
    if cmd == "unexpose-master":
        return _cmd_toggle_master(args, clones, expose=False)
    if cmd == "boot-status":
        return _cmd_boot_status(args, clones)
    if cmd == "ensure-boot-persistence":
        return _cmd_boot_toggle(args, clones, enable=True)
    if cmd == "disable-boot-persistence":
        return _cmd_boot_toggle(args, clones, enable=False)
    parser.error(f"Unknown command: {cmd}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
