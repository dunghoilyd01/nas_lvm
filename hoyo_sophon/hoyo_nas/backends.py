"""Pluggable Sophon CLI execution backends (sophon-tools & SophonDownloader)."""

from __future__ import annotations

from abc import ABC, abstractmethod
import errno
import json
import math
import os
from pathlib import Path
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable

from .api import REGIONS, BranchInfo, RemoteGameCatalogEntry, default_core_packages

LogCallback = Callable[[str], None]

_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS: set[subprocess.Popen[bytes]] = set()


def terminate_active_subprocesses() -> None:
    """Best-effort terminate all active Sophon child process groups (e.g. on TUI Ctrl+C)."""
    with _ACTIVE_PROCS_LOCK:
        procs = list(_ACTIVE_PROCS)
    for proc in procs:
        if proc.poll() is not None:
            continue
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
    for proc in procs:
        try:
            proc.wait(timeout=3)
        except (subprocess.TimeoutExpired, OSError):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass


class BackendError(RuntimeError):
    """Raised when a Sophon backend binary is missing or exits non-zero."""


def _emit_hoyo_package_progress(
    log_cb: LogCallback,
    entry: RemoteGameCatalogEntry,
    pkg: str,
    idx: int,
    total: int,
) -> None:
    """Emit structured package progress marker consumed by ProgressTracker."""
    log_cb(f"[PROGRESS] hoyo {idx}/{total} pkg={pkg.lower()} biz={entry.biz} name={entry.name}")


def _format_iec_bytes(num: float) -> str:
    val = max(0.0, float(num))
    if val < 1024:
        return f"{int(round(val))} B"
    if val < 1024**2:
        return f"{val / 1024:.1f} KiB"
    if val < 1024**3:
        return f"{val / (1024**2):.1f} MiB"
    if val < 1024**4:
        return f"{val / (1024**3):.2f} GiB"
    return f"{val / (1024**4):.2f} TiB"


def _cmd_has_output_format(cmd: list[str]) -> bool:
    return any(tok == "--output-format" or tok.startswith("--output-format=") for tok in cmd)


def _cmd_requests_json_output(cmd: list[str]) -> bool:
    for idx, tok in enumerate(cmd):
        if tok == "--output-format" and idx + 1 < len(cmd):
            return cmd[idx + 1].strip().lower() == "json"
        if tok.startswith("--output-format="):
            return tok.split("=", 1)[1].strip().lower() == "json"
    return False


def _parse_sophon_json_event(line: str) -> tuple[str, str, float, float, bool] | None:
    """Parse a single-key sophon-cli `--output-format json` progress line."""
    if not (line.startswith("{") and line.endswith("}")):
        return None
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or len(payload) != 1:
        return None
    event_raw, body = next(iter(payload.items()))
    if not isinstance(body, dict):
        return None
    cur = body.get("current")
    tot = body.get("total")
    if (
        isinstance(cur, bool)
        or isinstance(tot, bool)
        or not isinstance(cur, (int, float))
        or not isinstance(tot, (int, float))
        or not math.isfinite(cur)
        or not math.isfinite(tot)
        or cur < 0
        or tot <= 0
    ):
        return None
    ev = str(event_raw).strip().lower()
    if "download" in ev:
        return ("downloading", "Downloading", float(cur), float(tot), True)
    if "verif" in ev:
        return ("verifying", "Verifying", float(cur), float(tot), True)
    if "patch" in ev:
        return ("patching", "Patching", float(cur), float(tot), True)
    if "extract" in ev:
        return ("extracting", "Extracting", float(cur), float(tot), True)
    if "delete" in ev or "remov" in ev:
        return ("cleaning", "Cleaning", float(cur), float(tot), False)
    return None


class _SophonJsonProgressAdapter:
    """Throttle and format sophon-cli JSON progress lines into human-readable logs."""

    def __init__(
        self,
        log_cb: LogCallback,
        package: str,
        min_interval_sec: float = 1.0,
    ) -> None:
        self._log_cb = log_cb
        self._package = package
        self._min_interval_sec = max(0.0, float(min_interval_sec))
        self._last_stage: str | None = None
        self._last_cur: float = -1.0
        self._last_done: bool = False
        self._last_emit_mono: float = 0.0

    def __call__(self, line: str) -> None:
        parsed = _parse_sophon_json_event(line)
        if parsed is None:
            self._log_cb(line)
            return
        stage, label, cur, tot, is_bytes = parsed
        now = time.monotonic()
        done = cur >= tot
        stage_changed = stage != self._last_stage
        reset = (not stage_changed) and (cur < self._last_cur)
        became_done = done and (stage_changed or not self._last_done)
        due = (now - self._last_emit_mono) >= self._min_interval_sec
        if not (stage_changed or reset or became_done or due):
            return
        pct = max(0.0, min(100.0, (cur / tot) * 100.0))
        if is_bytes:
            detail = f"{_format_iec_bytes(cur)} / {_format_iec_bytes(tot)}"
        else:
            detail = f"{int(round(cur))} / {int(round(tot))}"
        self._last_stage = stage
        self._last_cur = cur
        self._last_done = done
        self._last_emit_mono = now
        self._log_cb(f"{label} {self._package}: {pct:.1f}% ({detail})")


