#!/usr/bin/env python3
"""
Maintenance Mount/Unmount for `lv_game_master` and thin clones
==============================================================
Provides a persistent host mount for maintenance work (inspecting or fixing
files directly from Linux) without leaving a client or the updater VM able to
write to the same NTFS volume concurrently.

Switching a target ON:
  1. Acquires the shared updater lock (no update/refresh may run meanwhile).
  2. Refuses if the updater VM is running (master) or a client session is
     connected (clone).
  3. Detaches idle LIO/tgt export(s), saving exact WWN/ACL/LUN metadata.
  4. Maps the NTFS partition directly, with kpartx, or with a loop device.
  5. Mounts read-write at a dedicated path and persists enough state to undo
     every step later.

Switching a target OFF:
  1. Runs sync/fstrim, unmounts with retries, and detaches partition maps.
  2. Re-attaches the LIO/tgt export metadata collected in step 3.
  3. Removes the state file only after every step succeeds so a failed restore
     can be retried safely.

This module intentionally imports `update_all_games` lazily so it can be used
by `refresh_clones.py` without creating an import cycle.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sys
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

MASTER_TARGET = "master"
DEFAULT_STATE_DIR = Path("/var/lib/nas-game-updater/maintenance")
DEFAULT_CLONE_MOUNT_ROOT = Path("/mnt")
_STATE_VERSION = 1
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_CLONE_PREFIX = "lv_game_"


class MaintenanceMountError(RuntimeError):
    """Raised when a maintenance mount or unmount cannot be completed safely."""


class MaintenanceMountBusy(MaintenanceMountError):
    """Raised when the shared updater lock is already held."""


def default_state_dir() -> Path:
    return Path(
        nc.resolve_env_value("NAS_MAINTENANCE_STATE_DIR", str(DEFAULT_STATE_DIR))
    )


def default_clone_mount_root() -> Path:
    return Path(
        nc.resolve_env_value("NAS_MAINTENANCE_MOUNT_ROOT", str(DEFAULT_CLONE_MOUNT_ROOT))
    )


@dataclass
class MaintenanceConfig:
    vg: str = nc.DEFAULT_VG
    master_lv: str = nc.DEFAULT_MASTER_LV
    clones: tuple[str, ...] = nc.DEFAULT_CLONES
    master_mount_dir: Path = Path(nc.DEFAULT_MOUNT_DIR)
    clone_mount_root: Path = field(default_factory=default_clone_mount_root)
    vm_name: str = nc.DEFAULT_VM_NAME
    run_as_user: str = field(default_factory=nc.resolve_default_run_as)
    lock_file: Path = Path(nc.DEFAULT_LOCK_FILE)
    state_dir: Path = field(default_factory=default_state_dir)
    read_only: bool = False
    dry_run: bool = False

    @property
    def master_dev_path(self) -> str:
        return f"/dev/{self.vg}/{self.master_lv}"


def _validate_name(name: str, label: str = "clone LV") -> str:
    if not isinstance(name, str) or not _SAFE_NAME_RE.fullmatch(name):
        raise MaintenanceMountError(f"Invalid {label} name: {name!r}")
    return name


def resolve_target(target: str, cfg: MaintenanceConfig) -> tuple[str, str]:
    """Return `(lv_name, kind)` for `master`, the master LV name, or a clone LV."""
    if not isinstance(target, str) or not target.strip():
        raise MaintenanceMountError("A maintenance mount target is required.")
    cleaned = target.strip()
    if cleaned in (MASTER_TARGET, cfg.master_lv):
        return cfg.master_lv, MASTER_TARGET
    clone_lv = _validate_name(cleaned)
    if clone_lv not in cfg.clones:
        raise MaintenanceMountError(
            f"Unknown clone LV {clone_lv!r}; configured clones: {', '.join(cfg.clones)}"
        )
    return clone_lv, "clone"


def target_mount_dir(target: str, cfg: MaintenanceConfig) -> Path:
    lv, kind = resolve_target(target, cfg)
    if kind == MASTER_TARGET:
        return cfg.master_mount_dir
    suffix = lv[len(_CLONE_PREFIX) :] if lv.startswith(_CLONE_PREFIX) else lv
    return cfg.clone_mount_root / f"game_{suffix}"


def _state_path(target: str, cfg: MaintenanceConfig) -> Path:
    lv, kind = resolve_target(target, cfg)
    name = MASTER_TARGET if kind == MASTER_TARGET else _validate_name(lv)
    return cfg.state_dir / f"{name}.json"


def _iso(epoch: float | int | None) -> str | None:
    if not isinstance(epoch, (int, float)):
        return None
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).astimezone().isoformat(
        timespec="seconds"
    )


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise MaintenanceMountError(f"Cannot read maintenance state {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise MaintenanceMountError(f"Maintenance state {path} is not a JSON object.")
    return payload


def _atomic_write_json(path: Path, payload: dict[str, Any], mode: int = 0o600) -> None:
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), mode)
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _load_state(target: str, cfg: MaintenanceConfig) -> dict[str, Any] | None:
    state = _read_json(_state_path(target, cfg))
    if state is None:
        return None
    if state.get("vg") != cfg.vg:
        raise MaintenanceMountError(
            f"Maintenance state for {target} belongs to VG {state.get('vg')!r}, "
            f"expected {cfg.vg!r}."
        )
    return state


def _state_is_mounted(state: dict[str, Any] | None) -> bool:
    if not state:
        return False
    mount_dir = state.get("mount_dir")
    return bool(mount_dir) and nc.is_mountpoint(Path(str(mount_dir)))


def _select_target_lv(target: str, cfg: MaintenanceConfig) -> tuple[str, str]:
    return resolve_target(target, cfg)


def _require_lv(cfg: MaintenanceConfig, lv: str, kind: str) -> nc.LvInfo:
    info = nc.get_lv_info(cfg.vg, lv)
    if info is None:
        raise MaintenanceMountError(f"LV {cfg.vg}/{lv} does not exist.")
    if not info.is_active:
        raise MaintenanceMountError(
            f"LV {cfg.vg}/{lv} is inactive (attr={info.attr}); activate it first."
        )
    if kind == MASTER_TARGET:
        vm_state = nc.get_incus_vm_state(cfg.vm_name, cfg.run_as_user)
        if not nc.is_vm_quiescent_state(vm_state):
            raise MaintenanceMountError(
                f"VM '{cfg.vm_name}' is {vm_state}; stop it before mounting "
                f"{cfg.vg}/{cfg.master_lv} on the host."
            )
    return info


def _check_clone_idle(cfg: MaintenanceConfig, clone_lv: str) -> None:
    statuses = cs.get_clone_serving_statuses(cfg.vg, (clone_lv,))
    status = statuses.get(clone_lv)
    if status is None:
        raise MaintenanceMountError(f"Unable to query serving status for {cfg.vg}/{clone_lv}.")
    if status.active_sessions or status.state == cs.CLONE_STATE_ACTIVE:
        detail = "; ".join(status.active_sessions) or status.state
        raise MaintenanceMountError(
            f"Clone {cfg.vg}/{clone_lv} still has an active client session ({detail}); "
            "disconnect the client first."
        )


def _lio_spec_to_dict(spec: cs.LioStorageBackup) -> dict[str, Any]:
    payload = asdict(spec)
    payload["version"] = 1
    return payload


def _lio_spec_from_dict(payload: dict[str, Any]) -> cs.LioStorageBackup:
    luns: list[cs.LioLunSpec] = []
    for lun in payload.get("luns") or []:
        mapped = [
            cs.LioMappedLunSpec(
                initiator_wwn=str(item.get("initiator_wwn", "")),
                mapped_lun=int(item.get("mapped_lun", 0)),
                write_protect=bool(item.get("write_protect", False)),
            )
            for item in (lun.get("mapped_luns") or [])
        ]
        luns.append(
            cs.LioLunSpec(
                target_wwn=str(lun.get("target_wwn", "")),
                fabric=str(lun.get("fabric", "iscsi")),
                tpg_tag=int(lun.get("tpg_tag", 1)),
                lun_index=int(lun.get("lun_index", 0)),
                mapped_luns=mapped,
            )
        )
    return cs.LioStorageBackup(
        plugin=str(payload.get("plugin", "block")),
        name=str(payload.get("name", "")),
        dev=str(payload.get("dev", "")),
        wwn=payload.get("wwn"),
        readonly=bool(payload.get("readonly", False)),
        write_back=bool(payload.get("write_back", False)),
        attributes=dict(payload.get("attributes") or {}),
        luns=luns,
    )


def _tgt_spec_to_dict(spec: cs.TgtLunSpec) -> dict[str, Any]:
    return asdict(spec)


def _current_tgt_luns() -> set[tuple[int, int]]:
    if not shutil.which("tgtadm"):
        return set()
    res = nc.run_capture(
        ["tgtadm", "--lld", "iscsi", "--op", "show", "--mode", "target"],
        timeout=30,
    )
    if res.returncode != 0:
        return set()
    return {(spec.tid, spec.lun) for spec in cs.parse_tgtadm_targets(res.stdout)}


def _collect_exports(
    cfg: MaintenanceConfig, lv: str
) -> tuple[Any | None, list[tuple[Any, list[Any], cs.LioStorageBackup]], list[cs.TgtLunSpec]]:
    """Collect restore metadata for idle LIO/tgt exports without mutating anything."""
    rtslib_mod = cs._import_rtslib()
    lio_backups: list[tuple[Any, list[Any], cs.LioStorageBackup]] = []
    if rtslib_mod is not None and cs.DEFAULT_CONFIGFS_ROOT.is_dir():
        lio_backups, active_reasons = cs.collect_lio_backups_for_lv(
            cfg.vg, lv, rtslib_mod, configfs_root=cs.DEFAULT_CONFIGFS_ROOT
        )
        if active_reasons:
            raise MaintenanceMountError(
                f"{cfg.vg}/{lv} has active LIO iSCSI session(s): {'; '.join(active_reasons)}"
            )

    tgt_matches: list[cs.TgtLunSpec] = []
    if shutil.which("tgtadm"):
        res = nc.run_capture(
            ["tgtadm", "--lld", "iscsi", "--op", "show", "--mode", "target"],
            timeout=30,
        )
        if res.returncode == 0:
            target_ids = nc.clone_dev_identities(cfg.vg, lv)
            tgt_matches = [
                spec
                for spec in cs.parse_tgtadm_targets(res.stdout)
                if target_ids & nc.canonical_dev_identities(spec.backing_store)
            ]
            active = [s for s in tgt_matches if s.active_sessions]
            if active:
                detail = "; ".join(
                    f"tid={s.tid} ({', '.join(s.active_sessions)})" for s in active
                )
                raise MaintenanceMountError(
                    f"{cfg.vg}/{lv} has active tgt iSCSI session(s): {detail}"
                )
    return rtslib_mod, lio_backups, tgt_matches


def _detach_exports(
    cfg: MaintenanceConfig,
    lv: str,
    logger: Any,
    on_before_mutation: Any | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Detach idle LIO/tgt exports for `lv`, returning serialized restore specs.

    Restore metadata is collected first. `on_before_mutation(lio_specs, tgt_specs)`
    runs before anything is deleted so the caller can persist it; a power loss
    during detach can then still be repaired by switching the target OFF.
    """
    rtslib_mod, lio_backups, tgt_matches = _collect_exports(cfg, lv)
    lio_specs = [_lio_spec_to_dict(spec) for _so, _luns, spec in lio_backups]
    tgt_specs = [_tgt_spec_to_dict(spec) for spec in tgt_matches]

    if on_before_mutation is not None:
        on_before_mutation(lio_specs, tgt_specs)

    if lio_backups:
        try:
            for so, lun_objs, _spec in lio_backups:
                for lun in lun_objs:
                    lun.delete()
                so.delete()
            assert rtslib_mod is not None
            rtslib_mod.RTSRoot().save_to_file()
        except BaseException:
            if lio_specs:
                _restore_exports({"lio": lio_specs, "tgt": tgt_specs}, logger)
            raise
        logger.log(
            f"[MAINT] Detached idle LIO export(s) for {cfg.vg}/{lv} "
            f"({', '.join(s['name'] for s in lio_specs)})."
        )

    if tgt_matches:
        detached: list[dict[str, Any]] = []
        for spec in tgt_matches:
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
                if detached or lio_specs:
                    _restore_exports({"lio": lio_specs, "tgt": detached}, logger)
                raise MaintenanceMountError(
                    f"Could not detach tgt LUN tid={spec.tid}/lun={spec.lun} "
                    f"from {cfg.vg}/{lv}: {(del_res.stderr or del_res.stdout).strip()}"
                )
            detached.append(_tgt_spec_to_dict(spec))
        logger.log(
            f"[MAINT] Detached idle tgt LUN(s) for {cfg.vg}/{lv}: "
            + ", ".join(f"tid={s['tid']}/lun={s['lun']}" for s in tgt_specs)
        )

    nc.udev_settle()
    return lio_specs, tgt_specs


