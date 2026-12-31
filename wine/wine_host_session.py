#!/usr/bin/env python3
"""
Host Orchestrator for Headless Wine FC Online Setup, Import & Updates
=====================================================================
Wraps `wine/fco_update_wine.py` with the full `nas_updater` safety pipeline:
  1. Acquires the exclusive updater lock (`/run/lock/nas-game-updater.lock`).
  2. Verifies maintenance mounts are inactive and `tiny10` VM is quiescent.
  3. Quiesces LIO iSCSI exposure on `lv_game_master` and safely mounts it
     at `/mnt/game_master` (via `MasterVolumeMount`, swapping Windows junctions).
  4. Prepares `/run/nas-game-updater/` owned by `NAS_RUN_AS_USER` and executes
     `fco_update_wine.py` as `NAS_RUN_AS_USER` (streaming logs to Cockpit).
  5. Bumps master generation on changes (`exit 20` or `setup` sync) and
     cleanly unmounts/restores iSCSI even on `SIGTERM` / `SIGINT`.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import signal
import stat
import sys

if os.geteuid() == 0:
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

import clone_serving as cs
import merge_clone_changes as mcc
import nas_common as nc
import update_all_games as uag

RUNTIME_DIR = Path("/run/nas-game-updater")


def ensure_runtime_dir_for_user(
    runtime_dir: Path,
    run_as_user: str,
    logger: nc.RunLogger | None = None,
) -> Path | None:
    """Create `runtime_dir` (0755) without following symlinks and chown to `run_as_user`."""
    try:
        if runtime_dir.is_symlink():
            if logger:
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
                st = os.fstat(fd)
                if stat.S_ISDIR(st.st_mode):
                    os.fchown(fd, uid, gid)
                    os.fchmod(fd, 0o755)
            finally:
                os.close(fd)
        return runtime_dir
    except OSError as exc:
        if logger:
            logger.log(f"[WARN] Could not prepare runtime directory {runtime_dir}: {exc}")
        return None


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safely mount lv_game_master and run FCO Wine setup, import, export, or update."
    )
    parser.add_argument(
        "--mode",
        choices=("setup", "import", "export", "update"),
        default="setup",
        help="Wine operation mode (default: setup)",
    )
    parser.add_argument("--vg", default=nc.resolve_default_vg())
    parser.add_argument("--master-lv", default=nc.resolve_default_master_lv())
    parser.add_argument("--thinpool", default=nc.resolve_default_thinpool_lv())
    parser.add_argument("--clones", default=nc.resolve_default_clones_csv())
    parser.add_argument("--mount-dir", default=nc.resolve_default_mount_dir())
    parser.add_argument("--vm-name", default=nc.resolve_default_vm_name())
    parser.add_argument("--run-as", default=nc.resolve_default_run_as())
    parser.add_argument("--storage-backend", default=nc.resolve_default_storage_backend())
    parser.add_argument("--lock-file", default=nc.DEFAULT_LOCK_FILE)
    parser.add_argument("--lock-wait", type=float, default=0.0)
    parser.add_argument("--log-dir", default=str(SCRIPT_DIR))
    parser.add_argument("--runtime", default=nc.resolve_env_value("FCO_WINE_RUNTIME", "auto"))
    parser.add_argument("--prefix", default=nc.resolve_env_value("FCO_WINE_PREFIX", ""))
    parser.add_argument("--proton-dir", default=nc.resolve_env_value("FCO_PROTON_DIR", ""))
    parser.add_argument("--umu-bin", default=nc.resolve_env_value("FCO_UMU_BIN", ""))
    parser.add_argument("--wine-bin", default=nc.resolve_env_value("FCO_WINE_BIN", ""))
    parser.add_argument("--region", default=nc.resolve_env_value("FCO_GARENA_REGION", "VN"))
    parser.add_argument("--installer", default="")
    parser.add_argument("--vnc-port", type=int, default=None)
    parser.add_argument("--novnc-port", type=int, default=None)
    parser.add_argument("--vnc-bind", default="")
    parser.add_argument("--allow-vnc-input", action="store_true")
    parser.add_argument("--record-setup", action="store_true")
    parser.add_argument("--no-record", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def _action_metadata(mode: str) -> tuple[str, str, str]:
    if mode == "setup":
        return "fco-wine-setup", "FC Online (Wine Setup)", "Starting interactive Garena Wine desktop..."
    if mode == "import":
        return "fco-wine-import", "FC Online (Import Metadata)", "Importing Garena metadata to Wine prefix..."
    if mode == "export":
        return "fco-wine-export", "FC Online (Export Metadata)", "Exporting Garena metadata to master drive..."
    return "force-update", "FC Online (Wine)", "Starting FC Online Wine update..."


def run_host_session(args: argparse.Namespace, logger: nc.RunLogger) -> int:
    wine_script = SCRIPT_DIR / "fco_update_wine.py"
    if not wine_script.is_file():
        logger.log(f"[ERROR] Missing Wine runner script: {wine_script}")
        return 1

    clones = tuple(c.strip() for c in str(args.clones).split(",") if c.strip()) or nc.DEFAULT_CLONES
    cfg = uag.OrchestratorConfig(
        repo_dir=REPO_DIR,
        vg=args.vg,
        master_lv=args.master_lv,
        thinpool_lv=args.thinpool,
        clones=clones,
        mount_dir=Path(args.mount_dir),
        vm_name=args.vm_name,
        run_as_user=args.run_as,
        lock_file=Path(args.lock_file),
        log_dir=Path(args.log_dir),
        run_hoyo=False,
        run_steam=False,
        run_fco=True,
        run_clones=False,
        run_fstrim=(args.mode in ("setup", "update")),
        dry_run=bool(args.dry_run),
        storage_backend=args.storage_backend,
        fco_backend="wine",
    )

    if not cfg.dry_run and os.geteuid() != 0:
        logger.log(
            "[ERROR] Must run as root (via sudo or Cockpit) so LVM, mount, and iSCSI "
            f"operations succeed. Wine runs unprivileged as '{cfg.run_as_user}'."
        )
        return 1

    try:
        if not cfg.dry_run:
            import maintenance_mount as mm

            if mm.is_managed(
                mm.MASTER_TARGET,
                cfg.vg,
                cfg.maintenance_state_dir,
                master_lv=cfg.master_lv,
            ):
                raise nc.SafetyAbortError(
                    f"Master volume {cfg.vg}/{cfg.master_lv} is maintenance-mounted on the host. "
                    "Unmount the maintenance mount before starting an FCO Wine session."
                )
        nc.check_thinpool_headroom(cfg, logger)
        vm_state = nc.get_incus_vm_state(cfg.vm_name, cfg.run_as_user)
        logger.log(f"[PREFLIGHT] Incus VM '{cfg.vm_name}' state: {vm_state}")
        if not nc.is_vm_quiescent_state(vm_state):
            raise nc.SafetyAbortError(
                f"VM '{cfg.vm_name}' is '{vm_state}' (expected 'STOPPED' or absent). Aborting."
            )
    except nc.SafetyAbortError as exc:
        logger.log(f"[ABORT] {exc}")
        return 1

    if cfg.dry_run:
        logger.log(
            f"[DRY-RUN] Would mount {cfg.master_dev_path} -> {cfg.mount_dir} and run "
            f"fco_update_wine.py --mode {args.mode} as {cfg.run_as_user}"
        )
        return 0

    wine_args: list[str] = [
        sys.executable or "/usr/bin/python3",
        str(wine_script),
        "--mode",
        args.mode,
        "--game-mount",
        str(cfg.mount_dir),
        "--changed-exit-code",
        str(uag.CHANGED_EXIT_CODE),
    ]
    if args.runtime:
        wine_args.extend(["--runtime", args.runtime])
    if args.prefix:
        wine_args.extend(["--prefix", args.prefix])
    if args.proton_dir:
        wine_args.extend(["--proton-dir", args.proton_dir])
    if args.umu_bin:
        wine_args.extend(["--umu-bin", args.umu_bin])
    if args.wine_bin:
        wine_args.extend(["--wine-bin", args.wine_bin])
    if args.region:
        wine_args.extend(["--region", args.region])
    if args.installer:
        wine_args.extend(["--installer", args.installer])
    if args.vnc_port is not None:
        wine_args.extend(["--vnc-port", str(args.vnc_port)])
    if args.novnc_port is not None:
        wine_args.extend(["--novnc-port", str(args.novnc_port)])
    if args.vnc_bind:
        wine_args.extend(["--vnc-bind", args.vnc_bind])
    if args.allow_vnc_input:
        wine_args.append("--allow-vnc-input")
    if args.record_setup:
        wine_args.append("--record-setup")
    if args.no_record:
        wine_args.append("--no-record")

    rt_dir = ensure_runtime_dir_for_user(RUNTIME_DIR, cfg.run_as_user, logger=logger)
    if rt_dir is not None:
        wine_args.extend(
            [
                "--live-frame",
                str(rt_dir / "fco_live.jpg"),
                "--session-file",
                str(rt_dir / "fco_wine_session.json"),
                "--status-log",
                str(rt_dir / "fco_wine_status.log"),
            ]
        )

    is_zfs = nc.is_zfs_backend(getattr(cfg, "storage_backend", None))
    changed = False
    with cs.MasterIscsiQuiesce(cfg, logger):
        if is_zfs:
            import zfs_backend as zb

            zb.create_pre_mutation_snapshot(
                zb.zvol_dataset_name(cfg.vg, cfg.master_lv),
                tag="pre-fco-wine",
                logger=logger,
                dry_run=False,
            )

        mount_mgr = uag.MasterVolumeMount(cfg, logger)
        with mount_mgr as mnt:
            extra_env = {"PYTHONUNBUFFERED": "1"}
            cmd, env = nc.build_user_command(
                wine_args,
                run_as_user=cfg.run_as_user,
                extra_env=extra_env,
            )
            grace = 240.0 if args.mode == "setup" else 120.0
            term_info: dict[str, object] = {}
            try:
                rc = nc.run_streaming(
                    cmd,
                    logger,
                    prefix="[FCO]",
                    env=env,
                    term_grace_sec=grace,
                    termination_info=term_info,
                )
            except (SystemExit, KeyboardInterrupt) as exc:
                if args.mode != "setup":
                    raise
                if isinstance(exc, SystemExit) and isinstance(exc.code, int) and exc.code < 128 and exc.code != 0:
                    raise
                if term_info.get("killed"):
                    logger.log(
                        "[WARN] Setup session had to be killed before its cleanup finished; "
                        "skipping successful generation bump."
                    )
                    rc = 143
                else:
                    child_rc = term_info.get("returncode")
                    if isinstance(child_rc, int) and child_rc != 0:
                        logger.log(
                            f"[WARN] Setup session exited with code {child_rc} during interrupt; "
                            "not marking cleanup as successful."
                        )
                        rc = child_rc
                    else:
                        logger.log(
                            "[*] Setup session interrupted; saving flushed changes and unmounting cleanly..."
                        )
                        rc = 0
            if rc == uag.CHANGED_EXIT_CODE or (args.mode in ("setup", "export") and rc == 0):
                changed = True
                try:
                    mcc.bump_master_generation(
                        getattr(cfg, "clone_state_dir", None),
                        updated_by=f"updater:fco:{args.mode}",
                        scope_ids=("fco:core",),
                        path_prefixes=("fco",),
                    )
                except Exception as exc:
                    logger.log(f"[WARN] Could not bump master gen for FCO: {exc}")
            elif rc != 0:
                if hasattr(mount_mgr, "skip_fstrim_reason"):
                    mount_mgr.skip_fstrim_reason = "fco wine command failed"
                return rc
            elif hasattr(mount_mgr, "skip_fstrim_reason"):
                mount_mgr.skip_fstrim_reason = "no game files changed"

    if is_zfs and changed:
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

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    lock = nc.ExclusiveLock(Path(args.lock_file))
    if args.lock_wait != 0:
        acquired = lock.acquire()
        if not acquired:
            acquired = lock.acquire(timeout=args.lock_wait)
    else:
        acquired = lock.acquire()

    if not acquired:
        print(
            f"[ERROR] Another nas-game-updater run holds {lock.active_path or args.lock_file}.",
            flush=True,
        )
        return 1

    logger = nc.RunLogger(
        Path(args.log_dir),
        retention=nc.DEFAULT_LOG_RETENTION,
        owner_user=args.run_as,
        file_prefix=f"fco-wine-{args.mode}",
    )
    action, target_name, start_msg = _action_metadata(args.mode)
    tracker = None
    if not args.dry_run:
        tracker = nc.ProgressTracker(
            nc.progress_file_for_lock(args.lock_file),
            action=action,
            target_type="fco",
            target_id="fco",
            target_name=target_name,
            unit=uag.detect_systemd_unit(),
        )
        logger.set_progress_tracker(tracker)
        tracker.start(start_msg)

    prev_sigterm = signal.getsignal(signal.SIGTERM)

    def _on_term(signum, _frame):  # pragma: no cover - signal path
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _on_term)
    finished_progress = False
    try:
        logger.open()
        rc = run_host_session(args, logger)
        if tracker is not None:
            tracker.finish(
                "completed" if rc == 0 else "failed",
                message="Completed" if rc == 0 else f"Failed (exit {rc})",
                error=None if rc == 0 else f"Exit code {rc}",
            )
            finished_progress = True
        return rc
    except (SystemExit, KeyboardInterrupt):
        if tracker is not None and not finished_progress:
            tracker.finish("cancelled", message="Cancelled by user")
            finished_progress = True
        raise
    except Exception as exc:
        logger.log(f"[ERROR] Host session error: {exc}")
        if tracker is not None and not finished_progress:
            tracker.finish("failed", error=str(exc))
            finished_progress = True
        return 1
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        logger.set_progress_tracker(None)
        logger.close()
        lock.release()


if __name__ == "__main__":
    sys.exit(main())
