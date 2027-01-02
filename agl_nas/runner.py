"""Headless AGL runtime runner wrapper and NAS layout helpers."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
from typing import Any, Callable

LogCallback = Callable[[str], None]
EventCallback = Callable[[dict[str, Any]], None]

DEFAULT_RUNNER_NAME = "agl-nas-runner"
RUNNER_ENV = "AGL_NAS_RUNNER_BIN"

_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS: set[subprocess.Popen[Any]] = set()


class AglRunnerError(RuntimeError):
    """Raised when the headless AGL runner is missing or fails."""


def _signal_process_group(proc: subprocess.Popen[Any], sig: int) -> None:
    """Send a signal to the runner's process group (or process as fallback)."""
    if proc.pid and proc.pid > 1:
        try:
            os.killpg(proc.pid, sig)
            return
        except OSError:
            pass
    try:
        if sig == signal.SIGKILL:
            proc.kill()
        else:
            proc.terminate()
    except OSError:
        pass


def _terminate_process_group(proc: subprocess.Popen[Any], *, grace: float = 5.0) -> None:
    """Stop the runner and every descendant it spawned (required before unmounting)."""
    _signal_process_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    except OSError:
        pass
    # Always sweep the whole group: the runner may exit while a spawned
    # downloader/installer child is still writing to the mounted game drive.
    _signal_process_group(proc, signal.SIGKILL)
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5.0)
        except (subprocess.TimeoutExpired, OSError):
            pass


def terminate_active_subprocesses() -> None:
    """Best-effort terminate all active AGL runner process groups (e.g. on SIGTERM)."""
    with _ACTIVE_PROCS_LOCK:
        procs = [proc for proc in _ACTIVE_PROCS if proc.poll() is None]
    for proc in procs:
        _signal_process_group(proc, signal.SIGTERM)
    for proc in procs:
        try:
            proc.wait(timeout=3.0)
        except (subprocess.TimeoutExpired, OSError):
            _signal_process_group(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=2.0)
            except (subprocess.TimeoutExpired, OSError):
                pass
        # Sweep any descendants that outlived the runner leader.
        _signal_process_group(proc, signal.SIGKILL)