def _restore_exports(state: dict[str, Any], logger: Any) -> None:
    """Re-attach LIO/tgt exports recorded in a maintenance state file."""
    errors: list[str] = []
    lio_payloads = list(state.get("lio") or [])
    if lio_payloads:
        rtslib_mod = cs._import_rtslib()
        if rtslib_mod is None:
            errors.append("LIO/rtslib is unavailable; cannot restore LIO exports")
        else:
            try:
                existing = {
                    str(getattr(so, "name", ""))
                    for so in list(rtslib_mod.RTSRoot().storage_objects)
                }
            except Exception:
                existing = set()
            for payload in lio_payloads:
                try:
                    spec = _lio_spec_from_dict(payload)
                except (TypeError, ValueError) as exc:
                    errors.append(f"Invalid stored LIO spec: {exc}")
                    continue
                if spec.name in existing:
                    continue
                try:
                    cs.restore_lio_storage_object(
                        rtslib_mod, spec, logger, log_prefix="[MAINT]"
                    )
                except Exception as exc:
                    errors.append(f"{spec.name}: {exc}")
            try:
                rtslib_mod.RTSRoot().save_to_file()
            except Exception as exc:
                logger.log(f"[MAINT] Could not persist LIO saveconfig.json: {exc}")

    tgt_payloads = list(state.get("tgt") or [])
    if tgt_payloads:
        existing_luns = _current_tgt_luns()
        for payload in tgt_payloads:
            try:
                tid = int(payload["tid"])
                lun = int(payload["lun"])
                backing = str(payload["backing_store"])
            except (KeyError, TypeError, ValueError) as exc:
                errors.append(f"Invalid stored tgt spec: {exc}")
                continue
            if (tid, lun) in existing_luns:
                continue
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
                    str(tid),
                    "--lun",
                    str(lun),
                    "--backing-store",
                    backing,
                ],
                timeout=30,
            )
            if add_res.returncode != 0:
                errors.append(
                    f"tid={tid}/lun={lun}: {(add_res.stderr or add_res.stdout).strip()}"
                )
                continue
            params: list[str] = []
            if payload.get("scsi_id"):
                params.append(f"scsi_id={payload['scsi_id']}")
            if payload.get("scsi_sn"):
                params.append(f"scsi_sn={payload['scsi_sn']}")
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
                        str(tid),
                        "--lun",
                        str(lun),
                        "--params",
                        ",".join(params),
                    ],
                    timeout=30,
                )

    if errors:
        raise MaintenanceMountError(
            "Some exports could not be restored: " + "; ".join(errors)
        )


