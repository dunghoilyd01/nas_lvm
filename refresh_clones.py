#!/usr/bin/env python3
"""
LVM Thin-Clone Refreshing Logic & CLI (`refresh_clones.py`)
===========================================================
Dedicated module for refreshing idle LVM thin clones (`lv_game_pc1..3`) from
`vg_raid0/lv_game_master`, completely separated from game library updating
(`update_all_games.py`).

Uses `clone_serving.py` to:
  - Verify `tiny10` is STOPPED and `lv_game_master` is unmounted/closed.
  - Quiesce an idle LIO admin export of `lv_game_master` if present.
  - Inspect each clone's iSCSI sessions (LIO / `tgt`) and LV open state:
      * Active/connected clones are SKIPPED safely without interruption.
      * Idle clones have their LUN/backstore detached, LVM thin snapshot
        recreated (`lvremove -y` + `lvcreate --snapshot --setactivationskip n`),
        and LUN/backstore re-attached with original WWN and ACLs.

Invoked automatically by `watch_clones.py` after a client disconnects, by
`update_all_games.py` after updating `lv_game_master`, or manually via CLI.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, field
import importlib
import os
from pathlib import Path
import signal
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
import merge_clone_changes as mcc
import nas_common as nc

mm: Any = nc.LazyModuleProxy("maintenance_mount")
wr: Any = nc.LazyModuleProxy("win_redirects")

_UNSET_RTSLIB: Any = object()


@dataclass
class RefreshConfig:
    vg: str = field(default_factory=nc.resolve_default_vg)
    master_lv: str = nc.DEFAULT_MASTER_LV
    thinpool_lv: str = nc.DEFAULT_THINPOOL_LV
    clones: tuple[str, ...] = nc.DEFAULT_CLONES
    mount_dir: Path = Path(nc.DEFAULT_MOUNT_DIR)
    vm_name: str = nc.DEFAULT_VM_NAME
    run_as_user: str = field(default_factory=nc.resolve_default_run_as)
    lock_file: Path = Path(nc.DEFAULT_LOCK_FILE)
    log_dir: Path = nc.SCRIPT_DIR / "logs"
    log_retention: int = nc.DEFAULT_LOG_RETENTION
    max_pool_data_pct: float = nc.DEFAULT_MAX_POOL_DATA_PCT
    max_pool_meta_pct: float = nc.DEFAULT_MAX_POOL_META_PCT
    dry_run: bool = False
    force: bool = False
    discard: bool = False
    disconnect_clients: bool = False
    clone_state_dir: Path = field(default_factory=mcc.state_dir)
    maintenance_state_dir: Path = field(default_factory=mm.default_state_dir)
    storage_backend: str = field(default_factory=nc.resolve_default_storage_backend)
    zfs_snap_keep: int = field(default_factory=nc.resolve_default_zfs_snap_keep)

    @property
    def master_dev_path(self) -> str:
        return nc.volume_dev_path(self.vg, self.master_lv, backend=self.storage_backend)


def recreate_thin_snapshot(
    vg: str,
    master_lv: str,
    clone_lv: str,
    logger: nc.RunLogger,
    dry_run: bool = False,
    *,
    storage_backend: str | None = None,
    snapshot_name: str | None = None,
    generation: int = 0,
    volmode: str = "dev",
    sync: str = "disabled",
) -> None:
    """Remove existing clone (if present) and recreate it from master (LVM thin snapshot or ZFS ZVOL clone)."""
    if nc.is_zfs_backend(storage_backend):
        import zfs_backend as zb

        zb.recreate_zfs_clone(
            vg,
            master_lv,
            clone_lv,
            snapshot_name=snapshot_name,
            generation=generation,
            volmode=volmode,
            sync=sync,
            logger=logger,
            dry_run=dry_run,
        )
        return

    existing = nc.get_lv_info(vg, clone_lv)
    if existing is not None:
        if existing.is_open:
            raise nc.SafetyAbortError(
                f"Clone {vg}/{clone_lv} is still open (attr={existing.attr}); refusing lvremove."
            )
        if dry_run:
            logger.log(f"[DRY-RUN] Would run: lvremove -y {vg}/{clone_lv}")
        else:
            res = nc.run_capture(["lvremove", "-y", f"{vg}/{clone_lv}"], timeout=60)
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

    res = nc.run_capture(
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
    nc.udev_settle()


def refresh_single_clone(
    cfg: Any,
    clone_lv: str,
    logger: nc.RunLogger,
    rtslib_mod: Any = _UNSET_RTSLIB,
    configfs_root: Path = cs.DEFAULT_CONFIGFS_ROOT,
    defer_lio_save: bool = False,
    *,
    snapshot_name: str | None = None,
    generation: int = 0,
) -> nc.StepResult:
    """Refresh one LVM thin clone or ZFS ZVOL clone cleanly across LIO, tgt, or standalone."""
    resolved_rtslib = cs._import_rtslib() if rtslib_mod is _UNSET_RTSLIB else rtslib_mod
    is_dry_run = bool(getattr(cfg, "dry_run", False))
    backend = getattr(cfg, "storage_backend", None) or nc.resolve_default_storage_backend()
    is_zfs = nc.is_zfs_backend(backend)

    lease = cs.CloneServingQuiesce(
        cfg.vg,
        clone_lv,
        logger,
        rtslib_mod=resolved_rtslib,
        configfs_root=configfs_root,
        dry_run=is_dry_run,
        defer_lio_save=defer_lio_save,
        storage_backend=backend,
    )

    disconnect_cm: Any = nullcontext()
    if getattr(cfg, "disconnect_clients", False) and not is_dry_run:
        disconnect_cm = cs.CloneClientDisconnect(
            cfg.vg,
            clone_lv,
            logger,
            rtslib_mod=resolved_rtslib,
            configfs_root=configfs_root,
            storage_backend=backend,
        )

    lvm_err: Exception | None = None
    try:
        with disconnect_cm:
            with lease:
                if lease.skipped_reason is not None:
                    return nc.StepResult(clone_lv, "SKIPPED", lease.skipped_reason)
                if is_dry_run:
                    if lease.backend == "standalone":
                        if is_zfs:
                            recreate_thin_snapshot(
                                cfg.vg,
                                cfg.master_lv,
                                clone_lv,
                                logger,
                                dry_run=True,
                                storage_backend=backend,
                                snapshot_name=snapshot_name,
                                generation=generation,
                            )
                        else:
                            recreate_thin_snapshot(
                                cfg.vg, cfg.master_lv, clone_lv, logger, dry_run=True
                            )
                    return nc.StepResult(clone_lv, "DRY_RUN", lease.dry_run_detail or "")
                try:
                    if is_zfs:
                        recreate_thin_snapshot(
                            cfg.vg,
                            cfg.master_lv,
                            clone_lv,
                            logger,
                            dry_run=False,
                            storage_backend=backend,
                            snapshot_name=snapshot_name,
                            generation=generation,
                        )
                    else:
                        recreate_thin_snapshot(
                            cfg.vg, cfg.master_lv, clone_lv, logger, dry_run=False
                        )
                except Exception as exc:
                    lvm_err = exc
    except Exception as exc:
        if lvm_err is None:
            lvm_err = exc

    restore_errors = lease.restore_errors
    if lvm_err is not None:
        extra = f" (restore errors: {'; '.join(restore_errors)})" if restore_errors else ""
        return nc.StepResult(clone_lv, "FAILED", f"{lvm_err}{extra}")

    if restore_errors:
        prefix = "LIO" if lease.backend == "lio" else "tgt"
        return nc.StepResult(
            clone_lv,
            "FAILED",
            (
                f"Snapshot refreshed, but {prefix} restore failed: {'; '.join(restore_errors)}"
                if lease.backend == "lio"
                else f"tgt restore failed: {'; '.join(restore_errors)}"
            ),
        )

    if lease.backend == "lio":
        logger.log(
            f"[CLONE] Refreshed {cfg.vg}/{clone_lv} and re-attached LIO backstore(s) [{lease.detail_label}] cleanly."
        )
        return nc.StepResult(clone_lv, "OK", f"Refreshed & re-attached LIO ({lease.detail_label})")
    if lease.backend == "tgt":
        return nc.StepResult(clone_lv, "OK", "Refreshed & re-attached tgt LUN")

    if is_zfs:
        logger.log(f"[CLONE] Refreshed standalone ZFS ZVOL clone {cfg.vg}/{clone_lv}.")
        return nc.StepResult(clone_lv, "OK", "Refreshed ZFS ZVOL clone")
    logger.log(f"[CLONE] Refreshed standalone LVM thin snapshot {cfg.vg}/{clone_lv}.")
    return nc.StepResult(clone_lv, "OK", "Refreshed LVM thin snapshot")


def _clone_state_dir(cfg: Any) -> Path:
    explicit = getattr(cfg, "clone_state_dir", None)
    return Path(explicit) if explicit is not None else mcc.state_dir()


def _maintenance_state_dir(cfg: Any) -> Path:
    explicit = getattr(cfg, "maintenance_state_dir", None)
    return Path(explicit) if explicit is not None else mm.default_state_dir()


def refresh_all_clones(
    cfg: Any,
    logger: nc.RunLogger,
    defer_lio_save: bool = False,
    allow_dry_run_lio_open: bool = False,
    configfs_root: Path = cs.DEFAULT_CONFIGFS_ROOT,
) -> list[nc.StepResult]:
    """Verify master is quiescent and independently refresh all idle clones in `cfg.clones`."""
    backend = getattr(cfg, "storage_backend", None) or nc.resolve_default_storage_backend()
    is_zfs = nc.is_zfs_backend(backend)
    kind_label = "ZFS ZVOL" if is_zfs else "LVM thin"
    logger.log(f"=== [Clone Refresh] Refreshing {kind_label} clones: {', '.join(cfg.clones)} ===")
    state_base = _clone_state_dir(cfg)
    maintenance_state = _maintenance_state_dir(cfg)
    if mm.is_managed(mm.MASTER_TARGET, cfg.vg, maintenance_state):
        detail = "Master maintenance mount active; unmount it before refreshing clones"
        logger.log(f"[CLONE] SKIP all clones: {detail}.")
        return [nc.StepResult(clone_lv, "SKIPPED", detail) for clone_lv in cfg.clones]
    wr.recover_swapped_links_if_needed(cfg, logger, base=state_base)
    cs.verify_master_quiescent(cfg, allow_dry_run_lio_open=allow_dry_run_lio_open)

    force = bool(getattr(cfg, "force", False))
    discard = bool(getattr(cfg, "discard", False))
    is_dry_run = bool(getattr(cfg, "dry_run", False))

    # On ZFS, ensure one immutable master @gen_<N> snapshot for the whole batch
    batch_snapshot: str | None = None
    master_gen = 0
    if is_zfs:
        import zfs_backend as zb

        try:
            master_gen = int(mcc.get_master_state(state_base).get("master_gen", 0))
        except Exception:
            master_gen = 0
        master_ds = zb.zvol_dataset_name(cfg.vg, cfg.master_lv)
        batch_snapshot = zb.ensure_master_generation_snapshot(
            master_ds, generation=master_gen, logger=logger, dry_run=is_dry_run,
        )

    rtslib_mod = cs._import_rtslib()
    results: list[nc.StepResult] = []
    total_clones = len(cfg.clones)
    for idx, clone_lv in enumerate(cfg.clones, start=1):
        logger.log(f"[PROGRESS] clones {idx}/{total_clones} lv={clone_lv}")

        if mm.is_managed(clone_lv, cfg.vg, maintenance_state):
            detail = "Clone maintenance mount active; unmount it before refreshing"
            logger.log(f"[CLONE] SKIP {cfg.vg}/{clone_lv}: {detail}.")
            results.append(nc.StepResult(clone_lv, "SKIPPED", detail))
            continue

        if not force:
            if discard:
                if is_dry_run:
                    hold = mcc.get_hold(clone_lv, state_base)
                    if hold.get("exists"):
                        logger.log(
                            f"[DRY-RUN] Would discard review hold for {cfg.vg}/{clone_lv} "
                            "and refresh from master."
                        )
                elif mcc.clear_hold(clone_lv, state_base):
                    logger.log(
                        f"[CLONE] Discarding review hold for {cfg.vg}/{clone_lv} "
                        "and refreshing from master."
                    )
            else:
                hold = mcc.get_hold(clone_lv, state_base)
                if hold["active"]:
                    until = hold.get("hold_until_iso") or "unknown"
                    remaining = int(round(float(hold.get("remaining_sec") or 0.0)))
                    logger.log(
                        f"[CLONE] SKIP {cfg.vg}/{clone_lv}: change-review hold active until "
                        f"{until} (~{remaining}s remaining). Scan/merge or discard changes first."
                    )
                    results.append(
                        nc.StepResult(
                            clone_lv,
                            "SKIPPED",
                            f"Review hold active until {until}",
                        )
                    )
                    continue

        if is_zfs:
            result = refresh_single_clone(
                cfg,
                clone_lv,
                logger,
                rtslib_mod=rtslib_mod,
                configfs_root=configfs_root,
                defer_lio_save=defer_lio_save,
                snapshot_name=batch_snapshot,
                generation=master_gen,
            )
        else:
            result = refresh_single_clone(
                cfg,
                clone_lv,
                logger,
                rtslib_mod=rtslib_mod,
                configfs_root=configfs_root,
                defer_lio_save=defer_lio_save,
            )
        results.append(result)
        if result.status in {"OK", "DRY_RUN"} and not is_dry_run:
            # A successful refresh (including explicit force-refresh) replaces
            # the clone snapshot, so any pending review hold and stale change
            # report are obsolete. Record fresh clone lineage for smart auto-merge.
            mcc.clear_hold(clone_lv, state_base)
            mcc.clear_report(clone_lv, state_base)
            try:
                clone_info = nc.query_lv_info(cfg.vg, clone_lv, backend=backend)
                master_info = nc.query_lv_info(cfg.vg, cfg.master_lv, backend=backend)
                mcc.record_clone_lineage(
                    clone_lv,
                    clone_lv_uuid=(clone_info.lv_uuid if clone_info else ""),
                    master_lv_uuid=(master_info.lv_uuid if master_info else ""),
                    master_thin_id=(master_info.thin_id if master_info else None),
                    clone_thin_id=(clone_info.thin_id if clone_info else None),
                    base=state_base,
                )
            except Exception as exc:
                logger.log(f"[WARN] Could not record clone lineage for {clone_lv}: {exc}")

    # Opportunistic snapshot GC on ZFS once clones have moved to the new snapshot
    if is_zfs and not is_dry_run and any(r.status == "OK" for r in results):
        import zfs_backend as zb

        try:
            keep = int(getattr(cfg, "zfs_snap_keep", nc.resolve_default_zfs_snap_keep()))
            zb.gc_master_snapshots(
                zb.zvol_dataset_name(cfg.vg, cfg.master_lv),
                keep_recent=keep,
                logger=logger,
                dry_run=False,
            )
        except Exception as exc:
            logger.log(f"[ZFS][WARN] Post-refresh snapshot GC failed: {exc}")

    return results


def run_refresh(cfg: RefreshConfig, logger: nc.RunLogger) -> int:
    """Run standalone preflight, master iSCSI quiesce, idle clone refreshes, and summary."""
    start_ts = time.monotonic()
    tracker = getattr(logger, "_progress_tracker", None)
    owns_tracker = tracker is None and not cfg.dry_run
    if owns_tracker:
        tracker = nc.ProgressTracker(
            nc.progress_file_for_lock(cfg.lock_file),
            action="force-refresh",
            target_type="clones",
            target_id="clones",
            target_name="Refresh Idle Clones",
        )
        logger.set_progress_tracker(tracker)
        tracker.start("Starting thin-clone refresh...")
    finished_progress = False
    try:
        rc = _run_refresh_inner(cfg, logger, start_ts)
        if owns_tracker and tracker is not None:
            tracker.finish(
                "completed" if rc == 0 else "failed",
                message="Clone refresh complete" if rc == 0 else "Clone refresh failed",
                error=None if rc == 0 else "One or more clone refreshes failed",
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


def _run_refresh_inner(cfg: RefreshConfig, logger: nc.RunLogger, start_ts: float) -> int:
    logger.log(
        f"Starting LVM thin-clone refresh "
        f"(vg={cfg.vg}, master={cfg.master_lv}, clones={','.join(cfg.clones)}, "
        f"vm={cfg.vm_name}, dry_run={cfg.dry_run})"
    )

    if not cfg.clones:
        logger.log("[INFO] No clones configured; nothing to refresh.")
        return 0

    if not cfg.dry_run and os.geteuid() != 0:
        logger.log(
            "[ERROR] Must run as root (via sudo or systemd service) so LVM and iSCSI "
            "operations succeed."
        )
        return 1

    try:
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

    clone_results: list[nc.StepResult] = []
    had_fatal_error = False

    try:
        with cs.MasterIscsiQuiesce(cfg, logger) as master_iscsi:
            clone_results = refresh_all_clones(
                cfg,
                logger,
                defer_lio_save=master_iscsi.has_detached,
                allow_dry_run_lio_open=master_iscsi.dry_run_would_detach,
            )
            if any(r.status == "OK" for r in clone_results):
                master_iscsi.mark_lio_save_needed()
    except nc.SafetyAbortError as exc:
        logger.log(f"[ABORT] {exc}")
        return 1
    except Exception as exc:
        had_fatal_error = True
        logger.log(f"[ERROR] Clone refresh aborted: {exc}")
        if not clone_results:
            for c in cfg.clones:
                clone_results.append(nc.StepResult(c, "FAILED", str(exc)))

    try:
        nc.check_thinpool_headroom(cfg, logger)
    except nc.SafetyAbortError as exc:
        logger.log(f"[WARN] Post-run thin pool warning: {exc}")

    elapsed = int(time.monotonic() - start_ts)
    logger.log("============== REFRESH SUMMARY ==============")
    for r in clone_results:
        logger.log(f"  Clone   | {r.name:<14} | {r.status:<8} | {r.detail}")
    logger.log(f"Finished in {elapsed}s.")
    logger.log("=============================================")

    any_failed = had_fatal_error or any(r.status == "FAILED" for r in clone_results)
    return 1 if any_failed else 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser():
    import argparse

    parser = argparse.ArgumentParser(
        description=(
            "Safely refresh idle LVM/iSCSI thin clones from lv_game_master "
            "(skips clones with active client sessions)."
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
        help=f"LVM volume group or ZFS pool/dataset prefix (default: NAS_VG / NAS_ZFS_POOL or {nc.DEFAULT_VG})",
    )
    parser.add_argument(
        "--master-lv",
        default=nc.resolve_default_master_lv(),
        help=f"Master thin LV name (default: NAS_MASTER_LV or {nc.DEFAULT_MASTER_LV})",
    )
    parser.add_argument(
        "--thinpool",
        default=nc.resolve_default_thinpool_lv(),
        help=f"Thin pool LV name for free-space guard (default: NAS_THINPOOL_LV or {nc.DEFAULT_THINPOOL_LV})",
    )
    parser.add_argument(
        "--clones",
        default=nc.resolve_default_clones_csv(),
        help=f"Comma-separated thin clone LV names to refresh (default: NAS_CLONES or {','.join(nc.DEFAULT_CLONES)})",
    )
    parser.add_argument(
        "--mount-dir",
        default=nc.resolve_default_mount_dir(),
        help=f"Host mountpoint checked for master quiescence (default: NAS_MOUNT_DIR or {nc.DEFAULT_MOUNT_DIR})",
    )
    parser.add_argument(
        "--vm-name",
        default=nc.resolve_default_vm_name(),
        help=f"Incus VM name checked before refreshing (default: NAS_VM_NAME or {nc.DEFAULT_VM_NAME})",
    )
    parser.add_argument(
        "--run-as",
        default=nc.resolve_default_run_as(),
        help="Non-root Linux user for Incus queries (default: from .env NAS_RUN_AS_USER / auto-detected)",
    )
    parser.add_argument(
        "--max-pool-data-pct",
        type=float,
        default=nc.DEFAULT_MAX_POOL_DATA_PCT,
        help=f"Abort if thin pool Data%% >= threshold (default: {nc.DEFAULT_MAX_POOL_DATA_PCT})",
    )
    parser.add_argument(
        "--max-pool-meta-pct",
        type=float,
        default=nc.DEFAULT_MAX_POOL_META_PCT,
        help=f"Abort if thin pool Meta%% >= threshold (default: {nc.DEFAULT_MAX_POOL_META_PCT})",
    )
    parser.add_argument(
        "--lock-file",
        default=nc.DEFAULT_LOCK_FILE,
        help=f"Shared exclusive lock file path (default: {nc.DEFAULT_LOCK_FILE})",
    )
    parser.add_argument(
        "--log-dir",
        default=str(SCRIPT_DIR / "logs"),
        help=f"Directory for timestamped refresh logs (default: {SCRIPT_DIR / 'logs'})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check preconditions, LVM state, VM state, and iSCSI sessions without modifying anything",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Refresh even if a change-review hold is active (explicit force-refresh)",
    )
    parser.add_argument(
        "--discard",
        action="store_true",
        help=(
            "Discard any change-review hold for the selected clones and refresh them, "
            "disconnecting an active client first if needed"
        ),
    )
    parser.add_argument(
        "--disconnect-clients",
        action="store_true",
        help=(
            "Disconnect active iSCSI clients from selected clones before refreshing "
            "and re-enable serving afterwards (explicit force-refresh)"
        ),
    )
    parser.add_argument(
        "--state-dir",
        default=str(mcc.state_dir()),
        help=f"Clone change/hold state directory (default: {mcc.state_dir()})",
    )
    parser.add_argument(
        "--maintenance-state-dir",
        default=str(mm.default_state_dir()),
        help=(
            "Maintenance mount state directory; managed clones/master are skipped "
            f"(default: {mm.default_state_dir()})"
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    clones = tuple(c.strip() for c in args.clones.split(",") if c.strip())
    invalid = [c for c in clones if not mcc.valid_clone_name(c)]
    if invalid:
        parser.error(f"Invalid clone LV name(s): {', '.join(invalid)}")

    cfg = RefreshConfig(
        vg=args.vg,
        master_lv=args.master_lv,
        thinpool_lv=args.thinpool,
        clones=clones,
        mount_dir=Path(args.mount_dir),
        vm_name=args.vm_name,
        run_as_user=args.run_as,
        lock_file=Path(args.lock_file),
        log_dir=Path(args.log_dir),
        max_pool_data_pct=args.max_pool_data_pct,
        max_pool_meta_pct=args.max_pool_meta_pct,
        dry_run=args.dry_run,
        force=args.force,
        discard=args.discard,
        disconnect_clients=args.disconnect_clients or args.discard,
        clone_state_dir=Path(args.state_dir),
        maintenance_state_dir=Path(args.maintenance_state_dir),
        storage_backend=args.storage_backend,
    )

    lock = nc.ExclusiveLock(cfg.lock_file)
    if not lock.acquire():
        print(
            f"[INFO] Another nas-game-updater/refresh run holds {lock.active_path}. Skipping overlapping run.",
            flush=True,
        )
        return 0

    logger = nc.RunLogger(
        cfg.log_dir,
        retention=cfg.log_retention,
        owner_user=cfg.run_as_user,
        file_prefix="refresh",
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
        return run_refresh(cfg, logger)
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