def _env_timeout_seconds(name: str, default: float | None) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else None


def run_streaming_command(
    cmd: list[str],
    log_cb: LogCallback,
    cwd: Path | None = None,
    *,
    timeout_sec: float | None = None,
    idle_timeout_sec: float | None = None,
) -> None:
    """Run subprocess and stream stdout/stderr lines (splitting CR/LF progress updates).

    Optional total/idle timeouts prevent a stalled backend process from blocking the
    updater lock forever. Defaults can be tuned with HOYO_STREAM_TIMEOUT_SEC and
    HOYO_STREAM_IDLE_TIMEOUT_SEC (set to 0 to disable); idle defaults to 900s.
    """
    if timeout_sec is None:
        timeout_sec = _env_timeout_seconds("HOYO_STREAM_TIMEOUT_SEC", None)
    if idle_timeout_sec is None:
        idle_timeout_sec = _env_timeout_seconds("HOYO_STREAM_IDLE_TIMEOUT_SEC", 900.0)

    log_cb(f"$ {shlex.join(cmd)}")
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            start_new_session=True,
        )
    except OSError as exc:
        raise BackendError(f"Failed to launch {cmd[0]}: {exc}") from exc

    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.add(proc)
    try:
        assert proc.stdout is not None
        out_fd = proc.stdout.fileno()
        decoder_tail = b""
        text_tail = ""
        start_mono = time.monotonic()
        last_activity = start_mono
        while True:
            now_mono = time.monotonic()
            wait_timeout = 1.0
            if timeout_sec is not None and timeout_sec > 0:
                remaining = timeout_sec - (now_mono - start_mono)
                if remaining <= 0:
                    raise BackendError(
                        f"Command timed out after {timeout_sec:g}s: {shlex.join(cmd)}"
                    )
                wait_timeout = min(wait_timeout, remaining)
            if idle_timeout_sec is not None and idle_timeout_sec > 0:
                idle_remaining = idle_timeout_sec - (now_mono - last_activity)
                if idle_remaining <= 0:
                    raise BackendError(
                        f"Command produced no output for {idle_timeout_sec:g}s "
                        f"(possible network stall): {shlex.join(cmd)}"
                    )
                wait_timeout = min(wait_timeout, idle_remaining)

            try:
                ready, _, _ = select.select([out_fd], [], [], wait_timeout)
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                raise
            if not ready:
                if proc.poll() is not None:
                    try:
                        drain, _, _ = select.select([out_fd], [], [], 0.05)
                    except OSError:
                        drain = []
                    if not drain:
                        break
                else:
                    continue
            try:
                chunk = os.read(out_fd, 4096)
            except OSError as exc:
                if exc.errno == errno.EINTR:
                    continue
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    continue
                raise
            if not chunk:
                break
            last_activity = time.monotonic()
            raw = decoder_tail + chunk
            # Hold back incomplete trailing UTF-8 multibyte sequence (up to 3 bytes)
            decoded = ""
            decoder_tail = b""
            for trim in range(0, min(4, len(raw) + 1)):
                if trim == len(raw):
                    decoded = raw.decode("utf-8", errors="replace")
                    break
                candidate = raw[: len(raw) - trim] if trim else raw
                try:
                    decoded = candidate.decode("utf-8")
                    decoder_tail = raw[len(raw) - trim :] if trim else b""
                    break
                except UnicodeDecodeError:
                    continue
            else:
                decoded = raw.decode("utf-8", errors="replace")
                decoder_tail = b""
            combined = text_tail + decoded.replace("\r\n", "\n").replace("\r", "\n")
            parts = combined.split("\n")
            text_tail = parts.pop()
            if len(text_tail) > 16384:
                parts.append(text_tail[:16384])
                text_tail = text_tail[16384:]
            for raw_line in parts:
                line = raw_line.strip()
                if line:
                    log_cb(line)
        if decoder_tail:
            text_tail += decoder_tail.decode("utf-8", errors="replace")
        for raw_line in text_tail.replace("\r", "\n").split("\n"):
            line = raw_line.strip()
            if line:
                log_cb(line)
        rc = proc.wait()
    except BaseException:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=5)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            except OSError:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except (subprocess.TimeoutExpired, OSError):
                    try:
                        proc.kill()
                    except OSError:
                        pass
        raise
    finally:
        with _ACTIVE_PROCS_LOCK:
            _ACTIVE_PROCS.discard(proc)
        if proc.stdout is not None:
            proc.stdout.close()

    if rc != 0:
        raise BackendError(f"Command exited with status {rc}: {shlex.join(cmd)}")


_EXDEV_COPY_BUFFER_BYTES = 4 * 1024 * 1024
_EXDEV_DONTNEED_MIN_BYTES = 4 * 1024 * 1024


def _fadvise_dontneed(fd: int) -> None:
    fadvise = getattr(os, "posix_fadvise", None)
    fadv_dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
    if callable(fadvise) and fadv_dontneed is not None:
        try:
            fadvise(fd, 0, 0, fadv_dontneed)
        except OSError:
            pass