def _wait_for_lv_closed(
    cfg: MaintenanceConfig, lv: str, logger: Any, attempts: int = 20
) -> None:
    """Refuse to map/mount while LIO/tgt or stale maps still hold the LV open."""
    info = nc.get_lv_info(cfg.vg, lv)
    for _ in range(attempts):
        if info is None or not info.is_open:
            return
        nc.udev_settle()
        time.sleep(0.25)
        info = nc.get_lv_info(cfg.vg, lv)
    if info is None or not info.is_open:
        return
    holders = cs.inspect_lv_holders(cfg.vg, lv)
    detail = cs.format_open_lv_error(
        cfg.vg, lv, info.attr, vm_name=cfg.vm_name, holders=holders
    )
    logger.log(f"[MAINT] {detail}")
    raise MaintenanceMountError(
        f"{cfg.vg}/{lv} is still held open after detaching exports; refusing to mount. "
        "Check `lsof`, stale kpartx maps, or another VM/client using the LV."
    )


def _import_update_all_games() -> Any:
    import update_all_games as uag

    return uag


def _lsblk_partitions(dev_path: str) -> list[str]:
    res = nc.run_capture(
        ["lsblk", "-nrpo", "NAME,TYPE", dev_path], timeout=15
    )
    if res.returncode != 0:
        return []
    target_ids = nc.canonical_dev_identities(dev_path)
    parts: list[str] = []
    for line in res.stdout.splitlines():
        cols = line.split()
        if len(cols) < 2 or cols[1] not in ("part", "dm"):
            continue
        if not (target_ids & nc.canonical_dev_identities(cols[0])):
            parts.append(cols[0])
    return parts


