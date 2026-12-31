"""Sync, update, predownload, extraction, install, and uninstall orchestration engine."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
from typing import Callable, TextIO

from .api import (
    SAFE_HOYO_ID_RE,
    SAFE_HOYO_TAG_RE,
    BranchInfo,
    HoyoApiClient,
    HoyoApiError,
    RemoteGameCatalogEntry,
    classify_sophon_manifests,
)
from .backends import BackendError, SophonBackend
from .scanner import (
    CACHE_DIRNAME,
    DEFAULT_AUDIO_LANG,
    InstalledGame,
    PredownloadState,
    _is_within_dir,
    clear_predownload_state,
    normalize_audio_langs,
    read_game_meta,
    refresh_armed_marker,
    save_predownload_state,
    scan_installed_games,
    write_game_meta,
    write_incomplete_game_meta,
    write_or_update_config_ini,
)


def _version_tuple(raw: str) -> tuple[int, ...] | None:
    """Parse dotted numeric version like '5.5.0' into a comparable int tuple."""
    cleaned = str(raw or "").strip().lstrip("vV")
    if not cleaned:
        return None
    parts = cleaned.split(".")
    if not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def _is_remote_newer(remote_ver: str, local_ver: str) -> bool:
    """Return True when remote_ver > local_ver (or differs when non-numeric), avoiding stale-CDN downgrades."""
    if not remote_ver or remote_ver == local_ver:
        return False
    if not local_ver:
        return True
    r_tup = _version_tuple(remote_ver)
    l_tup = _version_tuple(local_ver)
    if r_tup is not None and l_tup is not None:
        max_len = max(len(r_tup), len(l_tup))
        r_pad = r_tup + (0,) * (max_len - len(r_tup))
        l_pad = l_tup + (0,) * (max_len - len(l_tup))
        return r_pad > l_pad
    return remote_ver != local_ver

# Exit codes (aligned with steam-library-updater conventions for NAS LVM/iSCSI wrappers)
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_ACTION_NEEDED = 10


class GameAction(str, Enum):
    NOT_INSTALLED = "NOT_INSTALLED"
    UP_TO_DATE = "UP_TO_DATE"
    EXTRACT_PREDOWNLOAD = "EXTRACT_PREDOWNLOAD"   # Maintenance started & predownload is cached!
    UPDATE_AVAILABLE = "UPDATE_AVAILABLE"         # Live version > local version
    PREDOWNLOAD_AVAILABLE = "PREDOWNLOAD_AVAIL"   # Predownload open & not yet cached
    PREDOWNLOAD_STAGED = "PREDOWNLOAD_READY"      # Predownload cached, waiting for maintenance


@dataclass
class GameStatusPlan:
    catalog: RemoteGameCatalogEntry
    installed: InstalledGame | None
    action: GameAction
    detail: str

    @property
    def needs_sync_work(self) -> bool:
        return self.action in (
            GameAction.EXTRACT_PREDOWNLOAD,
            GameAction.UPDATE_AVAILABLE,
            GameAction.PREDOWNLOAD_AVAILABLE,
        )


class FileLock:
    """Non-blocking exclusive flock guard preventing overlapping cron runs."""

    def __init__(self, games_root: Path) -> None:
        self.games_root = games_root
        digest = hashlib.sha1(str(games_root.resolve()).encode("utf-8")).hexdigest()[:12]
        self._preferred_lock = games_root / ".hoyo_updater.lock"
        uid = os.getuid() if hasattr(os, "getuid") else 0
        self._fallback_lock = Path(f"/tmp/hoyo_sophon_nas_{uid}_{digest}.lock")
        # Choose a stable lock location at construction time so concurrent runs
        # cannot pick different lock files while games_root is being created.
        self.lock_path = (
            self._preferred_lock if games_root.parent.exists() else self._fallback_lock
        )
        self._fp: TextIO | None = None

    def acquire(self) -> FileLock:
        """Acquire exclusive non-blocking flock, creating games_root when parent is writable."""
        import errno

        if self.lock_path == self._preferred_lock and not self.games_root.is_dir():
            if self.games_root.parent.exists():
                try:
                    self.games_root.mkdir(parents=True, exist_ok=True)
                except OSError:
                    self.lock_path = self._fallback_lock
            else:
                self.lock_path = self._fallback_lock

        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.lock_path, flags, 0o600)
        except OSError as exc:
            if (
                self.lock_path == self._preferred_lock
                and exc.errno in (errno.EACCES, errno.EROFS, errno.EPERM, errno.ENOENT, errno.ENOTDIR)
            ):
                self.lock_path = self._fallback_lock
                try:
                    fd = os.open(self._fallback_lock, flags, 0o600)
                except OSError as fb_exc:
                    if fb_exc.errno == errno.ELOOP:
                        raise
                    raise RuntimeError(
                        f"Could not open fallback lock file {self._fallback_lock}: {fb_exc}"
                    ) from fb_exc
            elif self.lock_path == self._fallback_lock and exc.errno != errno.ELOOP:
                raise RuntimeError(
                    f"Could not open fallback lock file {self._fallback_lock}: {exc}"
                ) from exc
            else:
                raise
        fp = os.fdopen(fd, "a+")
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            fp.close()
            raise RuntimeError(
                f"Another hoyo_nas_updater instance is already running ({self.lock_path})"
            ) from exc
        self._fp = fp
        return self

    def release(self) -> None:
        """Release held flock and close lock descriptor."""
        if self._fp is not None:
            try:
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            finally:
                try:
                    self._fp.close()
                except OSError:
                    pass
                self._fp = None

    def __enter__(self) -> FileLock:
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


class HoyoNasEngine:
    """Core state-machine coordinator for NAS HoYoPlay game management."""

    def __init__(
        self,
        games_root: Path,
        api: HoyoApiClient,
        regions: list[str] | None = None,
        staging_reflink: bool = False,
    ) -> None:
        self.games_root = games_root
        self.api = api
        self.regions = regions or ["OSREL"]
        self.staging_reflink = staging_reflink

    def build_status_plans(
        self,
        only_biz: set[str] | None = None,
    ) -> list[GameStatusPlan]:
        """Fetch live HoYoPlay catalog and compute status/action for every game."""
        catalog = self.api.fetch_catalog(regions=self.regions)
        installed_map = scan_installed_games(self.games_root, catalog)

        only_norm = {x.strip().lower() for x in only_biz if x.strip()} if only_biz else None
        plans: list[GameStatusPlan] = []
        for entry in catalog:
            if only_norm and not (
                {entry.biz.lower(), entry.short_id.lower(), entry.game_id.lower()} & only_norm
            ):
                continue

            inst = installed_map.get(entry.biz)
            main_b = entry.main_branch
            pre_b = entry.pre_download_branch
            assert main_b is not None

            if inst is None:
                plans.append(
                    GameStatusPlan(
                        catalog=entry,
                        installed=None,
                        action=GameAction.NOT_INSTALLED,
                        detail=f"Available v{main_b.tag}",
                    )
                )
                continue

            local_ver = inst.local_version
            pre_state = inst.predownload

            # Case 1: Server live version is newer than local installed version!
            if _is_remote_newer(main_b.tag, local_ver):
                if (
                    pre_state is not None
                    and pre_state.status == "ready"
                    and pre_state.target_version == main_b.tag
                    and (not pre_state.from_version or pre_state.from_version == local_ver)
                    and set(pre_state.audio_langs) >= set(inst.audio_langs)
                ):
                    plans.append(
                        GameStatusPlan(
                            catalog=entry,
                            installed=inst,
                            action=GameAction.EXTRACT_PREDOWNLOAD,
                            detail=f"Maintenance live! Ready to extract cached v{main_b.tag} (from v{local_ver})",
                        )
                    )
                else:
                    plans.append(
                        GameStatusPlan(
                            catalog=entry,
                            installed=inst,
                            action=GameAction.UPDATE_AVAILABLE,
                            detail=f"Update immediately: v{local_ver} -> v{main_b.tag}",
                        )
                    )
                continue

            # Case 2: Local version is up-to-date (or ahead of stale CDN) -> check if predownload is available!
            if pre_b is not None and pre_b.tag and _is_remote_newer(pre_b.tag, local_ver):
                if (
                    pre_state is not None
                    and pre_state.status == "ready"
                    and pre_state.target_version == pre_b.tag
                    and (not pre_state.from_version or pre_state.from_version == local_ver)
                    and set(pre_state.audio_langs) >= set(inst.audio_langs)
                ):
                    plans.append(
                        GameStatusPlan(
                            catalog=entry,
                            installed=inst,
                            action=GameAction.PREDOWNLOAD_STAGED,
                            detail=f"v{pre_b.tag} predownloaded; waiting for server maintenance",
                        )
                    )
                else:
                    plans.append(
                        GameStatusPlan(
                            catalog=entry,
                            installed=inst,
                            action=GameAction.PREDOWNLOAD_AVAILABLE,
                            detail=f"Predownload available: v{local_ver} -> v{pre_b.tag}",
                        )
                    )
                continue

            # Case 3: Fully up-to-date and no predownload active
            plans.append(
                GameStatusPlan(
                    catalog=entry,
                    installed=inst,
                    action=GameAction.UP_TO_DATE,
                    detail=f"Up to date (v{local_ver})",
                )
            )

        return plans

    def _default_target_dir_for_new_install(self, entry: RemoteGameCatalogEntry) -> Path:
        """Place new installs in <games_root>/games/<dir> if HoYoPlay layout exists, else <games_root>/<dir>."""
        if (self.games_root / "games").is_dir():
            cand = self.games_root / "games" / entry.default_install_dir
        else:
            cand = self.games_root / entry.default_install_dir
        root_resolved = self.games_root.resolve()
        if not _is_within_dir(root_resolved, cand):
            raise ValueError(
                f"Refusing unsafe install directory {cand}: escapes {root_resolved}"
            )
        return cand

    def _resolve_manifest_packages(
        self,
        entry: RemoteGameCatalogEntry,
        branch: BranchInfo,
    ) -> tuple[list[str], list[str]]:
        """Return (core_packages, available_voice_packages) for a game branch via Sophon getBuild."""
        cache = getattr(self, "_manifest_pkg_cache", None)
        if cache is None:
            cache = {}
            self._manifest_pkg_cache = cache
        cache_key = (entry.region, branch.branch, branch.package_id, branch.tag)
        if cache_key in cache:
            return cache[cache_key]
        try:
            manifests = self.api.fetch_sophon_build(entry.region, branch)
            result = classify_sophon_manifests(manifests, entry.biz)
            if manifests:
                cache[cache_key] = result
            return result
        except HoyoApiError:
            return classify_sophon_manifests([], entry.biz)

    @staticmethod
    def _select_active_langs_for_installed(
        entry: RemoteGameCatalogEntry,
        installed_langs: list[str],
        avail_voices: list[str],
    ) -> list[str]:
        """Keep installed voice packs supported by the game without dropping them on partial/fallback manifests."""
        if not entry.supports_voice_packs:
            return []
        if not avail_voices:
            return []
        avail_set = {v.lower() for v in avail_voices}
        matched = [l for l in installed_langs if l.lower() in avail_set]
        return matched if matched else list(installed_langs)

    @staticmethod
    def _effective_audio_langs(
        entry: RemoteGameCatalogEntry,
        requested_langs: list[str],
        avail_voices: list[str],
        log_cb: Callable[[str], None] | None = None,
    ) -> list[str]:
        """Resolve valid voice packs for a game, skipping voice packs for bundled-audio titles (e.g. bh3)."""
        if not avail_voices or not entry.supports_voice_packs:
            if requested_langs and log_cb:
                log_cb(
                    f"[{entry.biz}] {entry.name} bundles audio inside core packages; "
                    "skipping separate voice-pack selection."
                )
            return []

        langs = normalize_audio_langs(requested_langs) or [DEFAULT_AUDIO_LANG]
        avail_set = {v.lower() for v in avail_voices}
        invalid = [l for l in langs if l not in avail_set]
        if invalid:
            raise BackendError(
                f"Voice pack(s) {invalid} not available for {entry.name} "
                f"(available: {', '.join(avail_voices)})"
            )
        return langs

    def execute_plan(
        self,
        plan: GameStatusPlan,
        backend: SophonBackend,
        log_cb: Callable[[str], None],
    ) -> None:
        """Execute the pending action (extract predownload, live update, or predownload) for one game."""
        entry = plan.catalog
        inst = plan.installed
        if inst is None:
            return

        main_b = entry.main_branch
        pre_b = entry.pre_download_branch
        assert main_b is not None

        if plan.action == GameAction.EXTRACT_PREDOWNLOAD:
            assert inst.predownload is not None
            cache_dir = inst.predownload.cache_dir
            core_pkgs, avail_voices = self._resolve_manifest_packages(entry, main_b)
            active_langs = self._select_active_langs_for_installed(entry, inst.audio_langs, avail_voices)
            # Mark predownload as 'extracting' before mutating payload/game_dir so an interrupted
            # extraction never trusts a half-consumed payload_dir on the next watcher tick.
            extracting_state = PredownloadState(
                biz=inst.predownload.biz,
                from_version=inst.predownload.from_version,
                target_version=inst.predownload.target_version,
                branch_package_id=inst.predownload.branch_package_id,
                audio_langs=list(inst.predownload.audio_langs),
                backend=inst.predownload.backend,
                status="extracting",
                cache_dir=cache_dir,
            )
            save_predownload_state(self.games_root, extracting_state)
            log_cb(
                f"==> [{entry.name}] Server maintenance detected (main={main_b.tag})! "
                f"Extracting predownloaded update {inst.local_version} -> {main_b.tag}..."
            )
            self._run_with_optional_staging(
                inst.install_path,
                lambda target_dir: (
                    backend.extract_predownload(
                        entry=entry,
                        main_branch=main_b,
                        from_version=inst.local_version,
                        audio_langs=active_langs,
                        game_dir=target_dir,
                        cache_dir=cache_dir,
                        log_cb=log_cb,
                        core_packages=core_pkgs,
                    ),
                    write_or_update_config_ini(target_dir, main_b.tag, entry.biz),
                    write_game_meta(target_dir, entry, active_langs),
                ),
                log_cb=log_cb,
            )
            clear_predownload_state(self.games_root, entry.biz)
            log_cb(f"==> [{entry.name}] Successfully extracted & updated to v{main_b.tag}!")

        elif plan.action == GameAction.UPDATE_AVAILABLE:
            # Clean any outdated/mismatched predownload cache first
            if inst.predownload is not None and inst.predownload.target_version != main_b.tag:
                clear_predownload_state(self.games_root, entry.biz)

            core_pkgs, avail_voices = self._resolve_manifest_packages(entry, main_b)
            active_langs = self._select_active_langs_for_installed(entry, inst.audio_langs, avail_voices)
            audio_note = ", ".join(active_langs) if active_langs else "bundled"
            cache_dir = self.games_root / CACHE_DIRNAME / entry.biz / main_b.tag
            log_cb(
                f"==> [{entry.name}] Updating immediately: v{inst.local_version} -> v{main_b.tag} "
                f"(core: {', '.join(core_pkgs)} | audio: {audio_note})..."
            )
            self._run_with_optional_staging(
                inst.install_path,
                lambda target_dir: (
                    backend.update_live(
                        entry=entry,
                        main_branch=main_b,
                        from_version=inst.local_version,
                        audio_langs=active_langs,
                        game_dir=target_dir,
                        cache_dir=cache_dir,
                        log_cb=log_cb,
                        core_packages=core_pkgs,
                    ),
                    write_or_update_config_ini(target_dir, main_b.tag, entry.biz),
                    write_game_meta(target_dir, entry, active_langs),
                ),
                log_cb=log_cb,
            )
            clear_predownload_state(self.games_root, entry.biz)
            log_cb(f"==> [{entry.name}] Successfully updated to v{main_b.tag}!")

            # If a predownload for the NEXT version is already live, download it immediately too
            if pre_b is not None and pre_b.tag and _is_remote_newer(pre_b.tag, main_b.tag):
                updated_inst = InstalledGame(
                    biz=inst.biz,
                    region=inst.region,
                    game_id=inst.game_id,
                    name=inst.name,
                    install_path=inst.install_path,
                    local_version=main_b.tag,
                    audio_langs=list(active_langs),
                    predownload=None,
                )
                followup = GameStatusPlan(
                    catalog=entry,
                    installed=updated_inst,
                    action=GameAction.PREDOWNLOAD_AVAILABLE,
                    detail=f"Predownload available: v{main_b.tag} -> v{pre_b.tag}",
                )
                try:
                    self.execute_plan(followup, backend, log_cb)
                except (BackendError, HoyoApiError, OSError, RuntimeError) as exc:
                    log_cb(
                        f"[WARN] Live update succeeded, but follow-up pre-download failed "
                        f"(will retry next run): {exc}"
                    )

        elif plan.action == GameAction.PREDOWNLOAD_AVAILABLE:
            assert pre_b is not None
            core_pkgs, avail_voices = self._resolve_manifest_packages(entry, pre_b)
            active_langs = self._select_active_langs_for_installed(entry, inst.audio_langs, avail_voices)
            # Clean up any stale cache directories from older target versions before downloading new one
            biz_cache = self.games_root / CACHE_DIRNAME / entry.biz
            if biz_cache.is_dir():
                for child in biz_cache.iterdir():
                    if child.is_dir() and child.name != pre_b.tag:
                        shutil.rmtree(child, ignore_errors=True)

            cache_dir = biz_cache / pre_b.tag
            log_cb(
                f"==> [{entry.name}] Predownload v{pre_b.tag} available! "
                f"Downloading into cache ({cache_dir})..."
            )
            in_prog = PredownloadState(
                biz=entry.biz,
                from_version=inst.local_version,
                target_version=pre_b.tag,
                branch_package_id=pre_b.package_id,
                audio_langs=list(active_langs),
                backend=backend.name,
                status="downloading",
                cache_dir=cache_dir,
            )
            save_predownload_state(self.games_root, in_prog)

            backend.predownload(
                entry=entry,
                pre_branch=pre_b,
                from_version=inst.local_version,
                audio_langs=active_langs,
                cache_dir=cache_dir,
                log_cb=log_cb,
                core_packages=core_pkgs,
            )

            in_prog.status = "ready"
            save_predownload_state(self.games_root, in_prog)
            log_cb(
                f"==> [{entry.name}] Predownload v{pre_b.tag} cached & ready! "
                f"Will auto-extract as soon as server maintenance starts."
            )

    def _run_with_optional_staging(
        self,
        game_dir: Path,
        work_fn: Callable[[Path], object],
        log_cb: Callable[[str], None],
    ) -> None:
        """Optionally clone via CoW reflink (Btrfs/XFS) before mutating, else update in-place (NTFS/ext4)."""
        if not self.staging_reflink:
            work_fn(game_dir)
            return

        import subprocess
        import tempfile

        # Fast 0-byte reflink capability probe so NTFS/ext4 never wastes I/O starting a full-tree copy.
        probe_src: Path | None = None
        probe_dst: Path | None = None
        try:
            fd, probe_name = tempfile.mkstemp(prefix=".reflink-probe-", dir=str(game_dir.parent))
            os.close(fd)
            probe_src = Path(probe_name)
            probe_dst = Path(f"{probe_name}.clone")
            probe_res = subprocess.run(
                ["cp", "--reflink=always", str(probe_src), str(probe_dst)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if probe_res.returncode != 0:
                log_cb("Filesystem does not support CoW reflinks; updating game directory in-place.")
                work_fn(game_dir)
                return
        except (OSError, subprocess.SubprocessError):
            log_cb("Could not verify CoW reflink support; updating game directory in-place.")
            work_fn(game_dir)
            return
        finally:
            if probe_dst is not None:
                probe_dst.unlink(missing_ok=True)
            if probe_src is not None:
                probe_src.unlink(missing_ok=True)

        staging_dir = game_dir.parent / f"{game_dir.name}.staging"
        old_dir = game_dir.parent / f"{game_dir.name}.old"
        if old_dir.exists():
            if not game_dir.exists():
                # Recover an interrupted swap where live directory was moved aside.
                try:
                    old_dir.rename(game_dir)
                    log_cb(f"Recovered interrupted update backup {old_dir.name} -> {game_dir.name}.")
                except OSError as exc:
                    raise RuntimeError(
                        f"Cannot recover interrupted backup {old_dir}; refusing to update: {exc}"
                    ) from exc
            else:
                try:
                    shutil.rmtree(old_dir)
                except OSError as exc:
                    raise RuntimeError(
                        f"Cannot clear stale backup directory {old_dir}; refusing to update: {exc}"
                    ) from exc
        shutil.rmtree(staging_dir, ignore_errors=True)
        try:
            cp_res = subprocess.run(
                ["cp", "-a", "--reflink=always", str(game_dir), str(staging_dir)],
                capture_output=True,
                text=True,
                timeout=300,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            shutil.rmtree(staging_dir, ignore_errors=True)
            log_cb(f"CoW reflink staging failed ({exc}); updating game directory in-place.")
            work_fn(game_dir)
            return
        if cp_res.returncode != 0:
            shutil.rmtree(staging_dir, ignore_errors=True)
            log_cb("Filesystem does not support CoW reflinks; updating game directory in-place.")
            work_fn(game_dir)
            return

        moved_to_old = False
        try:
            work_fn(staging_dir)
            shutil.rmtree(old_dir, ignore_errors=True)
            game_dir.rename(old_dir)
            moved_to_old = True
            staging_dir.rename(game_dir)
            moved_to_old = False
            try:
                shutil.rmtree(old_dir)
            except OSError as exc:
                log_cb(f"Warning: could not remove old game backup {old_dir}: {exc}")
        except BaseException:
            if moved_to_old and old_dir.exists() and not game_dir.exists():
                try:
                    old_dir.rename(game_dir)
                except OSError:
                    pass
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

    def install_game(
        self,
        entry: RemoteGameCatalogEntry,
        audio_langs: list[str],
        backend: SophonBackend,
        log_cb: Callable[[str], None],
        custom_dir: Path | None = None,
    ) -> Path:
        """Download and install a new HoYoverse game into games_root."""
        main_b = entry.main_branch
        if main_b is None:
            raise BackendError(f"No main Sophon branch available for {entry.name}")

        target_dir = custom_dir or self._default_target_dir_for_new_install(entry)
        root_resolved = self.games_root.resolve()
        if not _is_within_dir(root_resolved, target_dir):
            raise ValueError(
                f"Refusing unsafe install target {target_dir}: escapes {root_resolved}"
            )
        if not SAFE_HOYO_ID_RE.fullmatch(entry.biz) or not SAFE_HOYO_TAG_RE.fullmatch(main_b.tag):
            raise ValueError(f"Unsafe catalog identifiers: biz={entry.biz!r}, tag={main_b.tag!r}")
        cache_dir = self.games_root / CACHE_DIRNAME / entry.biz / main_b.tag
        core_pkgs, avail_voices = self._resolve_manifest_packages(entry, main_b)
        langs = self._effective_audio_langs(entry, audio_langs, avail_voices, log_cb)
        audio_label = ", ".join(langs) if langs else "bundled"

        log_cb(
            f"==> Installing {entry.name} ({entry.biz}) v{main_b.tag} -> {target_dir} "
            f"[core: {', '.join(core_pkgs)} | audio: {audio_label}]"
        )
        self.games_root.mkdir(parents=True, exist_ok=True)
        cfg_path = target_dir / "config.ini"
        existing_meta = read_game_meta(target_dir)
        if not cfg_path.is_file() or existing_meta.get("install_status") in ("incomplete", "installing"):
            write_incomplete_game_meta(target_dir, entry, langs, target_version=main_b.tag)
        backend.download_full(
            entry=entry,
            branch=main_b,
            audio_langs=langs,
            game_dir=target_dir,
            cache_dir=cache_dir,
            log_cb=log_cb,
            core_packages=core_pkgs,
        )
        write_or_update_config_ini(target_dir, main_b.tag, entry.biz)
        write_game_meta(target_dir, entry, langs)
        clear_predownload_state(self.games_root, entry.biz)
        log_cb(f"==> Installed {entry.name} v{main_b.tag} at {target_dir}")
        return target_dir

    def install_or_add_voice_packs(
        self,
        plan: GameStatusPlan,
        audio_langs: list[str],
        backend: SophonBackend,
        log_cb: Callable[[str], None],
        merge_existing: bool = False,
    ) -> Path:
        """Install a new game with selected voice packs, or download missing voice packs for an installed game."""
        entry = plan.catalog
        inst = plan.installed

        if inst is None:
            return self.install_game(entry, audio_langs, backend, log_cb)

        main_b = entry.main_branch
        if main_b is None:
            raise BackendError(f"No main Sophon branch available for {entry.name}")

        core_pkgs, avail_voices = self._resolve_manifest_packages(entry, main_b)
        supports_voice = bool(avail_voices and entry.supports_voice_packs)
        if supports_voice:
            requested = self._effective_audio_langs(entry, audio_langs, avail_voices, log_cb)
            final_langs = (
                sorted(set(inst.audio_langs) | set(requested))
                if merge_existing
                else requested
            )
            inst_lang_set = {lang.lower() for lang in inst.audio_langs}
            common_langs = [lang for lang in final_langs if lang.lower() in inst_lang_set]
            added_langs = [lang for lang in final_langs if lang.lower() not in inst_lang_set]
        else:
            final_langs = []
            common_langs = []
            added_langs = []

        cache_dir = self.games_root / CACHE_DIRNAME / entry.biz / main_b.tag

        # If the installed game is outdated, run live delta update for core + existing langs
        # and download only newly added voice packs (never wipe/redownload the entire game).
        if _is_remote_newer(main_b.tag, inst.local_version):
            if inst.predownload is not None and inst.predownload.target_version != main_b.tag:
                clear_predownload_state(self.games_root, entry.biz)

            delta_note = ", ".join([*core_pkgs, *common_langs])
            extra_note = f" | new voice: {', '.join(added_langs)}" if added_langs else ""
            log_cb(
                f"==> [{entry.name}] Updating installed game v{inst.local_version} -> v{main_b.tag} "
                f"(delta: {delta_note}{extra_note})..."
            )

            def _do_update_and_voices(target_dir: Path) -> None:
                backend.update_live(
                    entry=entry,
                    main_branch=main_b,
                    from_version=inst.local_version,
                    audio_langs=common_langs,
                    game_dir=target_dir,
                    cache_dir=cache_dir,
                    log_cb=log_cb,
                    core_packages=core_pkgs,
                )
                write_or_update_config_ini(target_dir, main_b.tag, entry.biz)
                write_game_meta(target_dir, entry, common_langs)
                if added_langs:
                    backend.download_packages(
                        entry=entry,
                        branch=main_b,
                        packages=added_langs,
                        game_dir=target_dir,
                        cache_dir=cache_dir,
                        log_cb=log_cb,
                    )
                    write_game_meta(target_dir, entry, final_langs)

            self._run_with_optional_staging(
                inst.install_path,
                _do_update_and_voices,
                log_cb=log_cb,
            )
            clear_predownload_state(self.games_root, entry.biz)
            log_cb(
                f"==> [{entry.name}] Updated to v{main_b.tag} "
                f"(audio: {', '.join(final_langs) or 'bundled'})."
            )
            return inst.install_path

        if not supports_voice:
            log_cb(f"==> [{entry.name}] Audio is bundled inside core packages ({', '.join(core_pkgs)}).")
            write_game_meta(inst.install_path, entry, [])
            return inst.install_path

        if added_langs:
            log_cb(
                f"==> [{entry.name}] Downloading selected voice pack(s): {', '.join(added_langs)} "
                f"-> {inst.install_path}"
            )
            backend.download_packages(
                entry=entry,
                branch=main_b,
                packages=added_langs,
                game_dir=inst.install_path,
                cache_dir=cache_dir,
                log_cb=log_cb,
            )
        else:
            log_cb(f"==> [{entry.name}] Selected voice pack(s) already installed: {', '.join(final_langs)}")

        write_game_meta(inst.install_path, entry, final_langs)
        log_cb(f"==> [{entry.name}] Active voice pack(s): {', '.join(final_langs)}")
        return inst.install_path

    def _remove_game_dir(self, target_dir: Path) -> None:
        root_resolved = self.games_root.resolve()
        target_resolved = target_dir.resolve()
        if target_resolved == root_resolved or root_resolved not in target_resolved.parents:
            raise ValueError(
                f"Refusing to delete {target_resolved}: not strictly inside {root_resolved}"
            )
        shutil.rmtree(target_dir)

    def uninstall_incomplete_dir(
        self,
        target_dir: Path,
        label: str,
        log_cb: Callable[[str], None],
    ) -> None:
        """Safely remove an incomplete/cancelled HoYo game directory inside games_root."""
        log_cb(f"==> Uninstalling incomplete {label} from {target_dir}...")
        self._remove_game_dir(target_dir)
        refresh_armed_marker(self.games_root)
        log_cb(f"==> Removed incomplete directory {target_dir}.")

    def uninstall_game(
        self,
        inst: InstalledGame,
        log_cb: Callable[[str], None],
    ) -> None:
        """Safely remove an installed HoYoverse game folder and its predownload cache."""
        log_cb(f"==> Uninstalling {inst.name} ({inst.biz}) from {inst.install_path}...")
        self._remove_game_dir(inst.install_path)
        clear_predownload_state(self.games_root, inst.biz)
        refresh_armed_marker(self.games_root)
        log_cb(f"==> Removed {inst.name} ({inst.biz}).")