_NTFS_ILLEGAL_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_game_folder_name(title: str, fallback: str = "Game") -> str:
    """Return a safe NTFS-compatible folder name preserving the game's display case."""
    text = str(title or "").strip()
    text = text.replace(":", " - ")
    text = _NTFS_ILLEGAL_RE.sub("_", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text or text in {".", ".."}:
        fallback_text = str(fallback or "").strip()
        if fallback_text and fallback_text != title:
            return sanitize_game_folder_name(fallback_text, "Game")
        return "Game"
    if text.upper() in _WINDOWS_RESERVED_NAMES:
        text = f"{text}_"
    return text


@dataclass(frozen=True)
class AglLayout:
    """Filesystem layout for AGL runtime state under ``AnimeGames/``.

    Game downloads live directly at ``<root>/<Game Name>/``. AGL runtime
    package caches, module storage, settings, and other support data live
    under the hidden ``<root>/.agl/`` helper folder.
    """

    root: Path

    @property
    def runtime_dir(self) -> Path:
        return self.root / ".agl"

    @property
    def packages_dir(self) -> Path:
        return self.runtime_dir / "packages"

    @property
    def resources_dir(self) -> Path:
        return self.packages_dir / "resources"

    @property
    def temp_dir(self) -> Path:
        return self.packages_dir / "temporary"

    @property
    def modules_dir(self) -> Path:
        return self.packages_dir / "modules"

    @property
    def lock_files_dir(self) -> Path:
        return self.packages_dir / "locks"

    @property
    def persistent_dir(self) -> Path:
        # AGL runtime receives AnimeGames as its persistent root. The patched
        # headless runtime routes game-data persist_dir() calls to the game's
        # display-name folder and internal keys to AnimeGames/.agl/.
        return self.root

    @property
    def secrets_file(self) -> Path:
        return self.runtime_dir / "secrets.db"

    @property
    def state_file(self) -> Path:
        return self.runtime_dir / "state.json"

    @property
    def cache_dir(self) -> Path:
        return self.runtime_dir / "cache"

    def game_dir_for(self, title: str, fallback: str = "Game") -> Path:
        return self.root / sanitize_game_folder_name(title, fallback)

    def ensure(self) -> None:
        for directory in (
            self.root,
            self.runtime_dir,
            self.resources_dir,
            self.temp_dir,
            self.modules_dir,
            self.lock_files_dir,
            self.cache_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)


def normalize_key(key: str) -> str:
    """Mirror AGL runtime path.persist_dir key normalization."""
    cleaned = "".join(ch if ch.isascii() and ch.isalnum() else "_" for ch in key)
    cleaned = cleaned.strip("_").replace("__", "_")
    return cleaned


def game_data_dir_names(game_name: str) -> str:
    """Return the ``*-<normalized game name>`` suffix used by AGL persistent dirs."""
    return normalize_key(game_name)


def default_runner_path(repo_dir: Path | None = None) -> Path:
    env_bin = os.environ.get(RUNNER_ENV, "").strip()
    if env_bin:
        return Path(env_bin).expanduser()
    base = Path(repo_dir) if repo_dir is not None else Path(__file__).resolve().parent
    local = base / "bin" / DEFAULT_RUNNER_NAME
    if local.exists():
        return local
    # Repo-level default when called from the repo's agl_nas package.
    if base.name == "agl_nas":
        return base / "bin" / DEFAULT_RUNNER_NAME
    return base / "agl_nas" / "bin" / DEFAULT_RUNNER_NAME


def resolve_runner_bin(repo_dir: Path | None = None) -> Path | None:
    explicit = os.environ.get(RUNNER_ENV, "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        return path if path.is_file() and os.access(path, os.X_OK) else None
    candidates: list[Path] = []
    if repo_dir is not None:
        repo = Path(repo_dir)
        candidates.append(repo / "agl_nas" / "bin" / DEFAULT_RUNNER_NAME)
        candidates.append(repo / "bin" / DEFAULT_RUNNER_NAME)
    pkg_dir = Path(__file__).resolve().parent
    candidates.append(pkg_dir / "bin" / DEFAULT_RUNNER_NAME)
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return path
    found = shutil.which(DEFAULT_RUNNER_NAME)
    return Path(found) if found else None


@dataclass
class AglRunnerResult:
    ok: bool
    event: str
    payload: dict[str, Any]


class AglRunner:
    """Invoke the pinned headless AGL runner binary."""

    def __init__(
        self,
        layout: AglLayout,
        *,
        runner_bin: Path | None = None,
        repo_dir: Path | None = None,
        proxy: str | None = None,
        user_agent: str | None = None,
        timeout_ms: int | None = None,
        allow_process: bool = True,
        extra_read_paths: list[Path] | None = None,
        extra_write_paths: list[Path] | None = None,
    ) -> None:
        self.layout = layout
        self.repo_dir = Path(repo_dir) if repo_dir is not None else Path(__file__).resolve().parent
        self._runner_bin = runner_bin
        self.proxy = proxy
        self.user_agent = user_agent
        self.timeout_ms = timeout_ms
        self.allow_process = allow_process
        self.extra_read_paths = list(extra_read_paths or [])
        self.extra_write_paths = list(extra_write_paths or [])

    @property
    def runner_bin(self) -> Path:
        if self._runner_bin is not None:
            path = Path(self._runner_bin)
            if not path.is_file() or not os.access(path, os.X_OK):
                raise AglRunnerError(f"AGL headless runner is not executable: {path}")
            return path
        found = resolve_runner_bin(self.repo_dir)
        if found is None:
            raise AglRunnerError(
                "AGL headless runner is missing. Build it on the NAS with "
                "`./agl_nas/setup_backend.sh` (or set AGL_NAS_RUNNER_BIN)."
            )
        return found

    def _base_command(
        self,
        *,
        package_url: str,
        game_name: str,
        package_output: str = "integration",
        game_data_dir: Path | None = None,
        game_persist_key: str | None = None,
    ) -> list[str]:
        layout = self.layout
        cmd: list[str] = [
            str(self.runner_bin),
            "--package-url",
            package_url,
            "--output",
            package_output,
            "--game-name",
            game_name,
            "--game-persist-key",
            game_persist_key or game_name,
            "--resources-dir",
            str(layout.resources_dir),
            "--temp-dir",
            str(layout.temp_dir),
            "--modules-dir",
            str(layout.modules_dir),
            "--persistent-dir",
            str(layout.persistent_dir),
            "--secret-file",
            str(layout.secrets_file),
            "--lock-files-dir",
            str(layout.lock_files_dir),
            "--sandbox-read-path",
            str(layout.root),
            "--sandbox-write-path",
            str(layout.root),
        ]
        if game_data_dir is not None:
            cmd.extend(["--game-data-dir", str(game_data_dir)])
        for path in self.extra_read_paths:
            cmd.extend(["--sandbox-read-path", str(path)])
        for path in self.extra_write_paths:
            cmd.extend(["--sandbox-write-path", str(path)])
        if self.allow_process:
            cmd.extend(["--allow-process", "true"])
        else:
            cmd.extend(["--allow-process", "false"])
        if self.proxy:
            cmd.extend(["--proxy", self.proxy])
        if self.user_agent:
            cmd.extend(["--user-agent", self.user_agent])
        if self.timeout_ms is not None:
            cmd.extend(["--timeout", str(int(self.timeout_ms))])
        return cmd

    def _run_simple(self, cmd: list[str], *, timeout: float | None = None) -> dict[str, Any]:
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise AglRunnerError(f"AGL runner disappeared: {exc}") from exc
        with _ACTIVE_PROCS_LOCK:
            _ACTIVE_PROCS.add(proc)
        try:
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                _terminate_process_group(proc)
                raise AglRunnerError(f"AGL runner timed out after {timeout}s") from exc
            except BaseException:
                _terminate_process_group(proc)
                raise
        finally:
            with _ACTIVE_PROCS_LOCK:
                _ACTIVE_PROCS.discard(proc)
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

        result: dict[str, Any] | None = None
        for line in (stdout or "").splitlines():
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict) and payload.get("event") == "result":
                result = payload
        if proc.returncode != 0 or result is None or not result.get("ok", False):
            err = (stderr or stdout or "").strip()
            if result is not None and result.get("error"):
                err = str(result.get("error"))
            raise AglRunnerError(f"AGL runner failed (exit {proc.returncode}): {err[-2000:]}")
        return result

    def inspect(
        self,
        *,
        package_url: str,
        game_name: str,
        package_output: str = "integration",
        game_data_dir: Path | None = None,
        game_persist_key: str | None = None,
        timeout: float | None = 180.0,
    ) -> dict[str, Any]:
        self.layout.ensure()
        cmd = self._base_command(
            package_url=package_url,
            game_name=game_name,
            package_output=package_output,
            game_data_dir=game_data_dir,
            game_persist_key=game_persist_key,
        )
        cmd.append("inspect")
        return self._run_simple(cmd, timeout=timeout)

    def check(
        self,
        *,
        package_url: str,
        game_name: str,
        package_output: str = "integration",
        edition: str | None = None,
        game_data_dir: Path | None = None,
        game_persist_key: str | None = None,
        timeout: float | None = 180.0,
    ) -> dict[str, Any]:
        self.layout.ensure()
        cmd = self._base_command(
            package_url=package_url,
            game_name=game_name,
            package_output=package_output,
            game_data_dir=game_data_dir,
            game_persist_key=game_persist_key,
        )
        cmd.append("check")
        if edition:
            cmd.extend(["--edition", edition])
        return self._run_simple(cmd, timeout=timeout)

    def sync(
        self,
        *,
        package_url: str,
        game_name: str,
        package_output: str = "integration",
        edition: str | None = None,
        game_data_dir: Path | None = None,
        game_persist_key: str | None = None,
        on_event: EventCallback | None = None,
        log_cb: LogCallback | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        self.layout.ensure()
        cmd = self._base_command(
            package_url=package_url,
            game_name=game_name,
            package_output=package_output,
            game_data_dir=game_data_dir,
            game_persist_key=game_persist_key,
        )
        cmd.append("sync")
        if edition:
            cmd.extend(["--edition", edition])

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise AglRunnerError(f"AGL runner is missing: {exc}") from exc
        with _ACTIVE_PROCS_LOCK:
            _ACTIVE_PROCS.add(proc)

        result: dict[str, Any] | None = None
        stderr_lines: list[str] = []
        assert proc.stdout is not None
        assert proc.stderr is not None

        # Drain stderr in a small background thread so a verbose runner cannot
        # fill its pipe and deadlock while stdout is being streamed.
        def _drain_stderr() -> None:
            for line in proc.stderr:
                text = line.rstrip("\r\n")
                if text:
                    stderr_lines.append(text)
                    if log_cb is not None:
                        log_cb(text)

        reader = threading.Thread(target=_drain_stderr, daemon=True)
        reader.start()

        try:
            try:
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    if line.startswith("{"):
                        try:
                            event = json.loads(line)
                        except json.JSONDecodeError:
                            if log_cb is not None:
                                log_cb(line)
                            continue
                        if not isinstance(event, dict):
                            continue
                        if event.get("event") == "result":
                            result = event
                        elif on_event is not None:
                            on_event(event)
                    elif log_cb is not None:
                        log_cb(line)
                try:
                    rc = proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired as exc:
                    _terminate_process_group(proc)
                    raise AglRunnerError(f"AGL runner timed out after {timeout}s") from exc
            except BaseException:
                # Includes SystemExit/KeyboardInterrupt (cancel) and callback
                # failures (e.g. broken stdout pipe). Never leave the Rust
                # runner or its descendants holding files on the master mount.
                _terminate_process_group(proc)
                raise
        finally:
            with _ACTIVE_PROCS_LOCK:
                _ACTIVE_PROCS.discard(proc)
            try:
                proc.stdout.close()
            except OSError:
                pass
            try:
                proc.stderr.close()
            except OSError:
                pass
            reader.join(timeout=2.0)

        if rc != 0 or result is None or not result.get("ok", False):
            err = result.get("error") if result else None
            if not err:
                err = "\n".join(stderr_lines[-40:]) or f"exit code {rc}"
            raise AglRunnerError(f"AGL runner failed (exit {rc}): {err}")
        return result

    def set_setting(
        self,
        *,
        package_url: str,
        game_name: str,
        package_output: str = "integration",
        property_name: str,
        value: Any,
        game_data_dir: Path | None = None,
        game_persist_key: str | None = None,
        timeout: float | None = 180.0,
    ) -> dict[str, Any]:
        self.layout.ensure()
        cmd = self._base_command(
            package_url=package_url,
            game_name=game_name,
            package_output=package_output,
            game_data_dir=game_data_dir,
            game_persist_key=game_persist_key,
        )
        cmd.extend(
            [
                "set-setting",
                "--property",
                property_name,
                "--value",
                json.dumps(value, separators=(",", ":")),
            ]
        )
        return self._run_simple(cmd, timeout=timeout)