def _expose_ntfs_device(cfg: MaintenanceConfig, dev_path: str, logger: Any) -> tuple[str, str, str | None]:
    """Return `(partition_device, mapper_mode, loop_device)` for an NTFS volume."""
    uag = _import_update_all_games()
    direct_type = uag.probe_blkid_type(dev_path)
    if direct_type == "ntfs":
        return dev_path, "direct", None

    if shutil.which("kpartx"):
        res = nc.run_capture(["kpartx", "-avs", dev_path], timeout=30)
        if res.returncode != 0:
            raise MaintenanceMountError(
                f"kpartx failed on {dev_path}: {(res.stderr or res.stdout).strip()}"
            )
        nc.udev_settle()
        parts = uag.parse_kpartx_output(res.stdout)
        if not parts:
            parts = _lsblk_partitions(dev_path)
        chosen = uag.select_largest_ntfs_partition(parts)
        if not chosen:
            uag.detach_kpartx_maps(dev_path)
            raise MaintenanceMountError(
                f"No NTFS partition found on {dev_path} via kpartx (checked: {parts})."
            )
        return chosen, "kpartx", None

    if shutil.which("losetup"):
        res = nc.run_capture(
            ["losetup", "--find", "--show", "--partscan", dev_path], timeout=30
        )
        if res.returncode != 0:
            raise MaintenanceMountError(
                f"losetup --partscan failed on {dev_path}: "
                f"{(res.stderr or res.stdout).strip()}"
            )
        loop_dev = res.stdout.strip()
        nc.udev_settle()
        parts = [
            str(p) for p in Path("/dev").glob(f"{Path(loop_dev).name}p*")
        ]
        parts.extend(_lsblk_partitions(loop_dev))
        chosen = uag.select_largest_ntfs_partition(sorted(set(parts)))
        if not chosen:
            nc.run_capture(["losetup", "-d", loop_dev], timeout=30)
            raise MaintenanceMountError(
                f"No NTFS partition found on {loop_dev} (checked: {parts})."
            )
        return chosen, "losetup", loop_dev

    raise MaintenanceMountError(
        f"{dev_path} is not directly NTFS (type={direct_type!r}) and neither "
        "'kpartx' nor 'losetup' is available."
    )


def _detach_mapped_device(cfg: MaintenanceConfig, dev_path: str, state: dict[str, Any], logger: Any) -> None:
    mode = str(state.get("mapper_mode") or "")
    if mode == "kpartx":
        uag = _import_update_all_games()
        ok, err = uag.detach_kpartx_maps(dev_path)
        if not ok:
            raise MaintenanceMountError(f"Could not detach kpartx maps: {err}")
    elif mode == "losetup":
        loop_dev = str(state.get("loop_dev") or "")
        if loop_dev:
            res = nc.run_capture(["losetup", "-d", loop_dev], timeout=30)
            if res.returncode != 0 and Path(loop_dev).exists():
                raise MaintenanceMountError(
                    f"Could not detach loop device {loop_dev}: "
                    f"{(res.stderr or res.stdout).strip()}"
                )
    nc.udev_settle()