def _copy_file_cross_fs(src_file: Path, dst_tmp: Path) -> None:
    """Copy a regular file across filesystems without following symlinks, using a 4 MiB buffer."""
    total_written = 0
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    src_fd = os.open(src_file, os.O_RDONLY | nofollow)
    try:
        if not stat.S_ISREG(os.fstat(src_fd).st_mode):
            raise BackendError(f"Refusing non-regular staged file: {src_file}")
    except BaseException:
        os.close(src_fd)
        raise
    with os.fdopen(src_fd, "rb") as src_fp:
        fadvise = getattr(os, "posix_fadvise", None)
        fadv_seq = getattr(os, "POSIX_FADV_SEQUENTIAL", None)
        if callable(fadvise) and fadv_seq is not None:
            try:
                fadvise(src_fp.fileno(), 0, 0, fadv_seq)
            except OSError:
                pass
        with dst_tmp.open("wb") as dst_fp:
            while True:
                chunk = src_fp.read(_EXDEV_COPY_BUFFER_BYTES)
                if not chunk:
                    break
                dst_fp.write(chunk)
                total_written += len(chunk)
            if total_written >= _EXDEV_DONTNEED_MIN_BYTES:
                dst_fp.flush()
                _fadvise_dontneed(dst_fp.fileno())
        if total_written >= _EXDEV_DONTNEED_MIN_BYTES:
            _fadvise_dontneed(src_fp.fileno())
    shutil.copystat(src_file, dst_tmp, follow_symlinks=False)


def _ensure_safe_target_dir(dst_resolved: Path, dst_dir: Path, rel_root: Path) -> Path:
    """Create `dst_dir / rel_root` component-by-component, refusing symlink escapes."""
    current = dst_dir
    for part in rel_root.parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise BackendError(f"Refusing traversal path during overlay: {rel_root}")
        current = current / part
        if current.is_symlink():
            raise BackendError(f"Refusing symlinked destination directory during overlay: {current}")
        current.mkdir(exist_ok=True)
    resolved = current.resolve()
    if resolved != dst_resolved and dst_resolved not in resolved.parents:
        raise BackendError(f"Overlay target {current} escapes {dst_dir}")
    return current