def _prepare_mount_dir(mount_dir: Path) -> None:
    mount_dir.mkdir(parents=True, exist_ok=True)
    try:
        entries = list(mount_dir.iterdir())
    except OSError as exc:
        raise MaintenanceMountError(f"Cannot inspect mountpoint {mount_dir}: {exc}") from exc
    if entries:
        raise MaintenanceMountError(
            f"Mountpoint {mount_dir} is not empty; refusing to hide existing files."
        )


def _mount_ntfs(cfg: MaintenanceConfig, device: str, mount_dir: Path, logger: Any) -> None:
    try:
        uid, gid, _home = nc.lookup_user_info(cfg.run_as_user)
    except KeyError as exc:
        raise MaintenanceMountError(
            f"Run-as user {cfg.run_as_user!r} does not exist: {exc}"
        ) from exc
    uag = _import_update_all_games()
    try:
        fs_driver, extra_opt = uag.detect_ntfs_driver()
    except RuntimeError as exc:
        raise MaintenanceMountError(str(exc)) from exc
    mode = "ro" if cfg.read_only else "rw"
    opts = f"{mode},uid={uid},gid={gid},dmask=002,fmask=113"
    if extra_opt:
        opts = f"{opts},{extra_opt}"
    if fs_driver == "ntfs3" and not cfg.read_only and "prealloc" not in opts.split(","):
        opts = f"{opts},prealloc"
    logger.log(
        f"[MAINT] Mounting {device} -> {mount_dir} "
        f"(type={fs_driver}, mode={mode}, uid={uid}, gid={gid})"
    )
    res = nc.run_capture(
        ["mount", "-t", fs_driver, "-o", opts, device, str(mount_dir)], timeout=60
    )
    if res.returncode != 0:
        raise MaintenanceMountError(
            f"Failed to mount {device} on {mount_dir}: "
            f"{(res.stderr or res.stdout).strip()}. If NTFS is dirty/hibernated, "
            f"boot {cfg.vm_name}, run `powercfg /h off` and `chkdsk /f`, then shut down cleanly."
        )


def _umount(
    cfg: MaintenanceConfig,
    mount_dir: Path,
    read_only: bool,
    logger: Any,
    *,
    device: str | None = None,
) -> None:
    if not nc.is_mountpoint(mount_dir):
        return
    if not read_only:
        uag = _import_update_all_games()
        if shutil.which("fstrim") and uag.block_device_supports_discard(device):
            trim_res = nc.run_capture(["fstrim", "-v", str(mount_dir)], timeout=300)
            if trim_res.returncode == 0:
                out = trim_res.stdout.strip()
                if out:
                    logger.log(f"[MAINT] fstrim: {out}")
            else:
                logger.log(
                    f"[MAINT] fstrim skipped/unsupported: "
                    f"{(trim_res.stderr or trim_res.stdout).strip()}"
                )
        uag.sync_filesystem_cmd(mount_dir)

    last_err = ""
    for attempt in range(1, 4):
        res = nc.run_capture(["umount", str(mount_dir)], timeout=60)
        if res.returncode == 0 or not nc.is_mountpoint(mount_dir):
            logger.log(f"[MAINT] Unmounted {mount_dir} cleanly.")
            return
        last_err = (res.stderr or res.stdout).strip()
        logger.log(
            f"[MAINT] umount attempt {attempt}/3 busy ({last_err}); retrying..."
        )
        time.sleep(2)
    raise MaintenanceMountError(f"umount {mount_dir} failed: {last_err}")


def _summary(target: str, cfg: MaintenanceConfig, state: dict[str, Any] | None) -> dict[str, Any]:
    lv, kind = resolve_target(target, cfg)
    mount_dir = Path(str((state or {}).get("mount_dir") or target_mount_dir(target, cfg)))
    mounted = state is not None and nc.is_mountpoint(mount_dir)
    return {
        "target": MASTER_TARGET if kind == MASTER_TARGET else lv,
        "kind": kind,
        "vg": cfg.vg,
        "lv": lv,
        "mount_dir": str(mount_dir),
        "managed": state is not None,
        "mounted": mounted,
        "device": (state or {}).get("device"),
        "mapper_mode": (state or {}).get("mapper_mode"),
        "loop_dev": (state or {}).get("loop_dev"),
        "read_only": bool((state or {}).get("read_only", cfg.read_only)),
        "mounted_at": (state or {}).get("mounted_at"),
        "mounted_at_iso": _iso((state or {}).get("mounted_at")),
        "stale": bool(state is not None and not mounted),
        "state_file": str(_state_path(target, cfg)),
    }


def get_status(target: str, cfg: MaintenanceConfig) -> dict[str, Any]:
    """Read-only summary for one target; safe to call from status polling."""
    try:
        state = _load_state(target, cfg)
    except MaintenanceMountError:
        state = None
    return _summary(target, cfg, state)


def collect_status(cfg: MaintenanceConfig) -> dict[str, Any]:
    return {
        "state_dir": str(cfg.state_dir),
        "master": get_status(MASTER_TARGET, cfg),
        "clones": [get_status(clone, cfg) for clone in cfg.clones],
    }


def is_managed(
    target: str,
    vg: str,
    state_dir: Path | None = None,
    *,
    master_lv: str = nc.DEFAULT_MASTER_LV,
) -> bool:
    """True when a maintenance state file exists (mounted or awaiting restore)."""
    base = state_dir or default_state_dir()
    name = (
        MASTER_TARGET
        if target in (MASTER_TARGET, nc.DEFAULT_MASTER_LV, master_lv)
        else target
    )
    if name != MASTER_TARGET:
        try:
            _validate_name(name)
        except MaintenanceMountError:
            return False
    path = base / f"{name}.json"
    try:
        payload = _read_json(path)
    except MaintenanceMountError:
        return True
    if payload is None:
        return False
    if str(payload.get("vg")) != str(vg):
        return False
    return True


def managed_targets(vg: str, clones: tuple[str, ...], state_dir: Path | None = None) -> list[str]:
    names = [MASTER_TARGET, *clones]
    return [name for name in names if is_managed(name, vg, state_dir)]


def mount_target(
    target: str,
    cfg: MaintenanceConfig,
    logger: Any,
) -> dict[str, Any]:
    lv, kind = _select_target_lv(target, cfg)
    mount_dir = target_mount_dir(target, cfg)
    lock = nc.ExclusiveLock(cfg.lock_file)
    if not lock.acquire():
        raise MaintenanceMountBusy(
            f"Updater lock {lock.active_path or cfg.lock_file} is busy; "
            "wait for the current operation to finish."
        )
    try:
        _require_lv(cfg, lv, kind)
        if kind != MASTER_TARGET:
            _check_clone_idle(cfg, lv)

        existing = _load_state(target, cfg)
        if existing is not None:
            if _state_is_mounted(existing):
                return {
                    "changed": False,
                    **_summary(target, cfg, existing),
                    "message": f"{cfg.vg}/{lv} is already maintenance-mounted at "
                    f"{existing.get('mount_dir')}.",
                }
            logger.log(
                f"[MAINT] Recovering stale state for {cfg.vg}/{lv} before mounting..."
            )
            _teardown_state(target, cfg, existing, logger)
            existing = None

        if nc.is_mountpoint(mount_dir):
            raise MaintenanceMountError(
                f"{mount_dir} is already mounted outside maintenance control; "
                "unmount it before enabling this switch."
            )
        mounted_kids = nc.find_mounted_children(f"/dev/{cfg.vg}/{lv}")
        if mounted_kids:
            detail = ", ".join(f"{dev}->{mnt}" for dev, mnt in mounted_kids)
            raise MaintenanceMountError(
                f"{cfg.vg}/{lv} already has mounted partition(s): {detail}"
            )

        if cfg.dry_run:
            return {
                "changed": False,
                "dry_run": True,
                **_summary(target, cfg, None),
                "message": f"[DRY-RUN] Would mount {cfg.vg}/{lv} at {mount_dir}.",
            }

        state: dict[str, Any] = {
            "version": _STATE_VERSION,
            "target": MASTER_TARGET if kind == MASTER_TARGET else lv,
            "kind": kind,
            "vg": cfg.vg,
            "lv": lv,
            "mount_dir": str(mount_dir),
            "read_only": bool(cfg.read_only),
            "phase": "detaching",
            "created_at": time.time(),
            "mounted_at": None,
            "device": None,
            "mapper_mode": None,
            "loop_dev": None,
            "lio": [],
            "tgt": [],
        }
        state_path = _state_path(target, cfg)

        def _persist_planned_exports(
            lio_specs: list[dict[str, Any]], tgt_specs: list[dict[str, Any]]
        ) -> None:
            # Persist restore metadata *before* deleting anything so a power
            # loss mid-detach can still be repaired by switching the target OFF.
            state["lio"] = lio_specs
            state["tgt"] = tgt_specs
            _atomic_write_json(state_path, state)

        try:
            lio_specs, tgt_specs = _detach_exports(
                cfg, lv, logger, on_before_mutation=_persist_planned_exports
            )
        except BaseException:
            # _detach_exports rolls back what it removed. If a provisional
            # state file was written, retry restoring from it and drop it only
            # once the exports are back.
            provisional = None
            try:
                provisional = _load_state(target, cfg)
            except MaintenanceMountError:
                provisional = None
            if provisional is not None:
                try:
                    _restore_exports(provisional, logger)
                    state_path.unlink(missing_ok=True)
                except Exception as exc:
                    logger.log(
                        "[MAINT] Provisional export restore failed; keeping "
                        f"state {state_path} for retry: {exc}"
                    )
            raise

        state["lio"] = lio_specs
        state["tgt"] = tgt_specs
        state["phase"] = "detached"
        # Persist restore metadata before any partition mapping so a crash at
        # any later point can still be repaired by switching the target OFF.
        try:
            _atomic_write_json(state_path, state)
        except BaseException:
            try:
                _restore_exports(state, logger)
            except Exception as exc:
                logger.log(f"[MAINT] Export restore after state-write failure failed: {exc}")
            raise

        device: str | None = None
        try:
            _wait_for_lv_closed(cfg, lv, logger)
            device, mapper_mode, loop_dev = _expose_ntfs_device(
                cfg, f"/dev/{cfg.vg}/{lv}", logger
            )
            state.update(
                {
                    "device": device,
                    "mapper_mode": mapper_mode,
                    "loop_dev": loop_dev,
                }
            )
            _atomic_write_json(state_path, state)
            _prepare_mount_dir(mount_dir)
            _mount_ntfs(cfg, device, mount_dir, logger)
            if not cfg.read_only and kind == MASTER_TARGET:
                try:
                    import win_redirects as wr

                    wr.swap_in_mounted(
                        mount_dir,
                        base=getattr(cfg, "clone_state_dir", None),
                        run_as_user=cfg.run_as_user,
                        logger=logger,
                        write_manifest=True,
                        track_host_sentinel=True,
                    )
                except Exception as exc:
                    logger.log(f"[MAINT] Windows link swap skipped/failed: {exc}")
            state["phase"] = "mounted"
            state["mounted_at"] = time.time()
            _atomic_write_json(state_path, state)
        except BaseException:
            # Best-effort rollback: unmount, remove partition maps, restore exports.
            try:
                _umount(cfg, mount_dir, cfg.read_only, logger, device=device)
            except Exception as exc:
                logger.log(f"[MAINT] Rollback umount failed: {exc}")
            if device is not None:
                try:
                    _detach_mapped_device(
                        cfg, f"/dev/{cfg.vg}/{lv}", state, logger
                    )
                except Exception as exc:
                    logger.log(f"[MAINT] Rollback partition detach failed: {exc}")
            elif state.get("mapper_mode") is None and shutil.which("kpartx"):
                # kpartx may have failed after creating some maps but before
                # returning a chosen partition.
                try:
                    _import_update_all_games().detach_kpartx_maps(
                        f"/dev/{cfg.vg}/{lv}"
                    )
                except Exception as exc:
                    logger.log(f"[MAINT] Rollback kpartx cleanup failed: {exc}")
            restored = True
            try:
                _restore_exports(state, logger)
            except Exception as exc:
                restored = False
                logger.log(
                    "[MAINT] Rollback export restore failed; keeping state "
                    f"{state_path} for retry: {exc}"
                )
            if restored:
                state_path.unlink(missing_ok=True)
            raise

        return {
            "changed": True,
            **_summary(target, cfg, state),
            "message": f"Mounted {cfg.vg}/{lv} at {mount_dir} for maintenance.",
        }
    finally:
        lock.release()