def overlay_directory_atomic(src_dir: Path, dst_dir: Path, log_cb: LogCallback) -> None:
    """Move/overlay all staged files from src_dir into dst_dir, refusing symlinks and escapes."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_resolved = dst_dir.resolve()
    for root, dirs, files in os.walk(src_dir, followlinks=False):
        # Prune symlinked subdirectories in staged payload
        dirs[:] = [d for d in dirs if not (Path(root) / d).is_symlink()]
        rel_root = Path(root).relative_to(src_dir)
        target_root = _ensure_safe_target_dir(dst_resolved, dst_dir, rel_root)
        # Sort files in ascending inode order to minimize HDD seeks during overlay/copy.
        ordered_files: list[tuple[int, str]] = []
        for fname in files:
            if rel_root == Path(".") and fname in ("deletefiles.txt", "hdifffiles.txt"):
                continue
            src_candidate = Path(root) / fname
            try:
                st = os.lstat(src_candidate)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            ordered_files.append((st.st_ino, fname))
        ordered_files.sort(key=lambda item: item[0])
        for _ino, fname in ordered_files:
            src_file = Path(root) / fname
            dst_file = target_root / fname
            if dst_file.is_symlink():
                raise BackendError(f"Refusing to overwrite symlink destination: {dst_file}")
            if not _is_within_dir(dst_resolved, dst_file):
                raise BackendError(f"Overlay destination escapes game directory: {dst_file}")
            try:
                os.replace(src_file, dst_file)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                # Cross-filesystem atomic fallback via exclusive sibling temp file
                fd, tmp_name = tempfile.mkstemp(
                    prefix=f".{dst_file.name}.", suffix=".nas_tmp", dir=str(target_root)
                )
                os.close(fd)
                dst_tmp = Path(tmp_name)
                try:
                    _copy_file_cross_fs(src_file, dst_tmp)
                    os.replace(dst_tmp, dst_file)
                except BaseException:
                    dst_tmp.unlink(missing_ok=True)
                    raise
                src_file.unlink(missing_ok=True)
    log_cb(f"Extracted staged files from {src_dir} -> {dst_dir}")


def _is_within_dir(base_resolved: Path, candidate: Path) -> bool:
    """Return True if candidate resolves strictly inside base_resolved."""
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    return base_resolved in resolved.parents


def apply_deletefiles_and_hdiff(
    staging_payload_dir: Path,
    game_dir: Path,
    hpatchz_bin: str | None,
    log_cb: LogCallback,
) -> None:
    """Process optional hdifffiles.txt and deletefiles.txt inside a staged update directory."""
    game_resolved = game_dir.resolve()
    staging_resolved = staging_payload_dir.resolve()
    same_dir = staging_resolved == game_resolved

    hdiff_list = staging_payload_dir / "hdifffiles.txt"
    if hdiff_list.is_file():
        local_hpatchz = Path(__file__).resolve().parent.parent / "bin" / "hpatchz"
        patcher = (
            hpatchz_bin
            or (str(local_hpatchz) if local_hpatchz.is_file() and os.access(local_hpatchz, os.X_OK) else None)
            or shutil.which("hpatchz")
        )
        for raw_line in hdiff_list.read_text(encoding="utf-8", errors="ignore").splitlines():
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                rec = json.loads(raw_line)
                if isinstance(rec, dict):
                    rel_raw = str(rec.get("remoteName") or "")
                elif isinstance(rec, str):
                    rel_raw = rec
                else:
                    continue
            except json.JSONDecodeError:
                rel_raw = raw_line
            rel_name = rel_raw.replace("\\", "/").lstrip("/")
            if not rel_name or ".." in Path(rel_name).parts:
                continue
            hdiff_file = staging_payload_dir / f"{rel_name}.hdiff"
            target_file = game_dir / rel_name
            if not _is_within_dir(staging_resolved, hdiff_file) or not _is_within_dir(game_resolved, target_file):
                continue
            if hdiff_file.is_file():
                if not target_file.is_file():
                    raise BackendError(f"Missing base file for hdiff patch: {rel_name}")
                if not patcher:
                    raise BackendError(
                        f"Found binary diff {hdiff_file.name} but 'hpatchz' is not installed."
                    )
                fd, patched_name = tempfile.mkstemp(
                    prefix=f".{target_file.name}.",
                    suffix=".patched_tmp",
                    dir=str(target_file.parent),
                )
                os.close(fd)
                patched_tmp = Path(patched_name)
                try:
                    run_streaming_command(
                        [patcher, "-f", str(target_file), str(hdiff_file), str(patched_tmp)],
                        log_cb,
                    )
                    os.replace(patched_tmp, target_file)
                except BaseException:
                    patched_tmp.unlink(missing_ok=True)
                    raise
                hdiff_file.unlink(missing_ok=True)
        if same_dir:
            hdiff_list.unlink(missing_ok=True)

    del_list = staging_payload_dir / "deletefiles.txt"
    if del_list.is_file():
        removed_count = 0
        for line in del_list.read_text(encoding="utf-8", errors="ignore").splitlines():
            rel = line.strip().replace("\\", "/").lstrip("/")
            if not rel or ".." in Path(rel).parts:
                continue
            victim = game_dir / rel
            if not _is_within_dir(game_resolved, victim):
                continue
            if victim.is_file() or victim.is_symlink():
                try:
                    victim.unlink()
                    removed_count += 1
                except OSError:
                    pass
        if removed_count:
            log_cb(f"Removed {removed_count} obsolete files listed in deletefiles.txt")
        if same_dir:
            del_list.unlink(missing_ok=True)


class SophonBackend(ABC):
    """Abstract interface for Sophon game download, update, predownload, and extraction."""

    name: str = "abstract"

    @abstractmethod
    def download_packages(
        self,
        entry: RemoteGameCatalogEntry,
        branch: BranchInfo,
        packages: list[str],
        game_dir: Path,
        cache_dir: Path,
        log_cb: LogCallback,
    ) -> None:
        """Download specific Sophon packages (e.g. ['game', 'ja-jp'] or ['en-us']) into game_dir."""

    def download_full(
        self,
        entry: RemoteGameCatalogEntry,
        branch: BranchInfo,
        audio_langs: list[str],
        game_dir: Path,
        cache_dir: Path,
        log_cb: LogCallback,
        core_packages: list[str] | None = None,
    ) -> None:
        """Download full core package(s) and requested audio packs into game_dir."""
        cores = core_packages if core_packages is not None else default_core_packages(entry.biz)
        packages = [*cores, *(lang.lower() for lang in audio_langs)]
        self.download_packages(entry, branch, packages, game_dir, cache_dir, log_cb)

    @abstractmethod
    def update_live(
        self,
        entry: RemoteGameCatalogEntry,
        main_branch: BranchInfo,
        from_version: str,
        audio_langs: list[str],
        game_dir: Path,
        cache_dir: Path,
        log_cb: LogCallback,
        core_packages: list[str] | None = None,
    ) -> None:
        """Immediately update an installed game from from_version to main_branch.tag."""

    @abstractmethod
    def predownload(
        self,
        entry: RemoteGameCatalogEntry,
        pre_branch: BranchInfo,
        from_version: str,
        audio_langs: list[str],
        cache_dir: Path,
        log_cb: LogCallback,
        core_packages: list[str] | None = None,
    ) -> None:
        """Download predownload assets into cache_dir ONLY without modifying live game_dir."""

    @abstractmethod
    def extract_predownload(
        self,
        entry: RemoteGameCatalogEntry,
        main_branch: BranchInfo,
        from_version: str,
        audio_langs: list[str],
        game_dir: Path,
        cache_dir: Path,
        log_cb: LogCallback,
        core_packages: list[str] | None = None,
    ) -> None:
        """Apply/extract previously predownloaded cache_dir onto game_dir during maintenance."""


def _sophon_region(region: str) -> str:
    return "china" if str(region).strip().upper() == "CNREL" else "global"


class SophonToolsBackend(SophonBackend):
    """Backend for dawn-winery/sophon-tools Rust CLI (with customizable command templates)."""

    name = "sophon-tools"

    def __init__(
        self,
        binary_path: str,
        threads: int = 0,
        download_template: str | None = None,
        update_template: str | None = None,
        predownload_template: str | None = None,
    ) -> None:
        self.binary_path = binary_path
        self.threads = threads
        self._custom_download = bool(download_template or os.environ.get("SOPHON_TOOLS_DOWNLOAD_CMD"))
        self._custom_update = bool(update_template or os.environ.get("SOPHON_TOOLS_UPDATE_CMD"))
        self._custom_predownload = bool(
            predownload_template or os.environ.get("SOPHON_TOOLS_PREDOWNLOAD_CMD")
        )
        # Templates match sophon-cli 0.2.x flags and allow overriding via env vars without code edits
        self.download_template = (
            download_template
            or os.environ.get("SOPHON_TOOLS_DOWNLOAD_CMD")
            or "{bin} download --region {sophon_region} --launcher-id {launcher_id} "
            "--component {package} --version {to_ver}{threads_arg} {game_id} {output_dir}"
        )
        self.update_template = (
            update_template
            or os.environ.get("SOPHON_TOOLS_UPDATE_CMD")
            or "{bin} update --region {sophon_region} --launcher-id {launcher_id} "
            "--component {package} --from-version {from_ver} --to-version {to_ver} "
            "--chunks-dir {cache_dir}{threads_arg} {game_id} {output_dir}"
        )
        self.predownload_template = (
            predownload_template
            or os.environ.get("SOPHON_TOOLS_PREDOWNLOAD_CMD")
            or "{bin} update --region {sophon_region} --launcher-id {launcher_id} "
            "--component {package} --from-version {from_ver} --to-version {to_ver} "
            "--chunks-dir {cache_dir} --verify-before-updating none "
            "--patch-assets false --delete-unused-assets false --delete-applied-chunks false"
            "{threads_arg} {game_id} {output_dir}"
        )

    def _format_cmd(self, template: str, **kwargs: str) -> list[str]:
        threads_arg = f" --threads {self.threads}" if self.threads > 0 else ""
        quoted = {k: shlex.quote(str(v)) for k, v in kwargs.items()}
        quoted["bin"] = shlex.quote(self.binary_path)
        quoted["threads_arg"] = threads_arg
        rendered = template.format(**quoted)
        return shlex.split(rendered)

    @staticmethod
    def _prepare_streaming_cmd(cmd: list[str], *, is_custom: bool) -> tuple[list[str], bool]:
        """Enable `--output-format json` when non-TTY on default sophon-cli templates."""
        if _cmd_requests_json_output(cmd):
            return cmd, True
        if sys.stdout.isatty() or is_custom or _cmd_has_output_format(cmd):
            return cmd, False
        if len(cmd) >= 2:
            return [*cmd[:-2], "--output-format", "json", *cmd[-2:]], True
        return [*cmd, "--output-format", "json"], True

    def download_packages(
        self,
        entry: RemoteGameCatalogEntry,
        branch: BranchInfo,
        packages: list[str],
        game_dir: Path,
        cache_dir: Path,
        log_cb: LogCallback,
    ) -> None:
        game_dir.mkdir(parents=True, exist_ok=True)
        cache_dir.mkdir(parents=True, exist_ok=True)
        for idx, pkg in enumerate(packages, start=1):
            pkg_low = pkg.lower()
            _emit_hoyo_package_progress(log_cb, entry, pkg, idx, len(packages))
            cmd = self._format_cmd(
                self.download_template,
                region=entry.region,
                sophon_region=_sophon_region(entry.region),
                launcher_id=REGIONS[entry.region].launcher_id,
                biz=entry.biz,
                game_id=entry.game_id,
                short_id=entry.short_id,
                package=pkg_low,
                branch=branch.branch,
                package_id=branch.package_id,
                password=branch.password,
                to_ver=branch.tag,
                output_dir=str(game_dir),
                cache_dir=str(cache_dir),
            )
            run_cmd, parse_json = self._prepare_streaming_cmd(
                cmd, is_custom=self._custom_download
            )
            stream_cb = _SophonJsonProgressAdapter(log_cb, pkg_low) if parse_json else log_cb
            run_streaming_command(run_cmd, stream_cb)

    def update_live(
        self,
        entry: RemoteGameCatalogEntry,
        main_branch: BranchInfo,
        from_version: str,
        audio_langs: list[str],
        game_dir: Path,
        cache_dir: Path,
        log_cb: LogCallback,
        core_packages: list[str] | None = None,
    ) -> None:
        # If local version has no ldiff patch available (empty diff_tags or too old), fall back to full chunk verify/download
        if from_version not in main_branch.diff_tags:
            log_cb(
                f"[{entry.biz}] Local v{from_version} not in diff_tags {main_branch.diff_tags}; "
                f"falling back to full Sophon chunk verification/download."
            )
            self.download_full(
                entry, main_branch, audio_langs, game_dir, cache_dir, log_cb, core_packages=core_packages
            )
            return

        cache_dir.mkdir(parents=True, exist_ok=True)
        cores = core_packages if core_packages is not None else default_core_packages(entry.biz)
        packages = [*cores, *(lang.lower() for lang in audio_langs)]
        for idx, pkg in enumerate(packages, start=1):
            _emit_hoyo_package_progress(log_cb, entry, pkg, idx, len(packages))
            cmd = self._format_cmd(
                self.update_template,
                region=entry.region,
                sophon_region=_sophon_region(entry.region),
                launcher_id=REGIONS[entry.region].launcher_id,
                biz=entry.biz,
                game_id=entry.game_id,
                short_id=entry.short_id,
                package=pkg,
                branch=main_branch.branch,
                package_id=main_branch.package_id,
                password=main_branch.password,
                from_ver=from_version,
                to_ver=main_branch.tag,
                output_dir=str(game_dir),
                cache_dir=str(cache_dir),
            )
            run_cmd, parse_json = self._prepare_streaming_cmd(
                cmd, is_custom=self._custom_update
            )
            stream_cb = _SophonJsonProgressAdapter(log_cb, pkg) if parse_json else log_cb
            run_streaming_command(run_cmd, stream_cb)

    def predownload(
        self,
        entry: RemoteGameCatalogEntry,
        pre_branch: BranchInfo,
        from_version: str,
        audio_langs: list[str],
        cache_dir: Path,
        log_cb: LogCallback,
        core_packages: list[str] | None = None,
    ) -> None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        payload_dir = cache_dir / "payload"
        if from_version not in pre_branch.diff_tags:
            log_cb(
                f"[{entry.biz}] Local v{from_version} not in predownload diff_tags {pre_branch.diff_tags}; "
                f"staging full Sophon packages into {payload_dir}."
            )
            self.download_full(
                entry,
                pre_branch,
                audio_langs,
                payload_dir,
                cache_dir,
                log_cb,
                core_packages=core_packages,
            )
            return

        if payload_dir.is_symlink():
            payload_dir.unlink(missing_ok=True)
        elif payload_dir.is_dir():
            shutil.rmtree(payload_dir, ignore_errors=True)

        cores = core_packages if core_packages is not None else default_core_packages(entry.biz)
        packages = [*cores, *(lang.lower() for lang in audio_langs)]
        for idx, pkg in enumerate(packages, start=1):
            _emit_hoyo_package_progress(log_cb, entry, pkg, idx, len(packages))
            cmd = self._format_cmd(
                self.predownload_template,
                region=entry.region,
                sophon_region=_sophon_region(entry.region),
                launcher_id=REGIONS[entry.region].launcher_id,
                biz=entry.biz,
                game_id=entry.game_id,
                short_id=entry.short_id,
                package=pkg,
                branch=pre_branch.branch,
                package_id=pre_branch.package_id,
                password=pre_branch.password,
                from_ver=from_version,
                to_ver=pre_branch.tag,
                output_dir=str(cache_dir),
                cache_dir=str(cache_dir),
            )
            run_cmd, parse_json = self._prepare_streaming_cmd(
                cmd, is_custom=self._custom_predownload
            )
            stream_cb = _SophonJsonProgressAdapter(log_cb, pkg) if parse_json else log_cb
            run_streaming_command(run_cmd, stream_cb)

    def extract_predownload(
        self,
        entry: RemoteGameCatalogEntry,
        main_branch: BranchInfo,
        from_version: str,
        audio_langs: list[str],
        game_dir: Path,
        cache_dir: Path,
        log_cb: LogCallback,
        core_packages: list[str] | None = None,
    ) -> None:
        payload_dir = cache_dir / "payload"
        if payload_dir.is_symlink():
            raise BackendError(f"Refusing symlinked predownload payload directory: {payload_dir}")
        if payload_dir.is_dir():
            log_cb(
                f"[{entry.biz}] Extracting staged full predownload {from_version} -> {main_branch.tag} "
                f"from {payload_dir}"
            )
            apply_deletefiles_and_hdiff(payload_dir, game_dir, None, log_cb)
            overlay_directory_atomic(payload_dir, game_dir, log_cb)
            return

        # Reuses ldiff chunks already cached inside cache_dir from predownload()!
        log_cb(
            f"[{entry.biz}] Extracting cached predownload {from_version} -> {main_branch.tag} "
            f"using cache {cache_dir}"
        )
        self.update_live(
            entry, main_branch, from_version, audio_langs, game_dir, cache_dir, log_cb,
            core_packages=core_packages,
        )


class SophonDownloaderBackend(SophonBackend):
    """Backend for DangoRepo/SophonDownloader (.NET CLI built on Hi3Helper.Sophon)."""

    name = "sophon-downloader"

    def __init__(
        self,
        cmd_prefix: list[str],
        threads: int = 0,
        hpatchz_bin: str | None = None,
    ) -> None:
        # e.g. ["/opt/sophon-downloader/Sophon.Downloader"] or ["dotnet", "/path/Sophon.Downloader.dll"]
        self.cmd_prefix = cmd_prefix
        self.threads = threads
        self.hpatchz_bin = hpatchz_bin

    def _base_opts(self, entry: RemoteGameCatalogEntry, branch_name: str) -> list[str]:
        launcher_id = REGIONS[entry.region].launcher_id
        opts = [
            f"--region={entry.region}",
            f"--branch={branch_name}",
            f"--launcherId={launcher_id}",
            "--silent",
        ]
        if self.threads > 0:
            opts.append(f"--threads={self.threads}")
        return opts

    def download_packages(
        self,
        entry: RemoteGameCatalogEntry,
        branch: BranchInfo,
        packages: list[str],
        game_dir: Path,
        cache_dir: Path,
        log_cb: LogCallback,
    ) -> None:
        game_dir.mkdir(parents=True, exist_ok=True)
        for idx, pkg in enumerate(packages, start=1):
            _emit_hoyo_package_progress(log_cb, entry, pkg, idx, len(packages))
            cmd = [
                *self.cmd_prefix,
                "full",
                entry.game_id,
                pkg.lower(),
                branch.tag,
                str(game_dir),
                *self._base_opts(entry, branch.branch),
            ]
            run_streaming_command(cmd, log_cb)

    def update_live(
        self,
        entry: RemoteGameCatalogEntry,
        main_branch: BranchInfo,
        from_version: str,
        audio_langs: list[str],
        game_dir: Path,
        cache_dir: Path,
        log_cb: LogCallback,
        core_packages: list[str] | None = None,
    ) -> None:
        if from_version not in main_branch.diff_tags:
            log_cb(
                f"[{entry.biz}] Local v{from_version} not in diff_tags {main_branch.diff_tags}; "
                f"running full Sophon chunk sync."
            )
            self.download_full(
                entry, main_branch, audio_langs, game_dir, cache_dir, log_cb, core_packages=core_packages
            )
            return

        cores = core_packages if core_packages is not None else default_core_packages(entry.biz)
        packages = [*cores, *(lang.lower() for lang in audio_langs)]
        for idx, pkg in enumerate(packages, start=1):
            _emit_hoyo_package_progress(log_cb, entry, pkg, idx, len(packages))
            cmd = [
                *self.cmd_prefix,
                "update",
                entry.game_id,
                pkg,
                from_version,
                main_branch.tag,
                str(game_dir),
                *self._base_opts(entry, main_branch.branch),
            ]
            run_streaming_command(cmd, log_cb)
            # Apply and clean per-package hdifffiles.txt / deletefiles.txt immediately
            # so subsequent packages (e.g. voice packs) do not overwrite earlier manifests.
            apply_deletefiles_and_hdiff(game_dir, game_dir, self.hpatchz_bin, log_cb)

    def predownload(
        self,
        entry: RemoteGameCatalogEntry,
        pre_branch: BranchInfo,
        from_version: str,
        audio_langs: list[str],
        cache_dir: Path,
        log_cb: LogCallback,
        core_packages: list[str] | None = None,
    ) -> None:
        payload_dir = cache_dir / "payload"
        payload_dir.mkdir(parents=True, exist_ok=True)
        use_full = from_version not in pre_branch.diff_tags
        cores = core_packages if core_packages is not None else default_core_packages(entry.biz)
        packages = [*cores, *(lang.lower() for lang in audio_langs)]

        hdiff_path = payload_dir / "hdifffiles.txt"
        delete_path = payload_dir / "deletefiles.txt"
        merged_hdiff: list[str] = []
        merged_delete: list[str] = []

        def _collect_manifest_lines(path: Path, acc: list[str]) -> None:
            if not path.is_file():
                return
            seen = set(acc)
            for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip()
                if line and line not in seen:
                    acc.append(line)
                    seen.add(line)
            path.unlink(missing_ok=True)

        _collect_manifest_lines(hdiff_path, merged_hdiff)
        _collect_manifest_lines(delete_path, merged_delete)
        try:
            for idx, pkg in enumerate(packages, start=1):
                _emit_hoyo_package_progress(log_cb, entry, pkg, idx, len(packages))
                if use_full:
                    cmd = [
                        *self.cmd_prefix,
                        "full",
                        entry.game_id,
                        pkg,
                        pre_branch.tag,
                        str(payload_dir),
                        *self._base_opts(entry, pre_branch.branch),
                    ]
                else:
                    cmd = [
                        *self.cmd_prefix,
                        "update",
                        entry.game_id,
                        pkg,
                        from_version,
                        pre_branch.tag,
                        str(payload_dir),
                        *self._base_opts(entry, pre_branch.branch),
                    ]
                run_streaming_command(cmd, log_cb)
                _collect_manifest_lines(hdiff_path, merged_hdiff)
                _collect_manifest_lines(delete_path, merged_delete)
        finally:
            _collect_manifest_lines(hdiff_path, merged_hdiff)
            _collect_manifest_lines(delete_path, merged_delete)
            if merged_hdiff:
                hdiff_path.write_text("\n".join(merged_hdiff) + "\n", encoding="utf-8")
            if merged_delete:
                delete_path.write_text("\n".join(merged_delete) + "\n", encoding="utf-8")

    def extract_predownload(
        self,
        entry: RemoteGameCatalogEntry,
        main_branch: BranchInfo,
        from_version: str,
        audio_langs: list[str],
        game_dir: Path,
        cache_dir: Path,
        log_cb: LogCallback,
        core_packages: list[str] | None = None,
    ) -> None:
        payload_dir = cache_dir / "payload"
        if not payload_dir.is_dir():
            log_cb(f"[{entry.biz}] Staged payload missing in {payload_dir}; running live update.")
            self.update_live(
                entry, main_branch, from_version, audio_langs, game_dir, cache_dir, log_cb,
                core_packages=core_packages,
            )
            return

        apply_deletefiles_and_hdiff(payload_dir, game_dir, self.hpatchz_bin, log_cb)
        overlay_directory_atomic(payload_dir, game_dir, log_cb)


def _resolve_dotnet_bin() -> str:
    dotnet = shutil.which("dotnet")
    if dotnet:
        return dotnet
    if Path("/usr/bin/dotnet").is_file() and os.access("/usr/bin/dotnet", os.X_OK):
        return "/usr/bin/dotnet"
    raise BackendError(
        "Specified Sophon.Downloader .dll requires the 'dotnet' runtime, which was not found on PATH."
    )


def _resolve_explicit_bin_path(raw_path: str) -> Path:
    candidate = Path(raw_path).expanduser()
    if candidate.is_file():
        return candidate
    found = shutil.which(raw_path)
    if found:
        return Path(found)
    raise BackendError(f"Specified --sophon-bin not found: {raw_path}")


def resolve_backend(
    backend_choice: str = "auto",
    sophon_bin: str | None = None,
    threads: int = 0,
) -> SophonBackend:
    """Locate and instantiate the requested Sophon CLI backend."""
    script_root = Path(__file__).resolve().parent.parent
    local_bin_dir = script_root / "bin"
    choice = backend_choice.lower()

    if choice not in ("auto", "sophon-tools", "sophon-downloader"):
        raise BackendError(f"Unknown backend '{backend_choice}'")

    # Explicit --sophon-bin must be validated rather than silently ignored,
    # and in 'auto' mode infer backend type from the binary name/extension.
    if sophon_bin:
        bin_path = _resolve_explicit_bin_path(sophon_bin)
        name_lower = bin_path.name.lower()
        is_dll = name_lower.endswith(".dll")
        if not is_dll and not os.access(bin_path, os.X_OK):
            raise BackendError(f"Specified --sophon-bin is not executable: {bin_path}")

        inferred_choice = choice
        if inferred_choice == "auto":
            if is_dll or "downloader" in name_lower:
                inferred_choice = "sophon-downloader"
            else:
                inferred_choice = "sophon-tools"

        if inferred_choice == "sophon-tools":
            if is_dll:
                raise BackendError(
                    f"Cannot use .NET assembly '{bin_path}' with --backend sophon-tools; "
                    "use --backend sophon-downloader or --backend auto."
                )
            return SophonToolsBackend(str(bin_path), threads=threads)

        cmd_prefix = [_resolve_dotnet_bin(), str(bin_path)] if is_dll else [str(bin_path)]
        return SophonDownloaderBackend(cmd_prefix, threads=threads)

    def _expand_opt(val: str | None) -> str | None:
        return str(Path(val).expanduser()) if val else None

    def find_sophon_tools() -> str | None:
        candidates = [
            _expand_opt(os.environ.get("SOPHON_TOOLS_BIN")),
            str(local_bin_dir / "sophon-tools"),
            str(local_bin_dir / "sophon-cli"),
            "/usr/local/bin/sophon-tools",
            "/usr/local/bin/sophon-cli",
            shutil.which("sophon-tools"),
            shutil.which("sophon-cli"),
        ]
        for c in candidates:
            if c and Path(c).is_file() and os.access(c, os.X_OK):
                return c
        return None

    def find_sophon_downloader() -> list[str] | None:
        env_bin = _expand_opt(os.environ.get("SOPHON_DOWNLOADER_BIN"))
        for c in (
            env_bin,
            str(local_bin_dir / "Sophon.Downloader"),
            str(local_bin_dir / "SophonDownloader" / "Sophon.Downloader"),
            "/usr/local/bin/Sophon.Downloader",
            shutil.which("Sophon.Downloader"),
            shutil.which("sophon-downloader"),
        ):
            if c and Path(c).is_file():
                if c.lower().endswith(".dll"):
                    return [_resolve_dotnet_bin(), c]
                if os.access(c, os.X_OK):
                    return [c]
        for dll in (
            local_bin_dir / "Sophon.Downloader.dll",
            local_bin_dir / "SophonDownloader" / "Sophon.Downloader.dll",
        ):
            if dll.is_file():
                return [_resolve_dotnet_bin(), str(dll)]
        return None

    if choice == "sophon-tools":
        st = find_sophon_tools()
        if not st:
            raise BackendError(
                "sophon-tools binary not found. Run ./setup_backend.sh sophon-tools or pass --sophon-bin."
            )
        return SophonToolsBackend(st, threads=threads)

    if choice == "sophon-downloader":
        sd = find_sophon_downloader()
        if not sd:
            raise BackendError(
                "Sophon.Downloader not found. Run ./setup_backend.sh sophon-downloader or pass --sophon-bin."
            )
        return SophonDownloaderBackend(sd, threads=threads)

    st = find_sophon_tools()
    if st:
        return SophonToolsBackend(st, threads=threads)
    sd = find_sophon_downloader()
    if sd:
        return SophonDownloaderBackend(sd, threads=threads)
    raise BackendError(
        "No Sophon backend binary found (checked sophon-tools and Sophon.Downloader). "
        "Run './setup_backend.sh' first or specify --sophon-bin /path/to/binary."
    )