def _teardown_state(
    target: str,
    cfg: MaintenanceConfig,
    state: dict[str, Any],
    logger: Any,
    *,
    restore_exports: bool = True,
) -> None:
    """Unmount/detach/restore everything described by `state`, then delete it."""
    lv = str(state.get("lv") or "")
    if not lv:
        raise MaintenanceMountError(f"Maintenance state for {target} has no LV name.")
    mount_dir = Path(str(state.get("mount_dir") or target_mount_dir(target, cfg)))
    read_only = bool(state.get("read_only", cfg.read_only))
    mapped_dev = str(state.get("device") or "") or None

    if not read_only and str(state.get("kind") or "") == MASTER_TARGET and nc.is_mountpoint(mount_dir):
        try:
            import win_redirects as wr

            restore_res = wr.restore_out_mounted(
                mount_dir,
                base=getattr(cfg, "clone_state_dir", None),
                logger=logger,
                track_host_sentinel=True,
            )
        except Exception as exc:
            raise MaintenanceMountError(
                f"Failed to restore Windows junctions before unmounting {cfg.vg}/{lv}: {exc}"
            ) from exc
        if isinstance(restore_res, dict) and restore_res.get("errors"):
            joined_errs = "; ".join(str(e) for e in restore_res["errors"][:5])
            raise MaintenanceMountError(
                f"Failed to restore Windows junctions before unmounting {cfg.vg}/{lv}: {joined_errs}"
            )

    _umount(cfg, mount_dir, read_only, logger, device=mapped_dev)
    _detach_mapped_device(cfg, f"/dev/{cfg.vg}/{lv}", state, logger)

    # Wait for the partition maps/LIO closure to release the LV before re-export.
    for _ in range(12):
        info = nc.get_lv_info(cfg.vg, lv)
        if info is None or not info.is_open:
            break
        nc.udev_settle()
        time.sleep(0.25)

    if restore_exports:
        _restore_exports(state, logger)
    if not read_only and str(state.get("kind") or "") == MASTER_TARGET:
        try:
            import merge_clone_changes as mcc

            mcc.bump_master_generation(
                getattr(cfg, "clone_state_dir", None),
                updated_by="maintenance_mount",
                global_mutation=True,
            )
        except Exception as exc:
            logger.log(f"[MAINT] Could not bump master gen after RW maintenance unmount: {exc}")
    _state_path(target, cfg).unlink(missing_ok=True)
    suffix = " without restoring exports" if not restore_exports else ""
    logger.log(f"[MAINT] Maintenance mount for {cfg.vg}/{lv} is fully released{suffix}.")


def unmount_target(
    target: str,
    cfg: MaintenanceConfig,
    logger: Any,
    *,
    restore_exports: bool = True,
) -> dict[str, Any]:
    lv, _kind = _select_target_lv(target, cfg)
    lock = nc.ExclusiveLock(cfg.lock_file)
    if not lock.acquire():
        raise MaintenanceMountBusy(
            f"Updater lock {lock.active_path or cfg.lock_file} is busy; "
            "wait for the current operation to finish."
        )
    try:
        state = _load_state(target, cfg)
        if state is None:
            mount_dir = target_mount_dir(target, cfg)
            if nc.is_mountpoint(mount_dir):
                raise MaintenanceMountError(
                    f"{mount_dir} is mounted but has no maintenance state file; "
                    "unmount it manually after verifying no update is running."
                )
            return {
                "changed": False,
                **_summary(target, cfg, None),
                "message": f"{cfg.vg}/{lv} is not maintenance-mounted.",
            }

        if cfg.dry_run:
            return {
                "changed": False,
                "dry_run": True,
                **_summary(target, cfg, state),
                "message": (
                    f"[DRY-RUN] Would unmount {cfg.vg}/{lv}"
                    + (" and restore exports." if restore_exports else " without restoring exports.")
                ),
            }

        _teardown_state(target, cfg, state, logger, restore_exports=restore_exports)
        return {
            "changed": True,
            **_summary(target, cfg, None),
            "message": (
                f"Unmounted {cfg.vg}/{lv} and restored its exports."
                if restore_exports
                else f"Unmounted {cfg.vg}/{lv} without restoring exports."
            ),
        }
    finally:
        lock.release()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Mount or unmount lv_game_master or a thin clone on the host for "
            "maintenance, with persistent export restore state."
        )
    )
    parser.add_argument("--vg", default=nc.resolve_default_vg())
    parser.add_argument("--master-lv", default=nc.resolve_default_master_lv())
    parser.add_argument("--clones", default=nc.resolve_default_clones_csv())
    parser.add_argument("--master-mount-dir", default=nc.resolve_default_mount_dir())
    parser.add_argument(
        "--clone-mount-root",
        default=str(default_clone_mount_root()),
        help="Parent directory for clone mountpoints (default: /mnt)",
    )
    parser.add_argument("--vm-name", default=nc.resolve_default_vm_name())
    parser.add_argument("--run-as", default=nc.resolve_default_run_as())
    parser.add_argument("--lock-file", default=nc.DEFAULT_LOCK_FILE)
    parser.add_argument("--log-dir", default=str(SCRIPT_DIR / "logs"))
    parser.add_argument("--state-dir", default=str(default_state_dir()))
    parser.add_argument("--read-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")

    sub = parser.add_subparsers(dest="command", required=True)
    p_mount = sub.add_parser("mount", help="Mount the master or one clone on the host")
    p_mount.add_argument("--target", required=True, help="master or a clone LV name")
    p_unmount = sub.add_parser("unmount", help="Unmount and restore exports")
    p_unmount.add_argument("--target", required=True, help="master or a clone LV name")
    p_status = sub.add_parser("status", help="Print maintenance mount status as JSON")
    p_status.add_argument("--target", default=None, help="master or a clone LV name")
    return parser


def _config_from_args(args: argparse.Namespace) -> MaintenanceConfig:
    clones = tuple(
        c.strip() for c in (args.clones or "").split(",") if c.strip()
    )
    if not clones:
        raise MaintenanceMountError("--clones must specify at least one LV name.")
    for clone in clones:
        _validate_name(clone)
    return MaintenanceConfig(
        vg=args.vg,
        master_lv=args.master_lv,
        clones=clones,
        master_mount_dir=Path(args.master_mount_dir),
        clone_mount_root=Path(args.clone_mount_root),
        vm_name=args.vm_name,
        run_as_user=args.run_as,
        lock_file=Path(args.lock_file),
        state_dir=Path(args.state_dir),
        read_only=bool(args.read_only),
        dry_run=bool(args.dry_run),
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    cfg = _config_from_args(args)
    logger = nc.RunLogger(Path(args.log_dir), file_prefix="maintenance")
    try:
        if args.command == "mount":
            result = mount_target(args.target, cfg, logger)
        elif args.command == "unmount":
            result = unmount_target(args.target, cfg, logger)
        else:
            if args.target:
                result = {"ok": True, "mount": get_status(args.target, cfg)}
            else:
                result = {"ok": True, "mounts": collect_status(cfg)}
        print(json.dumps({"ok": True, **result}, indent=2))
        return 0
    except MaintenanceMountBusy as exc:
        print(json.dumps({"ok": False, "code": "LOCK_BUSY", "error": str(exc)}, indent=2))
        return 1
    except MaintenanceMountError as exc:
        print(
            json.dumps(
                {"ok": False, "code": "MAINTENANCE_MOUNT_FAILED", "error": str(exc)},
                indent=2,
            )
        )
        return 1
    except Exception as exc:
        print(
            json.dumps(
                {"ok": False, "code": "INTERNAL_ERROR", "error": str(exc)}, indent=2
            )
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
