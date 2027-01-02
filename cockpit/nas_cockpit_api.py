#!/usr/bin/env python3
"""
Cockpit WebUI Backend JSON API (`cockpit/nas_cockpit_api.py`)
=============================================================
Exposes a narrow, structured JSON CLI consumed by the Cockpit frontend via
`cockpit.spawn([...])`, delegating configuration, scheduling, clone serving,
game updates, and log inspection to the existing `nas_updater` scripts.
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import inspect
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any

# Avoid writing root-owned __pycache__/*.pyc inside the user's repo when invoked via sudo/Cockpit
if os.geteuid() == 0:
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent
for _p in (REPO_DIR, REPO_DIR / "steamcmd", REPO_DIR / "hoyo_sophon"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import nas_common as nc

aia: Any = nc.LazyModuleProxy("ai_advisor")
cs: Any = nc.LazyModuleProxy("clone_serving")
gpipe: Any = nc.LazyModuleProxy("fco.gpipe_client")
_hoyo_api: Any = nc.LazyModuleProxy("hoyo_nas.api")
_hoyo_engine: Any = nc.LazyModuleProxy("hoyo_nas.engine")
hoyo_scanner: Any = nc.LazyModuleProxy("hoyo_nas.scanner")
iotel: Any = nc.LazyModuleProxy("io_telemetry")
mg: Any = nc.LazyModuleProxy("manage_games")
mm: Any = nc.LazyModuleProxy("maintenance_mount")
mcc: Any = nc.LazyModuleProxy("merge_clone_changes")
rc_mod: Any = nc.LazyModuleProxy("refresh_clones")
steam_store: Any = nc.LazyModuleProxy("steam_store")
sm: Any = nc.LazyModuleProxy("storage_manager")
uag: Any = nc.LazyModuleProxy("update_all_games")
usl: Any = nc.LazyModuleProxy("update_steam_library")
wr: Any = nc.LazyModuleProxy("win_redirects")
zb: Any = nc.LazyModuleProxy("zfs_backend")

_ORIG_RUN_CAPTURE = nc.run_capture


def __getattr__(name: str) -> Any:
    if name == "HOYO_REGIONS":
        return _hoyo_api.REGIONS
    if name == "HoyoApiClient":
        return _hoyo_api.HoyoApiClient
    if name == "HoyoApiError":
        return _hoyo_api.HoyoApiError
    if name == "HoyoNasEngine":
        return _hoyo_engine.HoyoNasEngine
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

SCHEDULE_TARGETS = ("vm", "steam", "hoyo", "garena")
TARGET_TIMER_UNITS = {t: f"nas-game-updater-{t}.timer" for t in SCHEDULE_TARGETS}
TARGET_SERVICE_UNITS = {t: f"nas-game-updater-{t}.service" for t in SCHEDULE_TARGETS}
LEGACY_TIMER_UNIT = "nas-game-updater.timer"
LEGACY_SERVICE_UNIT = "nas-game-updater.service"
UPDATER_MANUAL_UNIT = "nas-game-updater-manual.service"
REFRESH_MANUAL_UNIT = "nas-clone-refresh-manual.service"
CLONE_CHANGES_MANUAL_UNIT = "nas-clone-changes-manual.service"
MANAGER_MANUAL_UNIT = "nas-game-manager-manual.service"
WATCHER_SERVICE_UNIT = "nas-clone-watcher.service"

ALLOWED_JOURNAL_UNITS = (
    *TARGET_SERVICE_UNITS.values(),
    LEGACY_SERVICE_UNIT,
    UPDATER_MANUAL_UNIT,
    REFRESH_MANUAL_UNIT,
    CLONE_CHANGES_MANUAL_UNIT,
    MANAGER_MANUAL_UNIT,
    WATCHER_SERVICE_UNIT,
)

ALL_STATUS_UNITS = (
    *TARGET_TIMER_UNITS.values(),
    *TARGET_SERVICE_UNITS.values(),
    LEGACY_TIMER_UNIT,
    LEGACY_SERVICE_UNIT,
    UPDATER_MANUAL_UNIT,
    REFRESH_MANUAL_UNIT,
    CLONE_CHANGES_MANUAL_UNIT,
    MANAGER_MANUAL_UNIT,
    WATCHER_SERVICE_UNIT,
)

SYSTEMD_PROPERTIES = (
    "Id",
    "LoadState",
    "ActiveState",
    "SubState",
    "UnitFileState",
    "Result",
    "ExecMainStatus",
    "MainPID",
    "ActiveEnterTimestampUSec",
    "StateChangeTimestampUSec",
    "NextElapseUSecRealtime",
    "LastTriggerUSec",
)

DEFAULT_DISCONNECT_DELAY_SEC = 5.0
DEFAULT_POLL_INTERVAL_SEC = 2.0
DEFAULT_LOCK_RETRY_SEC = 15.0
DEFAULT_LOG_MAX_BYTES = 256 * 1024
DEFAULT_LOG_LIST_LIMIT = 50

_CLONE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_STEAM_BRANCH_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_HOYO_BIZ_RE = re.compile(r"^[A-Za-z0-9_+-]{2,64}$")
_HOYO_AUDIO_RE = re.compile(r"^[a-z]{2,3}-[a-z]{2,4}$")
_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


class ApiError(Exception):
    """Structured application error serialized cleanly to JSON."""

    def __init__(
        self,
        code: str,
        message: str,
        detail: str = "",
        exit_code: int = 1,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail
        self.exit_code = exit_code
        self.extra = dict(extra or {})

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "code": self.code,
            "error": self.message,
        }
        if self.detail:
            payload["detail"] = self.detail
        if self.extra:
            payload.update(self.extra)
        return payload


@dataclass(frozen=True)
class ApiPaths:
    repo_dir: Path
    schedule_config: Path
    watcher_config: Path
    systemd_dir: Path
    lock_file: Path
    log_dir: Path
    vg: str
    master_lv: str
    thinpool_lv: str
    vm_name: str
    mount_dir: Path
    run_as_user: str
    python_bin: str
    clone_state_dir: Path = Path(str(mcc.DEFAULT_STATE_DIR))
    maintenance_state_dir: Path = Path(str(mm.DEFAULT_STATE_DIR))
    master_lio_backup: Path = cs.DEFAULT_MASTER_LIO_BACKUP_FILE
    vm_status_log: Path = Path("/tmp/fco_vm_status.log")
    progress_file: Path | None = None
    env_file: Path | None = None
    setup_mode_state_file: Path = Path("/var/lib/nas-game-updater/setup_mode_state.json")
    smart_cache_file: Path = sm.DEFAULT_SMART_CACHE_FILE
    storage_backend: str = nc.DEFAULT_STORAGE_BACKEND
    zfs_pool: str = ""
    zfs_parent_dataset: str = ""
    fco_wine_status_log: Path | None = None
    fco_wine_session_file: Path | None = None
    fco_wine_live_frame: Path | None = None

    def resolved_progress_file(self) -> Path:
        return self.progress_file or nc.progress_file_for_lock(self.lock_file)

    def resolved_queue_file(self) -> Path:
        return nc.install_queue_file_for_lock(self.lock_file)

    def resolved_storage_lock_file(self) -> Path:
        return nc.storage_lock_file_for_lock(self.lock_file)

    @classmethod
    def from_env(cls) -> ApiPaths:
        lock_file = Path(nc.resolve_env_value("NAS_LOCK_FILE", nc.DEFAULT_LOCK_FILE))
        backend = nc.resolve_default_storage_backend()
        zfs_pool = nc.resolve_default_zfs_pool()
        zfs_parent = nc.resolve_default_zfs_parent_dataset()
        return cls(
            repo_dir=REPO_DIR,
            schedule_config=Path(
                nc.resolve_env_value("NAS_SCHEDULE_CONFIG", "/etc/default/nas-game-updater")
            ),
            watcher_config=Path(
                nc.resolve_env_value("NAS_WATCHER_CONFIG", "/etc/default/nas-clone-watcher")
            ),
            systemd_dir=Path(
                nc.resolve_env_value("NAS_SYSTEMD_DIR", "/etc/systemd/system")
            ),
            lock_file=lock_file,
            log_dir=Path(
                nc.resolve_env_value("NAS_LOG_DIR", str(REPO_DIR / "logs"))
            ),
            vg=nc.resolve_default_vg(),
            master_lv=nc.resolve_env_value("NAS_MASTER_LV", nc.DEFAULT_MASTER_LV),
            thinpool_lv=nc.resolve_env_value("NAS_THINPOOL_LV", nc.DEFAULT_THINPOOL_LV),
            vm_name=nc.resolve_env_value("NAS_VM_NAME", nc.DEFAULT_VM_NAME),
            mount_dir=Path(
                nc.resolve_env_value("NAS_MOUNT_DIR", nc.DEFAULT_MOUNT_DIR)
            ),
            run_as_user=nc.resolve_default_run_as(),
            python_bin=sys.executable or "/usr/bin/python3",
            clone_state_dir=Path(
                nc.resolve_env_value(
                    "NAS_CLONE_STATE_DIR", str(mcc.DEFAULT_STATE_DIR)
                )
            ),
            maintenance_state_dir=Path(
                nc.resolve_env_value(
                    "NAS_MAINTENANCE_STATE_DIR", str(mm.DEFAULT_STATE_DIR)
                )
            ),
            master_lio_backup=Path(
                nc.resolve_env_value(
                    "NAS_MASTER_LIO_BACKUP",
                    str(cs.DEFAULT_MASTER_LIO_BACKUP_FILE),
                )
            ),
            vm_status_log=Path(
                nc.resolve_env_value("NAS_VM_STATUS_LOG", "/tmp/fco_vm_status.log")
            ),
            progress_file=nc.progress_file_for_lock(lock_file),
            env_file=nc.get_dotenv_path(),
            setup_mode_state_file=Path(
                nc.resolve_env_value(
                    "NAS_SETUP_MODE_STATE_FILE",
                    "/var/lib/nas-game-updater/setup_mode_state.json",
                )
            ),
            smart_cache_file=Path(
                nc.resolve_env_value(
                    "NAS_SMART_CACHE_FILE",
                    str(sm.DEFAULT_SMART_CACHE_FILE),
                )
            ),
            storage_backend=backend,
            zfs_pool=zfs_pool,
            zfs_parent_dataset=zfs_parent,
            fco_wine_status_log=(
                Path(nc.resolve_env_value("FCO_WINE_STATUS_LOG", ""))
                if nc.resolve_env_value("FCO_WINE_STATUS_LOG", "")
                else None
            ),
            fco_wine_session_file=(
                Path(nc.resolve_env_value("FCO_WINE_SESSION_FILE", ""))
                if nc.resolve_env_value("FCO_WINE_SESSION_FILE", "")
                else None
            ),
            fco_wine_live_frame=(
                Path(nc.resolve_env_value("FCO_WINE_LIVE_FRAME", ""))
                if nc.resolve_env_value("FCO_WINE_LIVE_FRAME", "")
                else None
            ),
        )


# ---------------------------------------------------------------------------
# Environment & Input Validation Helpers
# ---------------------------------------------------------------------------


def read_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE pairs from a systemd EnvironmentFile safely."""
    if not path.is_file():
        return {}
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}

    values: dict[str, str] = {}
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENV_LINE_RE.match(line.rstrip("\r"))
        if not match:
            continue
        key, raw = match.group(1), match.group(2).strip()
        if len(raw) >= 2 and (
            (raw[0] == '"' and raw[-1] == '"') or (raw[0] == "'" and raw[-1] == "'")
        ):
            raw = raw[1:-1]
        values[key] = raw
    return values


def validate_clone_names(raw: str) -> tuple[str, ...]:
    """Validate comma-separated LVM thin-clone LV names."""
    if not isinstance(raw, str):
        raise ApiError("VALIDATION_ERROR", "Clone list must be a string.", exit_code=2)
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ApiError(
            "VALIDATION_ERROR",
            "At least one clone LV name must be specified.",
            exit_code=2,
        )
    deduped: list[str] = []
    seen: set[str] = set()
    for name in parts:
        if not _CLONE_NAME_RE.match(name):
            raise ApiError(
                "VALIDATION_ERROR",
                f"Invalid clone LV name: {name!r}.",
                "Use alphanumeric characters, '.', '_', '+', or '-' (not starting with '-').",
                exit_code=2,
            )
        if name not in seen:
            seen.add(name)
            deduped.append(name)
    return tuple(deduped)


def validate_float_setting(
    raw: float | str,
    label: str,
    *,
    allow_zero: bool,
) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ApiError(
            "VALIDATION_ERROR",
            f"Invalid numeric value for {label}: {raw!r}.",
            exit_code=2,
        ) from exc
    if not math.isfinite(val):
        raise ApiError(
            "VALIDATION_ERROR",
            f"Invalid numeric value for {label}: {raw!r}.",
            exit_code=2,
        )
    if allow_zero and val < 0:
        raise ApiError(
            "VALIDATION_ERROR",
            f"{label} must be >= 0 (got {raw!r}).",
            exit_code=2,
        )
    if not allow_zero and val <= 0:
        raise ApiError(
            "VALIDATION_ERROR",
            f"{label} must be > 0 (got {raw!r}).",
            exit_code=2,
        )
    return val


def validate_steam_appids(
    raw: str, *, single: bool = False, forbid_shared_redist: bool = False
) -> tuple[str, ...]:
    if not isinstance(raw, str):
        raise ApiError("VALIDATION_ERROR", "Steam AppID must be a string.", exit_code=2)
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ApiError("VALIDATION_ERROR", "At least one Steam AppID is required.", exit_code=2)
    if single and len(parts) != 1:
        raise ApiError(
            "VALIDATION_ERROR",
            f"Expected a single Steam AppID, got: {raw!r}.",
            exit_code=2,
        )
    deduped: list[str] = []
    seen: set[str] = set()
    for part in parts:
        if not part.isdigit() or int(part) <= 0:
            raise ApiError(
                "VALIDATION_ERROR",
                f"Invalid Steam AppID {part!r}: must be a positive integer.",
                exit_code=2,
            )
        if forbid_shared_redist and part in usl.SHARED_REDIST_APPIDS:
            raise ApiError(
                "VALIDATION_ERROR",
                f"Refusing to uninstall Steamworks Common Redistributables (AppID {part}).",
                exit_code=2,
            )
        if part not in seen:
            seen.add(part)
            deduped.append(part)
    return tuple(deduped)


def validate_steam_branch(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not _STEAM_BRANCH_RE.match(cleaned):
        raise ApiError(
            "VALIDATION_ERROR",
            f"Invalid Steam branch {raw!r}. Use 1-64 characters matching [A-Za-z0-9._-].",
            exit_code=2,
        )
    return cleaned


def validate_steam_beta_password(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) > 128 or any(ch in cleaned for ch in ('"', "\\", "\n", "\r", "\t", "\x00")):
        raise ApiError(
            "VALIDATION_ERROR",
            "Invalid Steam beta password (must be <= 128 chars without quotes, backslashes, tabs, or newlines).",
            exit_code=2,
        )
    return cleaned


def validate_steam_language(raw: str) -> str:
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        return ""
    try:
        return usl._validate_steam_language(cleaned)
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc


def validate_hoyo_biz(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not _HOYO_BIZ_RE.match(cleaned):
        raise ApiError(
            "VALIDATION_ERROR",
            f"Invalid HoYoPlay game ID {raw!r} (e.g. nap_global, hk4e_global, hkrpg_global).",
            exit_code=2,
        )
    return cleaned


def validate_hoyo_biz_list(raw: str, *, single: bool = False) -> tuple[str, ...]:
    if not isinstance(raw, str):
        raise ApiError("VALIDATION_ERROR", "HoYoPlay game ID must be a string.", exit_code=2)
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ApiError(
            "VALIDATION_ERROR",
            "At least one HoYoPlay game ID is required (e.g. nap_global, hkrpg_global).",
            exit_code=2,
        )
    if single and len(parts) != 1:
        raise ApiError(
            "VALIDATION_ERROR",
            f"Expected a single HoYoPlay game ID, got: {raw!r}.",
            exit_code=2,
        )
    deduped: list[str] = []
    seen: set[str] = set()
    for part in parts:
        cleaned = validate_hoyo_biz(part)
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            deduped.append(cleaned)
    return tuple(deduped)


def validate_hoyo_regions(raw: str) -> tuple[str, ...]:
    parts = [p.strip().upper() for p in (raw or "").split(",") if p.strip()]
    if not parts:
        raise ApiError(
            "VALIDATION_ERROR",
            "At least one HoYoPlay region is required (OSREL, CNREL).",
            exit_code=2,
        )
    deduped: list[str] = []
    seen: set[str] = set()
    for reg in parts:
        if reg not in _hoyo_api.REGIONS:
            raise ApiError(
                "VALIDATION_ERROR",
                f"Unknown HoYoPlay region {reg!r}. Valid: {', '.join(sorted(_hoyo_api.REGIONS))}.",
                exit_code=2,
            )
        if reg not in seen:
            seen.add(reg)
            deduped.append(reg)
    return tuple(deduped)


def validate_hoyo_audio(raw: str) -> tuple[str, ...]:
    parts = [p.strip() for p in (raw or "").split(",") if p.strip()]
    normalized = hoyo_scanner.normalize_audio_langs(parts)
    if not normalized:
        raise ApiError(
            "VALIDATION_ERROR",
            "Specify at least one HoYo voice pack (e.g. ja-jp, en-us, zh-cn, ko-kr).",
            exit_code=2,
        )
    for code in normalized:
        if not _HOYO_AUDIO_RE.match(code):
            raise ApiError(
                "VALIDATION_ERROR",
                f"Invalid HoYo voice pack code {code!r} (expected e.g. ja-jp, en-us, zh-cn, ko-kr).",
                exit_code=2,
            )
    return tuple(normalized)


def format_float_clean(val: float) -> str:
    if float(val).is_integer():
        return str(int(val))
    return f"{val:g}"


def is_privileged() -> bool:
    if os.geteuid() == 0:
        return True
    return os.environ.get("NAS_ALLOW_NONROOT_TEST") == "1"


def require_privileged(action_label: str) -> None:
    if not is_privileged():
        raise ApiError(
            "PERMISSION_DENIED",
            f"Administrative privileges are required to {action_label}.",
            "Enable Administrative Access in Cockpit or run with sudo.",
            exit_code=1,
        )


# ---------------------------------------------------------------------------
# Systemd, Timezone, and Lock Inspection Helpers
# ---------------------------------------------------------------------------


def parse_systemd_timestamp(raw: str) -> tuple[str | None, int | None]:
    """
    Parse a systemd timestamp property value into `(iso_or_display, epoch_ms)`.
    Supports `@epoch[.usec]`, raw integer epoch/microseconds, and human strings.
    """
    cleaned = (raw or "").strip()
    if not cleaned or cleaned.lower() in {"0", "n/a", "none", "-", "infinity"}:
        return None, None

    if cleaned.startswith("@"):
        num_part = cleaned[1:].strip()
        try:
            sec = float(num_part)
        except ValueError:
            return cleaned, None
        if sec <= 0 or not math.isfinite(sec):
            return None, None
        epoch_ms = int(round(sec * 1000.0))
        dt = datetime.fromtimestamp(sec, tz=timezone.utc).astimezone()
        return dt.isoformat(timespec="seconds"), epoch_ms

    if cleaned.isdigit():
        num = int(cleaned)
        if num <= 0:
            return None, None
        sec = num / 1_000_000.0 if num >= 10**12 else float(num)
        epoch_ms = int(round(sec * 1000.0))
        dt = datetime.fromtimestamp(sec, tz=timezone.utc).astimezone()
        return dt.isoformat(timespec="seconds"), epoch_ms

    for fmt in (
        "%a %Y-%m-%d %H:%M:%S %Z",
        "%a %Y-%m-%d %H:%M:%S %z",
        "%Y-%m-%d %H:%M:%S %Z",
        "%Y-%m-%d %H:%M:%S %z",
        "%Y-%m-%d %H:%M:%S",
    ):
        try:
            dt = datetime.strptime(cleaned, fmt)
            if dt.tzinfo is None:
                dt = dt.astimezone()
            return dt.isoformat(timespec="seconds"), int(round(dt.timestamp() * 1000.0))
        except ValueError:
            continue

    return cleaned, None


def _default_unit_dict(unit_name: str, unit_file_exists: bool = False) -> dict[str, Any]:
    return {
        "id": unit_name,
        "installed": unit_file_exists,
        "load_state": "unknown",
        "active_state": "unknown",
        "sub_state": "unknown",
        "unit_file_state": "unknown",
        "enabled": False,
        "running": False,
        "result": "",
        "exec_main_status": None,
        "main_pid": None,
        "active_enter_iso": None,
        "active_enter_epoch_ms": None,
        "state_change_iso": None,
        "state_change_epoch_ms": None,
        "next_elapse_iso": None,
        "next_elapse_epoch_ms": None,
        "last_trigger_iso": None,
        "last_trigger_epoch_ms": None,
    }


def _parse_optional_int(raw: str | None) -> int | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError:
        return None


def _normalize_unit_props(
    unit_name: str,
    props: dict[str, str],
    systemd_dir: Path,
) -> dict[str, Any]:
    unit_file_exists = (systemd_dir / unit_name).is_file()
    load_state = props.get("LoadState", "unknown") or "unknown"
    active_state = props.get("ActiveState", "unknown") or "unknown"
    sub_state = props.get("SubState", "unknown") or "unknown"
    unit_file_state = props.get("UnitFileState", "unknown") or "unknown"
    enabled = unit_file_state in {"enabled", "enabled-runtime", "static", "alias"}
    installed = unit_file_exists or (load_state not in {"unknown", "not-found"})

    active_enter_iso, active_enter_ms = parse_systemd_timestamp(
        props.get("ActiveEnterTimestampUSec", "")
    )
    state_change_iso, state_change_ms = parse_systemd_timestamp(
        props.get("StateChangeTimestampUSec", "")
    )
    next_elapse_iso, next_elapse_ms = parse_systemd_timestamp(
        props.get("NextElapseUSecRealtime", "")
    )
    last_trigger_iso, last_trigger_ms = parse_systemd_timestamp(
        props.get("LastTriggerUSec", "")
    )

    main_pid = _parse_optional_int(props.get("MainPID"))
    if main_pid == 0:
        main_pid = None

    return {
        "id": props.get("Id") or unit_name,
        "installed": installed,
        "load_state": load_state,
        "active_state": active_state,
        "sub_state": sub_state,
        "unit_file_state": unit_file_state,
        "enabled": enabled,
        "running": active_state in {"active", "activating", "deactivating", "reloading"},
        "result": props.get("Result", ""),
        "exec_main_status": _parse_optional_int(props.get("ExecMainStatus")),
        "main_pid": main_pid,
        "active_enter_iso": active_enter_iso,
        "active_enter_epoch_ms": active_enter_ms,
        "state_change_iso": state_change_iso,
        "state_change_epoch_ms": state_change_ms,
        "next_elapse_iso": next_elapse_iso,
        "next_elapse_epoch_ms": next_elapse_ms,
        "last_trigger_iso": last_trigger_iso,
        "last_trigger_epoch_ms": last_trigger_ms,
    }


def query_systemd_units(
    unit_names: Sequence[str],
    systemd_dir: Path,
) -> dict[str, dict[str, Any]]:
    """Query unit properties via `systemctl show`, falling back on older systemd."""
    results: dict[str, dict[str, Any]] = {
        name: _default_unit_dict(name, (systemd_dir / name).is_file())
        for name in unit_names
    }
    if not unit_names or not shutil.which("systemctl"):
        return results

    prop_arg = ",".join(SYSTEMD_PROPERTIES)
    base_args = ["systemctl", "show", "-p", prop_arg]
    res = nc.run_capture([*base_args, "--timestamp=unix", *unit_names], timeout=15)
    if res.returncode != 0:
        res = nc.run_capture([*base_args, *unit_names], timeout=15)
    if res.returncode != 0 or not res.stdout.strip():
        return results

    blocks: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in res.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            if current:
                blocks.append(current)
                current = {}
            continue
        if "=" in line:
            key, val = line.split("=", 1)
            current[key.strip()] = val.strip()
    if current:
        blocks.append(current)

    for idx, props in enumerate(blocks):
        unit_id = props.get("Id", "").strip()
        if not unit_id and idx < len(unit_names):
            unit_id = unit_names[idx]
        if unit_id in results:
            results[unit_id] = _normalize_unit_props(unit_id, props, systemd_dir)

    return results


def _read_tz_from_etc() -> str | None:
    tz_file = Path("/etc/timezone")
    if tz_file.is_file():
        txt = nc.read_text_safe(tz_file)
        if txt:
            first = txt.splitlines()[0].strip()
            if first:
                return first
    localtime = Path("/etc/localtime")
    if localtime.is_symlink():
        try:
            target = os.readlink(localtime)
            marker = "zoneinfo/"
            idx = target.find(marker)
            if idx >= 0:
                zone = target[idx + len(marker) :].strip("/")
                if zone:
                    return zone
        except OSError:
            pass
    return None


def get_host_timezone() -> str:
    # Fast zero-subprocess lookup on Linux hosts; still honors mocked nc.run_capture in tests.
    if nc.run_capture is _ORIG_RUN_CAPTURE:
        tz_fast = _read_tz_from_etc()
        if tz_fast:
            return tz_fast
    if shutil.which("timedatectl"):
        res = nc.run_capture(["timedatectl", "show", "-p", "Timezone", "--value"], timeout=10)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    tz_etc = _read_tz_from_etc()
    if tz_etc:
        return tz_etc
    return time.tzname[0] or "UTC"


def _make_timer_props_lookup(
    units: Mapping[str, Mapping[str, Any]],
) -> Callable[[str], dict[str, str] | None]:
    """Reuse already-queried systemd unit properties without spawning extra `systemctl` calls."""

    def _lookup(unit_name: str) -> dict[str, str] | None:
        info = units.get(unit_name)
        if not isinstance(info, Mapping):
            return None
        next_ms = info.get("next_elapse_epoch_ms")
        next_val = f"@{next_ms / 1000.0:.3f}" if isinstance(next_ms, (int, float)) else ""
        return {
            "LoadState": str(info.get("load_state") or ""),
            "ActiveState": str(info.get("active_state") or ""),
            "NextElapseUSecRealtime": next_val,
        }

    return _lookup


def read_lock_pid(lock_file: Path) -> int | None:
    for candidate in (lock_file, Path("/tmp") / lock_file.name):
        if not candidate.is_file():
            continue
        txt = nc.read_text_safe(candidate)
        if txt.isdigit():
            return int(txt)
    return None


def detect_active_job(
    units: dict[str, dict[str, Any]],
    lock_busy: bool,
    lock_pid: int | None,
) -> dict[str, Any]:
    """Identify any currently running update/refresh unit or external lock holder."""
    candidates = (
        (UPDATER_MANUAL_UNIT, "update"),
        (REFRESH_MANUAL_UNIT, "refresh"),
        (CLONE_CHANGES_MANUAL_UNIT, "clone-changes"),
        (MANAGER_MANUAL_UNIT, "manage"),
        (TARGET_SERVICE_UNITS["vm"], "update"),
        (TARGET_SERVICE_UNITS["steam"], "update"),
        (TARGET_SERVICE_UNITS["hoyo"], "update"),
        (TARGET_SERVICE_UNITS["garena"], "update"),
        (LEGACY_SERVICE_UNIT, "update"),
    )
    for unit_name, kind in candidates:
        info = units.get(unit_name, {})
        if info.get("active_state") in {"active", "activating", "deactivating"}:
            return {
                "running": True,
                "unit": unit_name,
                "kind": kind,
                "active_state": info.get("active_state"),
                "sub_state": info.get("sub_state"),
                "pid": info.get("main_pid") or lock_pid,
                "started_iso": info.get("active_enter_iso"),
                "started_epoch_ms": info.get("active_enter_epoch_ms"),
            }
    if lock_busy:
        return {
            "running": True,
            "unit": None,
            "kind": "external",
            "active_state": "locked",
            "sub_state": "busy",
            "pid": lock_pid,
            "started_iso": None,
            "started_epoch_ms": None,
        }
    return {
        "running": False,
        "unit": None,
        "kind": None,
        "active_state": "idle",
        "sub_state": "idle",
        "pid": None,
        "started_iso": None,
        "started_epoch_ms": None,
    }


def _check_busy_or_raise(paths: ApiPaths, units: dict[str, dict[str, Any]]) -> None:
    lock_busy = nc.is_lock_busy(paths.lock_file)
    lock_pid = read_lock_pid(paths.lock_file) if lock_busy else None
    job = detect_active_job(units, lock_busy, lock_pid)
    if job["running"]:
        if job["unit"]:
            msg = f"Another task is already running ({job['unit']})."
        elif lock_pid:
            msg = f"Updater lock {paths.lock_file} is held by PID {lock_pid}."
        else:
            msg = f"Updater lock {paths.lock_file} is currently busy."
        raise ApiError("LOCK_BUSY", msg, "Wait for the current operation to finish.")


# ---------------------------------------------------------------------------
# Subcommand Handlers
# ---------------------------------------------------------------------------


def _maintenance_guard(paths: ApiPaths, action_label: str) -> None:
    managed = mm.managed_targets(
        paths.vg, _configured_clones(paths), paths.maintenance_state_dir
    )
    if managed:
        labels = ", ".join("master" if t == mm.MASTER_TARGET else t for t in managed)
        raise ApiError(
            "MAINTENANCE_MOUNTED",
            f"Cannot {action_label} while maintenance mount(s) are active: {labels}.",
            "Switch the maintenance mount switch OFF for each target first.",
        )


def _safe_get_lv_info(
    vg: str,
    lv: str,
    warnings: list[str],
    *,
    backend: str | None = None,
) -> nc.LvInfo | None:
    try:
        return nc.query_lv_info(vg, lv, backend=backend)
    except (OSError, subprocess.TimeoutExpired) as exc:
        kind = "ZFS ZVOL" if nc.is_zfs_backend(backend) else "LVM LV"
        warnings.append(f"Unable to query {kind} {vg}/{lv}: {exc}")
        return None


def _safe_get_lvs_info(
    vg: str,
    lvs: Sequence[str],
    warnings: list[str],
    *,
    backend: str | None = None,
) -> dict[str, nc.LvInfo | None]:
    try:
        return nc.get_lvs_info(vg, lvs, backend=backend)
    except (OSError, subprocess.TimeoutExpired) as exc:
        joined = ", ".join(f"{vg}/{lv}" for lv in lvs)
        kind = "ZFS ZVOLs" if nc.is_zfs_backend(backend) else "LVM LVs"
        warnings.append(f"Unable to query {kind} ({joined}): {exc}")
        return {lv: None for lv in lvs}


def _safe_is_mountpoint(path: Path, warnings: list[str]) -> bool:
    try:
        return nc.is_mountpoint(path)
    except (OSError, subprocess.TimeoutExpired) as exc:
        warnings.append(f"Unable to check mountpoint {path}: {exc}")
        return False


def _safe_find_mounted_children(dev_path: str, warnings: list[str]) -> list[tuple[str, str]]:
    try:
        return nc.find_mounted_children(dev_path)
    except (OSError, subprocess.TimeoutExpired) as exc:
        warnings.append(f"Unable to inspect mounted children for {dev_path}: {exc}")
        return []


def cmd_status(paths: ApiPaths) -> dict[str, Any]:
    sched_env = read_env_file(paths.schedule_config)
    watch_env = read_env_file(paths.watcher_config)

    config_warnings: list[str] = []

    raw_vm_times = sched_env.get("VM_UPDATE_TIMES", "")
    raw_legacy_times = sched_env.get("UPDATE_TIMES", "")
    raw_times = raw_vm_times or raw_legacy_times
    times_key = "VM_UPDATE_TIMES" if raw_vm_times else "UPDATE_TIMES"
    if raw_times:
        try:
            update_times = nc.parse_schedule_times(raw_times)
        except ValueError as exc:
            config_warnings.append(f"Invalid {times_key} in {paths.schedule_config}: {exc}")
            update_times = nc.DEFAULT_UPDATE_TIMES
    else:
        update_times = nc.DEFAULT_UPDATE_TIMES

    raw_steam_interval = sched_env.get("STEAM_UPDATE_INTERVAL_MIN", "")
    if raw_steam_interval:
        try:
            steam_interval_min = nc.parse_interval_minutes(raw_steam_interval)
        except ValueError as exc:
            config_warnings.append(
                f"Invalid STEAM_UPDATE_INTERVAL_MIN in {paths.schedule_config}: {exc}"
            )
            steam_interval_min = nc.DEFAULT_UPDATE_INTERVAL_MIN
    else:
        steam_interval_min = nc.DEFAULT_UPDATE_INTERVAL_MIN

    raw_hoyo_interval = sched_env.get("HOYO_UPDATE_INTERVAL_MIN", "")
    if raw_hoyo_interval:
        try:
            hoyo_interval_min = nc.parse_interval_minutes(raw_hoyo_interval)
        except ValueError as exc:
            config_warnings.append(
                f"Invalid HOYO_UPDATE_INTERVAL_MIN in {paths.schedule_config}: {exc}"
            )
            hoyo_interval_min = nc.DEFAULT_UPDATE_INTERVAL_MIN
    else:
        hoyo_interval_min = nc.DEFAULT_UPDATE_INTERVAL_MIN

    raw_garena_mode = sched_env.get("GARENA_SCHEDULE_MODE", "")
    if raw_garena_mode:
        try:
            garena_schedule_mode = nc.parse_garena_schedule_mode(raw_garena_mode)
        except ValueError as exc:
            config_warnings.append(
                f"Invalid GARENA_SCHEDULE_MODE in {paths.schedule_config}: {exc}"
            )
            garena_schedule_mode = nc.DEFAULT_GARENA_SCHEDULE_MODE
    else:
        garena_schedule_mode = nc.DEFAULT_GARENA_SCHEDULE_MODE

    raw_garena_times = sched_env.get("GARENA_UPDATE_TIMES", "")
    if raw_garena_times:
        try:
            garena_times = nc.parse_schedule_times(raw_garena_times)
        except ValueError as exc:
            config_warnings.append(
                f"Invalid GARENA_UPDATE_TIMES in {paths.schedule_config}: {exc}"
            )
            garena_times = nc.DEFAULT_GARENA_UPDATE_TIMES
    else:
        garena_times = nc.DEFAULT_GARENA_UPDATE_TIMES

    raw_garena_interval = sched_env.get("GARENA_UPDATE_INTERVAL_MIN", "")
    if raw_garena_interval:
        try:
            garena_interval_min = nc.parse_custom_interval_minutes(raw_garena_interval)
        except ValueError as exc:
            config_warnings.append(
                f"Invalid GARENA_UPDATE_INTERVAL_MIN in {paths.schedule_config}: {exc}"
            )
            garena_interval_min = nc.DEFAULT_GARENA_INTERVAL_MIN
    else:
        garena_interval_min = nc.DEFAULT_GARENA_INTERVAL_MIN

    raw_auto_refresh = sched_env.get("AUTO_REFRESH_CLONES")
    try:
        auto_refresh_clones = nc.parse_bool_flag(
            raw_auto_refresh, default=True, name="AUTO_REFRESH_CLONES"
        )
    except ValueError as exc:
        config_warnings.append(f"Invalid AUTO_REFRESH_CLONES in {paths.schedule_config}: {exc}")
        auto_refresh_clones = True

    raw_clones = watch_env.get("WATCH_CLONES") or watch_env.get("CLONES") or ""
    if raw_clones:
        if raw_clones.strip().lower() == "none":
            clones = ()
        else:
            try:
                clones = validate_clone_names(raw_clones)
            except ApiError as exc:
                config_warnings.append(f"Invalid WATCH_CLONES in {paths.watcher_config}: {exc.message}")
                clones = nc.DEFAULT_CLONES
    else:
        env_clones = nc.resolve_env_value("NAS_CLONES", "", env_file=paths.env_file)
        if env_clones:
            if env_clones.strip().lower() == "none":
                clones = ()
            else:
                try:
                    clones = validate_clone_names(env_clones)
                except ApiError as exc:
                    config_warnings.append(f"Invalid NAS_CLONES in .env: {exc.message}")
                    clones = nc.DEFAULT_CLONES
        else:
            clones = nc.DEFAULT_CLONES

    try:
        disconnect_delay_sec = nc.parse_env_float(
            ("DISCONNECT_DELAY_SEC", "DEBOUNCE_SEC"),
            DEFAULT_DISCONNECT_DELAY_SEC,
            env=watch_env,
        )
        if disconnect_delay_sec < 0:
            raise ValueError("must be >= 0")
    except ValueError as exc:
        config_warnings.append(f"Invalid DISCONNECT_DELAY_SEC in {paths.watcher_config}: {exc}")
        disconnect_delay_sec = DEFAULT_DISCONNECT_DELAY_SEC

    try:
        poll_interval_sec = nc.parse_env_float(
            ("POLL_INTERVAL_SEC", "POLL_INTERVAL"),
            DEFAULT_POLL_INTERVAL_SEC,
            env=watch_env,
        )
        if poll_interval_sec <= 0:
            raise ValueError("must be > 0")
    except ValueError as exc:
        config_warnings.append(f"Invalid POLL_INTERVAL_SEC in {paths.watcher_config}: {exc}")
        poll_interval_sec = DEFAULT_POLL_INTERVAL_SEC

    try:
        lock_retry_sec = nc.parse_env_float(
            ("LOCK_RETRY_SEC",),
            DEFAULT_LOCK_RETRY_SEC,
            env=watch_env,
        )
        if lock_retry_sec <= 0:
            raise ValueError("must be > 0")
    except ValueError as exc:
        config_warnings.append(f"Invalid LOCK_RETRY_SEC in {paths.watcher_config}: {exc}")
        lock_retry_sec = DEFAULT_LOCK_RETRY_SEC

    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    lock_busy = nc.is_lock_busy(paths.lock_file)
    lock_pid = read_lock_pid(paths.lock_file) if lock_busy else None
    active_job = detect_active_job(units, lock_busy, lock_pid)

    raw_progress = nc.read_progress_file(paths.resolved_progress_file())
    job_progress: dict[str, Any] | None = None
    last_job_progress: dict[str, Any] | None = None
    now_epoch = time.time()
    if active_job["running"]:
        is_deactivating = active_job.get("active_state") == "deactivating"
        if (
            raw_progress is not None
            and raw_progress.get("state") in {"running", "cancelling", "starting"}
        ):
            job_progress = dict(raw_progress)
            if is_deactivating:
                job_progress["state"] = "cancelling"
                job_progress["stage"] = "cancelling"
                job_progress["cancellable"] = False
        else:
            job_progress = {
                "unit": active_job.get("unit"),
                "action": active_job.get("kind") or "running",
                "target_type": "",
                "target_id": "",
                "target_name": "",
                "state": "cancelling" if is_deactivating else "running",
                "phase": "preparing",
                "stage": "cancelling" if is_deactivating else "starting",
                "message": "Cancelling job and unmounting safely..." if is_deactivating else "Running...",
                "percent": None,
                "bytes_done": None,
                "bytes_total": None,
                "net_rx_bps": None,
                "net_tx_bps": None,
                "disk_read_bps": None,
                "disk_write_bps": None,
                "net_rx_bytes": 0,
                "net_tx_bytes": 0,
                "disk_read_bytes": 0,
                "disk_write_bytes": 0,
                "items_done": None,
                "items_total": None,
                "started_at": now_epoch,
                "updated_at": now_epoch,
                "finished_at": None,
                "cancellable": not is_deactivating,
                "error": None,
            }
        if active_job.get("unit"):
            # The systemd unit detected as active is authoritative. Progress files
            # from older scheduled runs hard-coded the legacy unit name, which made
            # `cancel-job --unit` fail with UNIT_MISMATCH.
            job_progress["unit"] = active_job["unit"]
        started_at = job_progress.get("started_at")
        if isinstance(started_at, (int, float)) and started_at > 0:
            job_progress["elapsed_sec"] = max(0, int(now_epoch - float(started_at)))
        elif active_job.get("started_epoch_ms"):
            job_progress["elapsed_sec"] = max(
                0, int(now_epoch - float(active_job["started_epoch_ms"]) / 1000.0)
            )
        active_job["cancellable"] = bool(job_progress.get("cancellable", True)) and not is_deactivating
        active_job["progress"] = job_progress
    else:
        active_job["cancellable"] = False
        active_job["progress"] = None
        if raw_progress is not None and raw_progress.get("state") in {"completed", "cancelled", "failed"}:
            finished_at = raw_progress.get("finished_at") or raw_progress.get("updated_at")
            if isinstance(finished_at, (int, float)) and (now_epoch - float(finished_at)) <= 600.0:
                last_job_progress = dict(raw_progress)

    is_zfs = nc.is_zfs_backend(paths.storage_backend)
    lvs_to_query = (paths.master_lv, *clones) if is_zfs else (paths.thinpool_lv, paths.master_lv, *clones)
    all_lvs = _safe_get_lvs_info(
        paths.vg, lvs_to_query, config_warnings, backend=paths.storage_backend
    )
    thinpool_info = None if is_zfs else all_lvs.get(paths.thinpool_lv)
    master_info = all_lvs.get(paths.master_lv)
    vm_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
    host_mounted = _safe_is_mountpoint(paths.mount_dir, config_warnings)
    mounted_children = _safe_find_mounted_children(
        nc.volume_dev_path(paths.vg, paths.master_lv, backend=paths.storage_backend),
        config_warnings,
    )

    zfs_pool_summary: dict[str, Any] | None = None
    zfs_arc_summary: dict[str, Any] | None = None
    zfs_master_snaps: list[dict[str, Any]] = []
    if is_zfs:
        try:
            zfs_pool_summary = zb.query_pool_headroom(paths.vg)
            zfs_arc_summary = zb.read_zfs_arc_stats()
            if master_info is not None:
                zfs_master_snaps = zb.list_zfs_snapshots(
                    zb.zvol_dataset_name(paths.vg, paths.master_lv)
                )
        except Exception as exc:
            config_warnings.append(f"Unable to query ZFS pool/ARC status: {exc}")

    serving_cfg = cs.ServingConfig(
        vg=paths.vg,
        master_lv=paths.master_lv,
        clones=clones,
        mount_dir=paths.mount_dir,
        vm_name=paths.vm_name,
        run_as_user=paths.run_as_user,
        storage_backend=paths.storage_backend,
    )
    try:
        master_iscsi = _call_cs_with_backend(
            cs.get_master_iscsi_status,
            paths.vg,
            paths.master_lv,
            storage_backend=paths.storage_backend,
            backup_file=paths.master_lio_backup,
        )
    except Exception as exc:
        config_warnings.append(f"Unable to query master LIO status: {exc}")
        master_iscsi = {
            "exposed": False,
            "state": "UNEXPOSED",
            "backstores": [],
            "targets": [],
            "active_sessions": [],
            "has_saved_backup": False,
            "saved_backstores": [],
            "saved_targets": [],
            "acl_mode": "",
            "initiator_iqns": [],
            "backup_file": str(paths.master_lio_backup),
            "can_expose": False,
            "can_unexpose": False,
        }

    prefetched_holders: nc.OpenLvHolders | None = None
    try:
        if cs.verify_master_quiescent is cs._ORIG_VERIFY_MASTER_QUIESCENT:
            if master_info is not None and master_info.is_open:
                prefetched_holders = cs.inspect_lv_holders(paths.vg, paths.master_lv)
            cs.verify_master_quiescent(
                serving_cfg,
                vm_state=vm_state,
                host_mounted=host_mounted,
                mounted_children=mounted_children,
                lv_info=master_info,
                lv_info_provided=True,
                holders=prefetched_holders,
            )
        else:
            cs.verify_master_quiescent(serving_cfg)
        master_quiescent = True
        vm_label = (
            f"VM '{paths.vm_name}' is {vm_state}"
            if vm_state == "STOPPED"
            else f"VM '{paths.vm_name}' is not set up ({vm_state})"
        )
        master_detail = f"{vm_label} and {paths.vg}/{paths.master_lv} is closed."
    except nc.SafetyAbortError as exc:
        master_quiescent = False
        master_detail = str(exc)
        if master_iscsi["exposed"] and master_iscsi["active_sessions"]:
            master_detail = (
                "Master LV has active iSCSI session(s): "
                f"{'; '.join(master_iscsi['active_sessions'])}. "
                "Disconnect client before mounting, updating, or unexposing."
            )
        elif (
            master_iscsi["exposed"]
            and not master_iscsi["active_sessions"]
            and nc.is_vm_quiescent_state(vm_state)
            and not host_mounted
            and not mounted_children
        ):
            holders = prefetched_holders
            if holders is None:
                try:
                    holders = cs.inspect_lv_holders(paths.vg, paths.master_lv)
                except (OSError, subprocess.TimeoutExpired):
                    holders = None
            if (
                holders is not None
                and bool(holders.lio_backstores)
                and not holders.mounts
                and not holders.dm_holders
                and not holders.loop_devs
                and not holders.tgt_luns
                and not holders.processes
            ):
                master_quiescent = True
                vm_label = (
                    f"VM '{paths.vm_name}' is {vm_state}"
                    if vm_state == "STOPPED"
                    else f"VM '{paths.vm_name}' is not set up ({vm_state})"
                )
                master_detail = (
                    f"{vm_label}. Master LV is exposed via LIO "
                    f"({', '.join(master_iscsi['backstores'])}, idle — "
                    "auto-detached during scans/updates/refreshes)."
                )
    except (OSError, subprocess.TimeoutExpired) as exc:
        master_quiescent = False
        master_detail = f"Unable to verify master quiescence: {exc}"

    try:
        if cs.get_clone_serving_statuses is cs._ORIG_GET_CLONE_SERVING_STATUSES:
            clone_statuses = cs.get_clone_serving_statuses(
                paths.vg, clones, lv_infos=all_lvs, backend=paths.storage_backend
            )
        else:
            clone_statuses = _call_cs_with_backend(
                cs.get_clone_serving_statuses,
                paths.vg,
                clones,
                storage_backend=paths.storage_backend,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        config_warnings.append(f"Unable to query clone serving status: {exc}")
        clone_statuses = {
            c: cs.CloneServingStatus(clone_lv=c, vg=paths.vg) for c in clones
        }

    maintenance_cfg = _maintenance_config(paths)
    try:
        maintenance_mounts = mm.collect_status(maintenance_cfg)
    except (OSError, subprocess.TimeoutExpired, mm.MaintenanceMountError) as exc:
        config_warnings.append(f"Unable to read maintenance mount state: {exc}")
        maintenance_mounts = {"state_dir": str(paths.maintenance_state_dir), "master": None, "clones": []}

    master_mount = maintenance_mounts.get("master") or {}
    if master_mount.get("mounted") or master_mount.get("managed"):
        master_mount["can_mount"] = bool(master_mount.get("mounted"))
        master_mount["reason"] = (
            "Unmount the maintenance volume to release it"
            if master_mount.get("mounted")
            else "A stale maintenance state will be repaired automatically"
        )
    elif master_info is None:
        master_mount["can_mount"] = False
        master_mount["reason"] = "Master LV is missing"
    elif not nc.is_vm_quiescent_state(vm_state):
        master_mount["can_mount"] = False
        master_mount["reason"] = f"Stop VM '{paths.vm_name}' before mounting the master"
    elif host_mounted:
        master_mount["can_mount"] = False
        master_mount["reason"] = f"{paths.mount_dir} is already mounted by another process"
    elif master_iscsi.get("active_sessions"):
        master_mount["can_mount"] = False
        master_mount["reason"] = "Disconnect the active master iSCSI client first"
    else:
        master_mount["can_mount"] = True
        master_mount["reason"] = "Mount lv_game_master on the host for maintenance"
    maintenance_mounts["master"] = master_mount

    clone_mounts_by_lv = {
        entry.get("target"): entry for entry in maintenance_mounts.get("clones") or []
    }
    for clone_lv in clones:
        entry = clone_mounts_by_lv.get(clone_lv) or {}
        st = clone_statuses.get(clone_lv)
        if entry.get("mounted") or entry.get("managed"):
            entry["can_mount"] = bool(entry.get("mounted"))
            entry["reason"] = (
                "Unmount to release the clone"
                if entry.get("mounted")
                else "A stale maintenance state will be repaired automatically"
            )
        elif st is None or not st.lv_exists:
            entry["can_mount"] = False
            entry["reason"] = "Clone LV is missing"
        elif st.active_sessions or st.state == cs.CLONE_STATE_ACTIVE:
            entry["can_mount"] = False
            entry["reason"] = "Disconnect the client before mounting the clone"
        else:
            entry["can_mount"] = True
            entry["reason"] = "Mount this clone on the host for maintenance"
        entry["target"] = clone_lv
        clone_mounts_by_lv[clone_lv] = entry
    maintenance_mounts["clones"] = [clone_mounts_by_lv[c] for c in clones]

    legacy_timer_unit = units[LEGACY_TIMER_UNIT]
    legacy_timer_installed = bool(legacy_timer_unit["installed"])
    if legacy_timer_installed:
        config_warnings.append(
            f"Legacy combined timer ({LEGACY_TIMER_UNIT}) is still installed; "
            "click Install & Enable on a schedule or run 'sudo ./install_schedule.sh' to migrate to split timers."
        )

    watcher_unit = units[WATCHER_SERVICE_UNIT]
    wine_logs = _list_fco_logs(paths.repo_dir / "wine")
    vm_only_logs = _list_fco_logs(paths.repo_dir / "fco")
    fco_logs = _merge_fco_log_lists(wine_logs, vm_only_logs)
    allow_legacy_vm_update = nc.resolve_default_allow_legacy_vm_update(env_file=paths.env_file)

    vm_timer_unit = units[TARGET_TIMER_UNITS["vm"]]
    vm_svc_unit = units[TARGET_SERVICE_UNITS["vm"]]
    steam_timer_unit = units[TARGET_TIMER_UNITS["steam"]]
    steam_svc_unit = units[TARGET_SERVICE_UNITS["steam"]]
    hoyo_timer_unit = units[TARGET_TIMER_UNITS["hoyo"]]
    hoyo_svc_unit = units[TARGET_SERVICE_UNITS["hoyo"]]
    garena_timer_unit = units[TARGET_TIMER_UNITS["garena"]]
    garena_svc_unit = units[TARGET_SERVICE_UNITS["garena"]]

    garena_systemd_lines = (
        [f"OnCalendar={expr}" for expr in nc.format_systemd_on_calendar(garena_times)]
        if garena_schedule_mode == "daily"
        else nc.format_systemd_custom_interval_lines(garena_interval_min)
    )
    garena_on_calendar = (
        nc.format_systemd_on_calendar(garena_times)
        if garena_schedule_mode == "daily"
        else garena_systemd_lines
    )
    garena_cron = (
        nc.format_cron_schedules(garena_times)
        if garena_schedule_mode == "daily"
        else [nc.format_cron_custom_interval(garena_interval_min)]
    )

    schedule_targets = {
        "vm": {
            "mode": "times",
            "times": list(update_times),
            "times_csv": ",".join(update_times),
            "on_calendar": nc.format_systemd_on_calendar(update_times),
            "cron": nc.format_cron_schedules(update_times),
            "timer_unit": TARGET_TIMER_UNITS["vm"],
            "service_unit": TARGET_SERVICE_UNITS["vm"],
            "timer_installed": bool(vm_timer_unit["installed"]),
            "service_installed": bool(vm_svc_unit["installed"]),
            "clone_refresh": "follow",
        },
        "steam": {
            "mode": "interval",
            "interval_min": steam_interval_min,
            "on_calendar": [nc.format_systemd_interval_calendar(steam_interval_min)],
            "cron": [nc.format_cron_interval(steam_interval_min)],
            "timer_unit": TARGET_TIMER_UNITS["steam"],
            "service_unit": TARGET_SERVICE_UNITS["steam"],
            "timer_installed": bool(steam_timer_unit["installed"]),
            "service_installed": bool(steam_svc_unit["installed"]),
            "clone_refresh": "if_changed",
        },
        "hoyo": {
            "mode": "interval",
            "interval_min": hoyo_interval_min,
            "on_calendar": [nc.format_systemd_interval_calendar(hoyo_interval_min)],
            "cron": [nc.format_cron_interval(hoyo_interval_min)],
            "timer_unit": TARGET_TIMER_UNITS["hoyo"],
            "service_unit": TARGET_SERVICE_UNITS["hoyo"],
            "timer_installed": bool(hoyo_timer_unit["installed"]),
            "service_installed": bool(hoyo_svc_unit["installed"]),
            "clone_refresh": "if_changed",
        },
        "garena": {
            "mode": garena_schedule_mode,
            "times": list(garena_times),
            "times_csv": ",".join(garena_times),
            "interval_min": garena_interval_min,
            "systemd_lines": garena_systemd_lines,
            "on_calendar": garena_on_calendar,
            "cron": garena_cron,
            "timer_unit": TARGET_TIMER_UNITS["garena"],
            "service_unit": TARGET_SERVICE_UNITS["garena"],
            "timer_installed": bool(garena_timer_unit["installed"]),
            "service_installed": bool(garena_svc_unit["installed"]),
            "clone_refresh": "if_changed",
        },
    }

    return {
        "ok": True,
        "generated_at_iso": datetime.now().astimezone().isoformat(timespec="seconds"),
        "generated_at_epoch_ms": int(round(time.time() * 1000.0)),
        "warnings": config_warnings,
        "system": {
            "timezone": get_host_timezone(),
            "is_root": is_privileged(),
            "run_as_user": paths.run_as_user,
            "repo_dir": str(paths.repo_dir),
            "log_dir": str(paths.log_dir),
            "systemd_dir": str(paths.systemd_dir),
            "python_bin": paths.python_bin,
            "master_lio_backup": str(paths.master_lio_backup),
            "vm_status_log": str(paths.vm_status_log),
            "env_file": str(paths.env_file) if paths.env_file else "",
            "steam_download_staging": nc.resolve_env_value(
                "STEAM_DOWNLOAD_STAGING", "", env_file=paths.env_file
            ),
            "maintenance_mount_root": nc.resolve_env_value(
                "NAS_MAINTENANCE_MOUNT_ROOT", "/mnt", env_file=paths.env_file
            ),
            "hoyo_subdir": nc.resolve_default_hoyo_subdir(env_file=paths.env_file),
            "agl_subdir": nc.resolve_default_agl_subdir(env_file=paths.env_file),
            "steam_subdir": nc.resolve_default_steam_subdir(env_file=paths.env_file),
            "garena_subdir": nc.resolve_default_garena_subdir(env_file=paths.env_file),
            "storage_backend": paths.storage_backend,
            "zfs_pool": paths.zfs_pool or (zb.pool_from_dataset(paths.vg) if is_zfs else ""),
            "zfs_parent_dataset": paths.zfs_parent_dataset,
            "zfs_max_pool_pct": nc.resolve_default_zfs_max_pool_pct(env_file=paths.env_file),
            "zfs_snap_keep": nc.resolve_default_zfs_snap_keep(env_file=paths.env_file),
            "zfs_arc_daytime_mb": nc.resolve_default_zfs_arc_daytime_mb(env_file=paths.env_file),
            "zfs_arc_vm_mb": nc.resolve_default_zfs_arc_vm_mb(env_file=paths.env_file),
        },
        "storage_backend": paths.storage_backend,
        "zfs": (
            {
                "active": True,
                "pool": zfs_pool_summary,
                "max_pool_pct": nc.resolve_default_zfs_max_pool_pct(env_file=paths.env_file),
                "snap_keep": nc.resolve_default_zfs_snap_keep(env_file=paths.env_file),
                "master_dataset": zb.zvol_dataset_name(paths.vg, paths.master_lv),
                "master_snapshot_count": len(zfs_master_snaps),
                "latest_snapshot": zfs_master_snaps[-1]["snapshot"] if zfs_master_snaps else "",
                "arc_stats": zfs_arc_summary,
                "arc_daytime_mb": nc.resolve_default_zfs_arc_daytime_mb(env_file=paths.env_file),
                "arc_vm_mb": nc.resolve_default_zfs_arc_vm_mb(env_file=paths.env_file),
            }
            if is_zfs
            else {"active": False}
        ),
        "vm": {
            "name": paths.vm_name,
            "state": vm_state,
            "allow_legacy_update": allow_legacy_vm_update,
            "status_log": str(paths.vm_status_log),
            "status_log_exists": paths.vm_status_log.is_file(),
            "logs": fco_logs,
            "vm_logs": vm_only_logs,
            "games": discover_vm_games(paths, fco_logs),
        },
        "fco": _collect_fco_status(paths, wine_logs=wine_logs),
        "garena": _collect_garena_cached_status(paths),
        "lock": {
            "path": str(paths.lock_file),
            "busy": lock_busy,
            "pid": lock_pid,
        },
        "active_job": active_job,
        "job_progress": job_progress,
        "last_job_progress": last_job_progress,
        "install_queue": _build_install_queue_status(paths, active_job),
        "thinpool": (
            {
                "vg": paths.vg,
                "lv": (zfs_pool_summary["name"] if zfs_pool_summary else zb.pool_from_dataset(paths.vg)),
                "exists": zfs_pool_summary is not None,
                "backend": "zfs",
                "attr": "Vwi-a-z---" if zfs_pool_summary else "",
                "data_percent": zfs_pool_summary["cap_percent"] if zfs_pool_summary else None,
                "metadata_percent": None,
                "max_data_pct": nc.resolve_default_zfs_max_pool_pct(env_file=paths.env_file),
                "max_meta_pct": nc.resolve_default_zfs_max_pool_pct(env_file=paths.env_file),
                "size_bytes": zfs_pool_summary["size_bytes"] if zfs_pool_summary else 0,
                "alloc_bytes": zfs_pool_summary["alloc_bytes"] if zfs_pool_summary else 0,
                "free_bytes": zfs_pool_summary["free_bytes"] if zfs_pool_summary else 0,
                "frag_percent": zfs_pool_summary["frag_percent"] if zfs_pool_summary else None,
                "health": zfs_pool_summary["health"] if zfs_pool_summary else "UNKNOWN",
            }
            if is_zfs
            else {
                "vg": paths.vg,
                "lv": paths.thinpool_lv,
                "exists": thinpool_info is not None,
                "backend": "lvm",
                "attr": thinpool_info.attr if thinpool_info else "",
                "data_percent": thinpool_info.data_percent if thinpool_info else None,
                "metadata_percent": thinpool_info.metadata_percent if thinpool_info else None,
                "max_data_pct": nc.DEFAULT_MAX_POOL_DATA_PCT,
                "max_meta_pct": nc.DEFAULT_MAX_POOL_META_PCT,
            }
        ),
        "master": {
            "vg": paths.vg,
            "lv": paths.master_lv,
            "backend": paths.storage_backend,
            "dev_path": nc.volume_dev_path(paths.vg, paths.master_lv, backend=paths.storage_backend),
            "exists": master_info is not None,
            "attr": master_info.attr if master_info else "",
            "active": bool(master_info and master_info.is_active),
            "open": bool(master_info and master_info.is_open),
            "compression": master_info.compression if master_info else "",
            "compressratio": master_info.compressratio if master_info else "",
            "volblocksize": master_info.volblocksize if master_info else None,
            "volmode": master_info.volmode if master_info else "",
            "sync": master_info.sync if master_info else "",
            "primarycache": master_info.primarycache if master_info else "",
            "secondarycache": master_info.secondarycache if master_info else "",
            "volsize_bytes": master_info.volsize_bytes if master_info else None,
            "used_bytes": master_info.used_bytes if master_info else None,
            "vm_name": paths.vm_name,
            "vm_state": vm_state,
            "mount_dir": str(paths.mount_dir),
            "host_mounted": host_mounted,
            "mounted_children": [
                {"device": dev, "mountpoint": mnt} for dev, mnt in mounted_children
            ],
            "quiescent": master_quiescent,
            "detail": master_detail,
            "iscsi": master_iscsi,
        },
        "maintenance_mounts": maintenance_mounts,
        "clones": [
            {
                **(
                    clone_statuses[c]
                    if c in clone_statuses
                    else cs.CloneServingStatus(clone_lv=c, vg=paths.vg)
                ).to_dict(),
                **(
                    {
                        "backend_storage": "zfs",
                        "written_bytes": all_lvs[c].written_bytes,
                        "origin": all_lvs[c].origin,
                        "compression": all_lvs[c].compression,
                        "compressratio": all_lvs[c].compressratio,
                        "volmode": all_lvs[c].volmode,
                        "sync": all_lvs[c].sync,
                        "used_bytes": all_lvs[c].used_bytes,
                    }
                    if is_zfs and all_lvs.get(c) is not None
                    else {"backend_storage": paths.storage_backend}
                ),
            }
            for c in clones
        ],
        "ai": aia.status_summary(
            paths.clone_state_dir,
            env_file=paths.env_file,
            query_timer_fn=_make_timer_props_lookup(units),
        ),
        "clone_changes": {
            "state_dir": str(paths.clone_state_dir),
            "busy": (
                units[CLONE_CHANGES_MANUAL_UNIT].get("active_state")
                in {"active", "activating", "deactivating"}
            ),
            "unit": units[CLONE_CHANGES_MANUAL_UNIT],
            "whitelist": mcc.get_whitelist(paths.clone_state_dir),
            "master_state": mcc.get_master_state(paths.clone_state_dir),
            "win_redirects": wr.get_redirects(paths.clone_state_dir),
            "clones": mcc.collect_states(clones, paths.clone_state_dir),
        },
        "schedule": {
            "config_path": str(paths.schedule_config),
            "config_exists": paths.schedule_config.is_file(),
            "update_times": list(update_times),
            "update_times_csv": ",".join(update_times),
            "on_calendar": nc.format_systemd_on_calendar(update_times),
            "cron": nc.format_cron_schedules(update_times),
            "auto_refresh_clones": auto_refresh_clones,
            "timer_installed": any(
                schedule_targets[t]["timer_installed"] for t in SCHEDULE_TARGETS
            ),
            "service_installed": any(
                schedule_targets[t]["service_installed"] for t in SCHEDULE_TARGETS
            ),
            "legacy_timer_installed": legacy_timer_installed,
            "allowed_intervals_min": list(nc.ALLOWED_UPDATE_INTERVALS_MIN),
            "targets": schedule_targets,
        },
        "watcher": {
            "config_path": str(paths.watcher_config),
            "config_exists": paths.watcher_config.is_file(),
            "disconnect_delay_sec": disconnect_delay_sec,
            "poll_interval_sec": poll_interval_sec,
            "lock_retry_sec": lock_retry_sec,
            "watch_clones": list(clones),
            "watch_clones_csv": ",".join(clones),
            "service_installed": bool(watcher_unit["installed"]),
        },
        "setup_mode": _read_setup_mode_state(paths),
        "clone_boot_autostart": cs.get_iscsi_boot_persistence_status(
            paths.vg,
            clones,
            storage_backend=paths.storage_backend,
            lv_infos=all_lvs,
            clone_statuses=clone_statuses,
            systemd_dir=paths.systemd_dir,
            state_dir=paths.clone_state_dir,
        ),
        "units": units,
    }


def cmd_validate_times(raw_times: str) -> dict[str, Any]:
    try:
        times = nc.parse_schedule_times(raw_times)
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    return {
        "ok": True,
        "times": list(times),
        "csv": ",".join(times),
        "on_calendar": nc.format_systemd_on_calendar(times),
        "cron": nc.format_cron_schedules(times),
    }


def cmd_validate_interval(raw_minutes: str) -> dict[str, Any]:
    try:
        minutes = nc.parse_interval_minutes(raw_minutes)
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    return {
        "ok": True,
        "minutes": minutes,
        "on_calendar": nc.format_systemd_interval_calendar(minutes),
        "cron": nc.format_cron_interval(minutes),
    }


def _run_helper_command(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: int = 60,
    error_code: str = "COMMAND_FAILED",
) -> str:
    try:
        res = nc.run_capture(cmd, env=env, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ApiError(error_code, f"Command failed: {' '.join(cmd)}", str(exc)) from exc
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()
        raise ApiError(error_code, detail, f"Command exited with status {res.returncode}")
    return (res.stdout or "").strip()


def cmd_save_schedule(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    action = args.action
    target: str | None = getattr(args, "target", None)
    raw_interval = getattr(args, "interval", None)
    raw_mode = getattr(args, "mode", None)

    norm_mode: str | None = None
    if raw_mode is not None:
        if target != "garena":
            raise ApiError(
                "VALIDATION_ERROR",
                "--mode is only valid for --target garena.",
                exit_code=2,
            )
        try:
            norm_mode = nc.parse_garena_schedule_mode(raw_mode)
        except ValueError as exc:
            raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc

    norm_times: str | None = None
    if args.times is not None:
        if target in ("steam", "hoyo"):
            raise ApiError(
                "VALIDATION_ERROR",
                f"--times is only valid for --target vm or --target garena (got --target {target}).",
                exit_code=2,
            )
        try:
            norm_times = ",".join(nc.parse_schedule_times(args.times))
        except ValueError as exc:
            raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
        if target is None:
            target = "vm"

    norm_interval: int | None = None
    if raw_interval is not None:
        if target not in ("steam", "hoyo", "garena"):
            raise ApiError(
                "VALIDATION_ERROR",
                "--interval requires --target steam, --target hoyo, or --target garena.",
                exit_code=2,
            )
        try:
            if target == "garena":
                norm_interval = nc.parse_custom_interval_minutes(raw_interval)
            else:
                norm_interval = nc.parse_interval_minutes(raw_interval)
        except ValueError as exc:
            raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc

    auto_refresh_str: str | None = None
    if args.auto_refresh_clones is not None:
        try:
            flag = nc.parse_bool_flag(
                args.auto_refresh_clones, name="AUTO_REFRESH_CLONES"
            )
        except ValueError as exc:
            raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
        auto_refresh_str = "true" if flag else "false"

    if (
        action == "save"
        and norm_mode is None
        and norm_times is None
        and norm_interval is None
        and auto_refresh_str is None
    ):
        raise ApiError(
            "VALIDATION_ERROR",
            "Specify --mode, --times, --interval, and/or --auto-refresh-clones when saving schedule.",
            exit_code=2,
        )

    if action in ("enable", "disable") and target is None:
        raise ApiError(
            "VALIDATION_ERROR",
            f"--action {action} requires --target (vm, steam, hoyo, or garena).",
            exit_code=2,
        )

    require_privileged(f"{action} update schedule")

    script = paths.repo_dir / "install_schedule.sh"
    if not script.is_file():
        raise ApiError("SCRIPT_MISSING", f"Required script not found: {script}")

    env = nc.build_base_env(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHON_BIN": paths.python_bin,
            "CONFIG_PATH": str(paths.schedule_config),
            "SYSTEMD_DIR": str(paths.systemd_dir),
            "RUN_AS_USER": paths.run_as_user,
        }
    )

    def _setter_args() -> list[str]:
        extra: list[str] = []
        if target == "garena":
            if norm_mode is not None:
                extra.extend(["--garena-mode", norm_mode])
            if norm_times is not None:
                extra.extend(["--garena-times", norm_times])
            if norm_interval is not None:
                extra.extend(["--garena-interval", str(norm_interval)])
        else:
            if norm_times is not None:
                extra.extend(["--vm-times", norm_times])
            if norm_interval is not None and target in ("steam", "hoyo"):
                extra.extend([f"--{target}-interval", str(norm_interval)])
        if auto_refresh_str is not None:
            extra.extend(["--auto-refresh-clones", auto_refresh_str])
        return extra

    output = ""
    if action == "save":
        target_timer_exists = (
            target is not None
            and (paths.systemd_dir / TARGET_TIMER_UNITS[target]).is_file()
        )
        cmd = ["bash", str(script)]
        if target_timer_exists and target is not None:
            cmd.extend(["--update-schedule", "--targets", target])
        else:
            cmd.append("--config-only")
        cmd.extend(_setter_args())
        output = _run_helper_command(cmd, env=env)
    elif action == "install":
        cmd = ["bash", str(script)]
        if target is not None:
            cmd.extend(["--targets", target])
        cmd.extend(_setter_args())
        output = _run_helper_command(cmd, env=env)
    elif action == "enable":
        assert target is not None
        timer_unit = TARGET_TIMER_UNITS[target]
        if (paths.systemd_dir / timer_unit).is_file():
            setter = _setter_args()
            outputs: list[str] = []
            if setter:
                upd_cmd = ["bash", str(script), "--update-schedule", "--targets", target, *setter]
                outputs.append(_run_helper_command(upd_cmd, env=env))
            outputs.append(
                _run_helper_command(
                    ["systemctl", "enable", "--now", timer_unit],
                    env=env,
                )
            )
            output = "\n".join(o for o in outputs if o)
        else:
            cmd = ["bash", str(script), "--targets", target, *_setter_args()]
            output = _run_helper_command(cmd, env=env)
    elif action == "disable":
        assert target is not None
        timer_unit = TARGET_TIMER_UNITS[target]
        output = _run_helper_command(
            ["systemctl", "disable", "--now", timer_unit],
            env=env,
        )
    elif action == "remove":
        cmd = ["bash", str(script), "--remove"]
        if target is not None:
            cmd.extend(["--targets", target])
        output = _run_helper_command(cmd, env=env)

    return {
        "ok": True,
        "action": action,
        "target": target,
        "mode": norm_mode,
        "times": norm_times.split(",") if norm_times else None,
        "interval_min": norm_interval,
        "auto_refresh_clones": (
            auto_refresh_str == "true" if auto_refresh_str is not None else None
        ),
        "output": output,
    }


def cmd_save_watcher(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    action = args.action
    delay_str: str | None = None
    poll_str: str | None = None
    retry_str: str | None = None
    clones_tuple: tuple[str, ...] | None = None

    if args.disconnect_delay is not None:
        delay = validate_float_setting(
            args.disconnect_delay, "DISCONNECT_DELAY_SEC", allow_zero=True
        )
        delay_str = format_float_clean(delay)

    if args.poll_interval is not None:
        poll = validate_float_setting(
            args.poll_interval, "POLL_INTERVAL_SEC", allow_zero=False
        )
        poll_str = format_float_clean(poll)

    if args.lock_retry_interval is not None:
        retry = validate_float_setting(
            args.lock_retry_interval, "LOCK_RETRY_SEC", allow_zero=False
        )
        retry_str = format_float_clean(retry)

    if args.clones is not None:
        clones_tuple = validate_clone_names(args.clones)

    if action == "save" and not any(
        x is not None for x in (delay_str, poll_str, retry_str, clones_tuple)
    ):
        raise ApiError(
            "VALIDATION_ERROR",
            "Specify at least one watcher timing or clone setting to save.",
            exit_code=2,
        )

    require_privileged(f"{action} clone watcher")

    script = paths.repo_dir / "install_watcher.sh"
    if not script.is_file():
        raise ApiError("SCRIPT_MISSING", f"Required script not found: {script}")

    service_unit_path = paths.systemd_dir / WATCHER_SERVICE_UNIT
    service_exists = service_unit_path.is_file()

    env = nc.build_base_env(
        {
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHON_BIN": paths.python_bin,
            "CONFIG_PATH": str(paths.watcher_config),
            "SERVICE_PATH": str(service_unit_path),
            "RUN_AS_USER": paths.run_as_user,
        }
    )

    def _watcher_flag_args() -> list[str]:
        flags: list[str] = []
        if delay_str is not None:
            flags.extend(["--disconnect-delay", delay_str])
        if poll_str is not None:
            flags.extend(["--poll-interval", poll_str])
        if retry_str is not None:
            flags.extend(["--lock-retry-interval", retry_str])
        if clones_tuple is not None:
            flags.extend(["--clones", ",".join(clones_tuple)])
        return flags

    flags = _watcher_flag_args()
    output = ""
    if action == "save":
        output = _run_helper_command(
            ["bash", str(script), "--config-only", *flags],
            env=env,
        )
    elif action == "install":
        output = _run_helper_command(
            ["bash", str(script), *flags],
            env=env,
        )
    elif action == "remove":
        output = _run_helper_command(["bash", str(script), "--remove"], env=env)
    elif action in {"start", "stop", "restart"}:
        if action in {"start", "restart"} and flags:
            cfg_out = _run_helper_command(
                ["bash", str(script), "--config-only", *flags],
                env=env,
            )
            already_restarted = (
                action == "restart" and f"Restarted {WATCHER_SERVICE_UNIT}" in cfg_out
            )
            if already_restarted:
                output = cfg_out
            else:
                svc_out = _run_helper_command(
                    ["systemctl", action, WATCHER_SERVICE_UNIT],
                    env=env,
                )
                output = "\n".join(part for part in (cfg_out, svc_out) if part)
        else:
            output = _run_helper_command(
                ["systemctl", action, WATCHER_SERVICE_UNIT],
                env=env,
            )
    elif action == "disable":
        output = _run_helper_command(
            ["systemctl", "disable", "--now", WATCHER_SERVICE_UNIT],
            env=env,
        )
    elif action == "enable":
        if service_exists:
            cfg_out = ""
            if flags:
                cfg_out = _run_helper_command(
                    ["bash", str(script), "--config-only", *flags],
                    env=env,
                )
            svc_out = _run_helper_command(
                ["systemctl", "enable", "--now", WATCHER_SERVICE_UNIT],
                env=env,
            )
            output = "\n".join(part for part in (cfg_out, svc_out) if part)
        else:
            output = _run_helper_command(
                ["bash", str(script), *flags],
                env=env,
            )

    if clones_tuple is not None and paths.env_file is not None:
        try:
            nc.upsert_env_file(
                paths.env_file,
                {"NAS_CLONES": ",".join(clones_tuple)},
                owner_user=paths.run_as_user,
            )
        except (OSError, ValueError):
            pass

    restarted = f"Restarted {WATCHER_SERVICE_UNIT}" in output or action == "restart"
    return {
        "ok": True,
        "action": action,
        "restarted": restarted,
        "output": output,
    }


def _parse_only_phases_safe(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    valid = ("hoyo", "agl", "steam", "garena", "fco", "clones")
    chosen = [p.strip().lower() for p in raw.split(",") if p.strip()]
    if not chosen:
        raise ApiError(
            "VALIDATION_ERROR",
            "--only requires at least one phase (hoyo, agl, steam, garena, fco, clones).",
            exit_code=2,
        )
    unknown = sorted(set(chosen) - set(valid))
    if unknown:
        raise ApiError(
            "VALIDATION_ERROR",
            f"Unknown update phase(s): {', '.join(unknown)}. Valid: {', '.join(valid)}.",
            exit_code=2,
        )
    deduped = [p for p in valid if p in chosen]
    return deduped


def _seed_initial_progress(
    paths: ApiPaths,
    *,
    unit: str,
    action: str,
    target_type: str,
    target_id: str,
    target_name: str,
    message: str,
) -> None:
    """Write initial running progress.json immediately before starting an async systemd unit."""
    now = time.time()
    payload = {
        "job_id": f"{action or 'job'}-{int(now * 1000)}",
        "pid": None,
        "unit": unit,
        "action": action,
        "target_type": target_type,
        "target_id": target_id,
        "target_name": target_name,
        "state": "running",
        "phase": "preparing",
        "stage": "starting",
        "message": message,
        "percent": None,
        "bytes_done": None,
        "bytes_total": None,
        "net_rx_bps": None,
        "net_tx_bps": None,
        "disk_read_bps": None,
        "disk_write_bps": None,
        "net_rx_bytes": 0,
        "net_tx_bytes": 0,
        "disk_read_bytes": 0,
        "disk_write_bytes": 0,
        "items_done": None,
        "items_total": None,
        "started_at": now,
        "updated_at": now,
        "finished_at": None,
        "cancellable": True,
        "error": None,
    }
    try:
        nc.write_progress_file(paths.resolved_progress_file(), payload)
    except OSError:
        pass


def cmd_force_update(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    only_phases = _parse_only_phases_safe(args.only)
    require_privileged("start a game update run")

    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    _maintenance_guard(paths, "start a game update run")

    if not shutil.which("systemd-run"):
        raise ApiError(
            "SYSTEMD_RUN_MISSING",
            "'systemd-run' command is not available on this host.",
        )

    orchestrator = paths.repo_dir / "update_all_games.py"
    if not orchestrator.is_file():
        raise ApiError("SCRIPT_MISSING", f"Required script not found: {orchestrator}")

    sched_env = read_env_file(paths.schedule_config)
    try:
        auto_refresh = nc.parse_bool_flag(
            sched_env.get("AUTO_REFRESH_CLONES"), default=True, name="AUTO_REFRESH_CLONES"
        )
    except ValueError:
        auto_refresh = True
    auto_refresh_str = "true" if auto_refresh else "false"

    # Clear any prior failed transient unit state before launching a fresh run
    nc.run_capture(["systemctl", "reset-failed", UPDATER_MANUAL_UNIT], timeout=10)

    unit_base = UPDATER_MANUAL_UNIT[:-8]  # strip .service
    cmd = [
        "systemd-run",
        f"--unit={unit_base}",
        "--description=NAS Game Auto-Updater (Manual Cockpit Run)",
        "--service-type=oneshot",
        "--no-block",
        f"--working-directory={paths.repo_dir}",
        "--setenv=PYTHONDONTWRITEBYTECODE=1",
        f"--setenv=PATH={nc.ENRICHED_PATH}",
        f"--setenv=AUTO_REFRESH_CLONES={auto_refresh_str}",
        "--property=TimeoutStartSec=infinity",
        "--property=KillMode=mixed",
        "--property=StandardOutput=journal",
        "--property=StandardError=journal",
        paths.python_bin,
        str(orchestrator),
        "--run-as",
        paths.run_as_user,
        "--lock-file",
        str(paths.lock_file),
        "--log-dir",
        str(paths.log_dir),
        "--vg",
        paths.vg,
        "--master-lv",
        paths.master_lv,
        "--thinpool",
        paths.thinpool_lv,
        "--clones",
        ",".join(_configured_clones(paths)),
        "--vm-name",
        paths.vm_name,
        "--mount-dir",
        str(paths.mount_dir),
    ]
    if only_phases is not None:
        cmd.extend(["--only", ",".join(only_phases)])
    fco_backend_override = str(getattr(args, "fco_backend", "") or "").strip().lower()
    if fco_backend_override:
        if fco_backend_override not in nc.SUPPORTED_FCO_BACKENDS:
            raise ApiError(
                "VALIDATION_ERROR",
                f"Unsupported --fco-backend {fco_backend_override!r}. Expected 'vm' or 'wine'.",
                exit_code=2,
            )
        cmd.extend(["--fco-backend", fco_backend_override])
    if args.refresh_clones is True:
        cmd.append("--refresh-clones")
    elif args.refresh_clones is False:
        cmd.append("--no-refresh-clones")
    if args.dry_run:
        cmd.append("--dry-run")
    if args.no_fstrim:
        cmd.append("--no-fstrim")
    if args.no_refresh_on_error:
        cmd.append("--no-refresh-on-error")

    _seed_initial_progress(
        paths,
        unit=UPDATER_MANUAL_UNIT,
        action="force-refresh" if only_phases == ["clones"] else "force-update",
        target_type="clones" if only_phases == ["clones"] else "all",
        target_id="clones" if only_phases == ["clones"] else "all",
        target_name="Refresh Idle Clones" if only_phases == ["clones"] else "Auto Update",
        message="Starting NAS game updater...",
    )
    _run_helper_command(cmd, env=nc.build_base_env({"PYTHONDONTWRITEBYTECODE": "1"}))
    return {
        "ok": True,
        "unit": UPDATER_MANUAL_UNIT,
        "mode": "transient",
        "only": only_phases,
        "dry_run": bool(args.dry_run),
        "message": f"Started {UPDATER_MANUAL_UNIT} asynchronously.",
    }


def _launch_refresh_unit(
    paths: ApiPaths,
    clones_tuple: tuple[str, ...],
    *,
    dry_run: bool,
    force: bool,
    disconnect_clients: bool,
    discard: bool,
    action: str = "force-refresh",
    target_name: str = "Refresh Idle Clones",
    start_message: str = "Starting thin-clone refresh...",
) -> dict[str, Any]:
    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    _maintenance_guard(paths, "refresh thin clones")

    if not shutil.which("systemd-run"):
        raise ApiError(
            "SYSTEMD_RUN_MISSING",
            "'systemd-run' command is not available on this host.",
        )

    refresher = paths.repo_dir / "refresh_clones.py"
    if not refresher.is_file():
        raise ApiError("SCRIPT_MISSING", f"Required script not found: {refresher}")

    nc.run_capture(["systemctl", "reset-failed", REFRESH_MANUAL_UNIT], timeout=10)

    unit_base = REFRESH_MANUAL_UNIT[:-8]
    cmd = [
        "systemd-run",
        f"--unit={unit_base}",
        "--description=NAS Thin-Clone Refresh (Manual Cockpit Run)",
        "--service-type=oneshot",
        "--no-block",
        f"--working-directory={paths.repo_dir}",
        "--setenv=PYTHONDONTWRITEBYTECODE=1",
        f"--setenv=PATH={nc.ENRICHED_PATH}",
        "--property=TimeoutStartSec=infinity",
        "--property=KillMode=mixed",
        "--property=StandardOutput=journal",
        "--property=StandardError=journal",
        paths.python_bin,
        str(refresher),
        "--run-as",
        paths.run_as_user,
        "--lock-file",
        str(paths.lock_file),
        "--log-dir",
        str(paths.log_dir),
        "--state-dir",
        str(paths.clone_state_dir),
        "--maintenance-state-dir",
        str(paths.maintenance_state_dir),
        "--vg",
        paths.vg,
        "--master-lv",
        paths.master_lv,
        "--thinpool",
        paths.thinpool_lv,
        "--vm-name",
        paths.vm_name,
        "--mount-dir",
        str(paths.mount_dir),
        "--clones",
        ",".join(clones_tuple),
    ]
    if dry_run:
        cmd.append("--dry-run")
    if force and not dry_run:
        cmd.append("--force")
    if disconnect_clients and not dry_run:
        cmd.append("--disconnect-clients")
    if discard and not dry_run:
        cmd.append("--discard")

    _seed_initial_progress(
        paths,
        unit=REFRESH_MANUAL_UNIT,
        action=action,
        target_type="clones",
        target_id="clones",
        target_name=target_name,
        message=start_message,
    )
    _run_helper_command(cmd, env=nc.build_base_env({"PYTHONDONTWRITEBYTECODE": "1"}))
    return {
        "ok": True,
        "unit": REFRESH_MANUAL_UNIT,
        "clones": list(clones_tuple),
        "dry_run": bool(dry_run),
        "force": bool(force),
        "disconnect_clients": bool(disconnect_clients),
        "discard": bool(discard),
        "message": f"Started {REFRESH_MANUAL_UNIT} asynchronously.",
    }


def cmd_force_refresh(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    clones_tuple: tuple[str, ...] | None = None
    if args.clones is not None:
        clones_tuple = validate_clone_names(args.clones)
    else:
        clones_tuple = _configured_clones(paths)

    require_privileged("force-refresh thin clones")
    return _launch_refresh_unit(
        paths,
        clones_tuple,
        dry_run=bool(args.dry_run),
        force=True,
        disconnect_clients=True,
        discard=False,
    )


# ---------------------------------------------------------------------------
# Clone Change Review / Cherry-Pick Merge Commands
# ---------------------------------------------------------------------------


def _single_clone(raw: str) -> str:
    clones = validate_clone_names(raw)
    if len(clones) != 1:
        raise ApiError(
            "VALIDATION_ERROR",
            "Exactly one clone LV must be specified.",
            exit_code=2,
        )
    return clones[0]


def _clone_changes_unit_busy(paths: ApiPaths) -> dict[str, Any]:
    unit = query_systemd_units([CLONE_CHANGES_MANUAL_UNIT], paths.systemd_dir)[
        CLONE_CHANGES_MANUAL_UNIT
    ]
    active = unit.get("active_state") in {"active", "activating", "deactivating"}
    return {"busy": active, "unit": unit}


def cmd_clone_changes_state(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "clone", None):
        clones = (_single_clone(args.clone),)
    else:
        clones = _configured_clones(paths)
    states = mcc.collect_states(clones, paths.clone_state_dir)
    unit_info = _clone_changes_unit_busy(paths)
    return {
        "ok": True,
        "clones": states,
        "busy": unit_info["busy"],
        "unit": unit_info["unit"],
        "state_dir": str(paths.clone_state_dir),
    }


def cmd_clone_changes_report(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    clone_lv = _single_clone(args.clone)
    report = mcc.load_report(clone_lv, paths.clone_state_dir)
    return {
        "ok": True,
        "clone": clone_lv,
        "report": report,
        "summary": mcc.report_summary(report),
        "protection": mcc.get_protection(clone_lv, paths.clone_state_dir),
        "hold": mcc.get_hold(clone_lv, paths.clone_state_dir),
    }


def cmd_set_clone_protection(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    clone_lv = _single_clone(args.clone)
    require_privileged("change clone review protection")
    try:
        enabled = nc.parse_bool_flag(args.enabled, name="enabled")
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    protection = mcc.set_protection(clone_lv, enabled, paths.clone_state_dir)
    return {
        "ok": True,
        "clone": clone_lv,
        "protection": protection,
        "hold": mcc.get_hold(clone_lv, paths.clone_state_dir),
        "message": (
            f"Review protection enabled for {clone_lv}; disconnects now hold for "
            "the configured review window (default 30 minutes) before auto-refresh."
            if enabled
            else f"Review protection disabled for {clone_lv}; the next disconnect refreshes normally."
        ),
    }


def cmd_set_clone_auto_merge(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    clone_lv = _single_clone(args.clone)
    require_privileged("change clone auto-merge")
    try:
        enabled = nc.parse_bool_flag(args.enabled, name="enabled")
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    auto_merge = mcc.set_auto_merge(clone_lv, enabled, paths.clone_state_dir)
    return {
        "ok": True,
        "clone": clone_lv,
        "auto_merge": auto_merge,
        "message": (
            f"Auto-merge enabled for {clone_lv}; the next disconnect merges "
            "whitelisted game assets into the master."
            if enabled
            else f"Auto-merge disabled for {clone_lv}; disconnects no longer merge automatically."
        ),
    }


def cmd_clone_whitelist(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    return {
        "ok": True,
        "whitelist": mcc.get_whitelist(paths.clone_state_dir),
        "defaults": list(mcc.DEFAULT_WHITELIST),
        "enforce_extensions": sorted(mcc.ASSET_EXTENSIONS),
        "blocked_extensions": sorted(mcc.BLOCKED_EXTENSIONS),
    }


def cmd_set_clone_whitelist(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("change the clone auto-merge whitelist")
    smart_options: dict[str, Any] | None = None
    raw_smart = getattr(args, "smart_options_json", None)
    if raw_smart is not None:
        try:
            parsed_smart = json.loads(raw_smart)
        except json.JSONDecodeError as exc:
            raise ApiError("VALIDATION_ERROR", f"Invalid smart-options JSON: {exc}", exit_code=2) from exc
        if not isinstance(parsed_smart, dict):
            raise ApiError("VALIDATION_ERROR", "smart-options must be a JSON object.", exit_code=2)
        smart_options = parsed_smart
    if getattr(args, "reset", False):
        entries = list(mcc.DEFAULT_WHITELIST)
        smart_options = mcc.default_smart_options()
    else:
        entries = list(getattr(args, "entry", None) or [])
    try:
        whitelist = mcc.set_whitelist(
            entries, paths.clone_state_dir, smart_options=smart_options
        )
    except mcc.CloneChangesError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    return {
        "ok": True,
        "whitelist": whitelist,
        "defaults": list(mcc.DEFAULT_WHITELIST),
        "message": (
            f"Auto-merge whitelist updated ({len(whitelist['entries'])} entries)."
            if not getattr(args, "reset", False)
            else "Auto-merge whitelist reset to the built-in defaults."
        ),
    }


def cmd_clone_master_state(paths: ApiPaths, _args: argparse.Namespace) -> dict[str, Any]:
    return {
        "ok": True,
        "master_state": mcc.get_master_state(paths.clone_state_dir),
    }


def cmd_win_redirects(paths: ApiPaths, _args: argparse.Namespace) -> dict[str, Any]:
    return {
        "ok": True,
        "redirects": wr.get_redirects(paths.clone_state_dir),
        "defaults": list(wr.DEFAULT_WIN_REDIRECTS),
    }


def cmd_set_win_redirects(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("change Windows config/shader redirects")
    if getattr(args, "reset", False):
        redirects = wr.reset_redirects(paths.clone_state_dir)
        return {
            "ok": True,
            "redirects": redirects,
            "message": "Windows redirects reset to built-in defaults.",
        }
    if not getattr(args, "entries_stdin", False):
        raise ApiError(
            "VALIDATION_ERROR",
            "Pass --entries-stdin with a JSON array of redirect objects, or --reset.",
            exit_code=2,
        )
    raw = sys.stdin.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ApiError("VALIDATION_ERROR", "Redirect payload exceeds maximum size.", exit_code=2)
    try:
        parsed = json.loads(raw.strip() or "[]")
    except json.JSONDecodeError as exc:
        raise ApiError("VALIDATION_ERROR", f"Invalid redirects JSON: {exc}", exit_code=2) from exc
    if not isinstance(parsed, list):
        raise ApiError("VALIDATION_ERROR", "Expected a JSON array of redirect entries.", exit_code=2)
    try:
        redirects = wr.set_redirects(parsed, paths.clone_state_dir)
    except wr.WinRedirectError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    return {
        "ok": True,
        "redirects": redirects,
        "message": f"Saved {len(redirects['entries'])} Windows config/shader redirect(s).",
    }


def cmd_win_redirect_scripts(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    drive = str(getattr(args, "drive", "E:") or "E:").strip()
    if not re.fullmatch(r"[A-Za-z]:?", drive):
        raise ApiError("VALIDATION_ERROR", f"Invalid Windows drive letter: {drive!r}", exit_code=2)
    drive_norm = drive[0].upper() + ":"
    reg = wr.get_redirects(paths.clone_state_dir)
    return {
        "ok": True,
        "drive": drive_norm,
        "master_setup_ps1": wr.generate_windows_master_setup_ps1(
            reg["entries"], drive_letter=drive_norm
        ),
        "client_bootstrap_ps1": wr.generate_windows_client_bootstrap_ps1(
            reg["entries"], drive_letter=drive_norm
        ),
    }


def _read_json_object_stdin(label: str, max_bytes: int = 256 * 1024) -> dict[str, Any]:
    raw = sys.stdin.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ApiError("VALIDATION_ERROR", f"{label} exceeds maximum payload size.", exit_code=2)
    try:
        parsed = json.loads(raw.strip() or "{}")
    except json.JSONDecodeError as exc:
        raise ApiError("VALIDATION_ERROR", f"Invalid {label} JSON: {exc}", exit_code=2) from exc
    if not isinstance(parsed, dict):
        raise ApiError("VALIDATION_ERROR", f"Expected a JSON object for {label}.", exit_code=2)
    return parsed


def _build_ai_schedule_info(paths: ApiPaths, cfg: Mapping[str, Any]) -> dict[str, Any]:
    times_csv = str(cfg.get("schedule_times") or aia.DEFAULT_AI_SCHEDULE_TIMES)
    try:
        parsed = nc.parse_schedule_times(times_csv)
        on_cals = nc.format_systemd_on_calendar(parsed)
    except ValueError:
        parsed = nc.parse_schedule_times(aia.DEFAULT_AI_SCHEDULE_TIMES)
        on_cals = nc.format_systemd_on_calendar(parsed)
    units = query_systemd_units((aia.AI_TIMER_UNIT, aia.AI_SERVICE_UNIT), paths.systemd_dir)
    stats = aia.decision_stats(paths.clone_state_dir)
    vm_sched = aia.get_next_vm_update_schedule(
        schedule_config=paths.schedule_config,
        systemd_dir=paths.systemd_dir,
    )
    vm_guard_reason = aia.check_vm_schedule_blocks_ai(
        cfg,
        paths.clone_state_dir,
        schedule_config=paths.schedule_config,
        systemd_dir=paths.systemd_dir,
    )
    return {
        "times": ",".join(parsed),
        "on_calendar": on_cals,
        "defer_llm_to_schedule": bool(cfg.get("defer_llm_to_schedule", False)),
        "vm_schedule_guard_minutes": int(
            cfg.get("vm_schedule_guard_minutes", aia.DEFAULT_VM_SCHEDULE_GUARD_MINUTES)
        ),
        "vm_schedule_blocked": bool(vm_guard_reason),
        "vm_schedule_block_reason": vm_guard_reason,
        "next_vm_update": vm_sched,
        "unload_after_batch": bool(cfg.get("unload_after_batch", True)),
        "pending_count": int(stats.get("pending_llm", 0)),
        "timer_unit": aia.AI_TIMER_UNIT,
        "service_unit": aia.AI_SERVICE_UNIT,
        "timer": units.get(aia.AI_TIMER_UNIT, _default_unit_dict(aia.AI_TIMER_UNIT)),
        "service": units.get(aia.AI_SERVICE_UNIT, _default_unit_dict(aia.AI_SERVICE_UNIT)),
    }


def _sync_master_redirects_best_effort(paths: ApiPaths) -> bool:
    """Sync ``/.nas_client_local_paths.txt`` onto ``lv_game_master`` if master is quiescent."""
    if mm.is_managed(mm.MASTER_TARGET, paths.vg, paths.maintenance_state_dir):
        return False
    lock = nc.ExclusiveLock(paths.lock_file)
    if not lock.acquire():
        return False
    try:
        vm_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
        if not nc.is_vm_quiescent_state(vm_state):
            return False
        clones = _configured_clones(paths)
        cfg = uag.OrchestratorConfig(
            repo_dir=paths.repo_dir,
            vg=paths.vg,
            master_lv=paths.master_lv,
            thinpool_lv=paths.thinpool_lv,
            clones=clones,
            mount_dir=paths.mount_dir,
            hoyo_subdir=nc.resolve_default_hoyo_subdir(env_file=paths.env_file),
            steam_subdir=nc.resolve_default_steam_subdir(env_file=paths.env_file),
            garena_subdir=nc.resolve_default_garena_subdir(env_file=paths.env_file),
            vm_name=paths.vm_name,
            run_as_user=paths.run_as_user,
            log_dir=paths.log_dir,
            lock_file=paths.lock_file,
            storage_backend=paths.storage_backend,
        )
        silent_logger = _NullLogger(paths.log_dir)
        with cs.MasterIscsiQuiesce(cfg, silent_logger):
            with uag.MasterVolumeMount(cfg, silent_logger, read_only=False) as mnt:
                wr.sync_master_manifest(
                    mnt,
                    wr.get_redirects(paths.clone_state_dir)["entries"],
                    logger=silent_logger,
                )
        return True
    except Exception:
        return False
    finally:
        lock.release()


def cmd_ai_status(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    limit = max(1, min(500, int(getattr(args, "limit", 200) or 200)))
    cfg = aia.get_config(paths.clone_state_dir, env_file=paths.env_file)
    games_map = aia.get_known_games(paths.clone_state_dir)
    known_games = sorted(
        games_map.values(),
        key=lambda g: float(g.get("first_seen_at") or 0.0),
        reverse=True,
    )
    vm_units = query_systemd_units(
        (TARGET_TIMER_UNITS["vm"], LEGACY_TIMER_UNIT),
        paths.systemd_dir,
    )
    timer_lookup = _make_timer_props_lookup(vm_units)
    ludu = aia.ludusavi_cache_status(paths.clone_state_dir)
    summary = aia.status_summary(
        paths.clone_state_dir,
        env_file=paths.env_file,
        query_timer_fn=timer_lookup,
    )
    return {
        "ok": True,
        "config": cfg,
        "defaults": aia.default_config(env_file=paths.env_file),
        "summary": summary,
        "ai_schedule": _build_ai_schedule_info(paths, cfg),
        "ludusavi": ludu,
        "known_games": known_games,
        "decisions": aia.get_decisions(paths.clone_state_dir, limit=limit),
        "client_local_paths": wr.get_client_local_paths_text(paths.clone_state_dir),
    }


def cmd_ai_client_paths(paths: ApiPaths, _args: argparse.Namespace) -> dict[str, Any]:
    return {
        "ok": True,
        "client_local_paths": wr.get_client_local_paths_text(paths.clone_state_dir),
    }


def cmd_ai_save_client_paths(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("edit client_local_paths.txt")
    if not getattr(args, "text_stdin", False):
        raise ApiError("VALIDATION_ERROR", "Pass --text-stdin with the plain-text list.", exit_code=2)
    raw = sys.stdin.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise ApiError("VALIDATION_ERROR", "client_local_paths.txt exceeds maximum size.", exit_code=2)
    try:
        saved = wr.set_client_local_paths_text(raw, paths.clone_state_dir)
    except wr.WinRedirectError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    return {
        "ok": True,
        "client_local_paths": saved,
        "message": (
            f"Saved {len(saved['entries'])} client-local path(s) to client_local_paths.txt "
            "(clients fetch /.nas_client_local_paths.txt automatically on login/boot)."
        ),
    }


def cmd_ai_set_config(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("change AI Mode configuration")
    updates: dict[str, Any] = {}
    if getattr(args, "config_stdin", False):
        updates.update(_read_json_object_stdin("AI config"))
    if getattr(args, "mode", None):
        updates["mode"] = args.mode
    if getattr(args, "model", None):
        updates["model"] = args.model
    if not updates:
        raise ApiError(
            "VALIDATION_ERROR",
            "Provide --config-stdin or at least one of --mode / --model.",
            exit_code=2,
        )
    try:
        cfg = aia.set_config(updates, paths.clone_state_dir, env_file=paths.env_file)
    except aia.AiAdvisorError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    return {
        "ok": True,
        "config": cfg,
        "summary": aia.status_summary(paths.clone_state_dir, env_file=paths.env_file),
        "message": f"AI Mode saved: {cfg['mode'].upper()} (model: {cfg['model']}).",
    }


def cmd_ai_decisions(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    limit = max(1, min(500, int(getattr(args, "limit", 200) or 200)))
    items = aia.get_decisions(
        paths.clone_state_dir,
        mode=(getattr(args, "mode", None) or None),
        status=(getattr(args, "status", None) or None),
        category=(getattr(args, "category", None) or None),
        limit=limit,
    )
    return {
        "ok": True,
        "decisions": items,
        "stats": aia.decision_stats(paths.clone_state_dir),
    }


def cmd_ai_decision_action(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("act on an AI decision")
    decision_id = str(getattr(args, "id", "") or "").strip()
    action = str(getattr(args, "action", "") or "").strip().lower()
    if not decision_id:
        raise ApiError("VALIDATION_ERROR", "--id is required.", exit_code=2)
    try:
        if action == "approve":
            updated = aia.approve_decision_by_id(decision_id, paths.clone_state_dir)
            msg = updated.get("applied_summary") or "Decision approved and applied."
        elif action == "local_folder":
            updated = aia.apply_manual_decision_choice(
                decision_id, "local_folder", paths.clone_state_dir
            )
            msg = updated.get("applied_summary") or "Added path to local folder."
            _sync_master_redirects_best_effort(paths)
        elif action == "merge":
            updated = aia.apply_manual_decision_choice(
                decision_id, "merge", paths.clone_state_dir
            )
            msg = updated.get("applied_summary") or "Added path to auto merge."
        elif action == "dismiss":
            updated = aia.dismiss_decision_by_id(decision_id, paths.clone_state_dir)
            msg = "Decision dismissed."
        elif action == "reevaluate":
            updated = aia.reevaluate_decision_by_id(
                decision_id,
                paths.clone_state_dir,
                vm_name=paths.vm_name,
                run_as_user=paths.run_as_user,
            )
            if updated.get("status") == "error":
                msg = (
                    updated.get("applied_summary")
                    or updated.get("reason")
                    or "Re-evaluation failed."
                )
            else:
                conf_pct = round(float(updated.get("confidence") or 0.0) * 100)
                msg = (
                    f"Re-evaluated '{updated.get('target_path')}': "
                    f"{updated.get('category')} / {updated.get('action')} ({conf_pct}%)."
                )
        elif action == "revert":
            all_items = aia.get_decisions(paths.clone_state_dir, limit=0)
            match = next((d for d in all_items if str(d.get("id")) == decision_id), None)
            if match is None:
                raise aia.AiAdvisorError(f"AI decision {decision_id!r} not found.")
            has_merged_files = aia.decision_has_merged_files(match, paths.clone_state_dir)
            force_files = bool(getattr(args, "force_files", False))
            if has_merged_files:
                units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
                _check_busy_or_raise(paths, units)
                _maintenance_guard(paths, "revert merged files on lv_game_master")
                lock = nc.ExclusiveLock(paths.lock_file)
                if not lock.acquire():
                    raise ApiError(
                        "LOCK_BUSY",
                        f"Updater lock {lock.active_path or paths.lock_file} is currently busy.",
                        "Wait for the running operation to finish before reverting merged files.",
                    )
                try:
                    vm_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
                    if not nc.is_vm_quiescent_state(vm_state):
                        raise ApiError(
                            "MASTER_BUSY",
                            f"VM '{paths.vm_name}' is in state '{vm_state}' (expected 'STOPPED').",
                            "Stop tiny10 before reverting merged files on lv_game_master.",
                        )
                    clones = _configured_clones(paths)
                    cfg_uag = uag.OrchestratorConfig(
                        repo_dir=paths.repo_dir,
                        vg=paths.vg,
                        master_lv=paths.master_lv,
                        thinpool_lv=paths.thinpool_lv,
                        clones=clones,
                        mount_dir=paths.mount_dir,
                        hoyo_subdir=nc.resolve_default_hoyo_subdir(env_file=paths.env_file),
                        steam_subdir=nc.resolve_default_steam_subdir(env_file=paths.env_file),
                        garena_subdir=nc.resolve_default_garena_subdir(env_file=paths.env_file),
                        vm_name=paths.vm_name,
                        run_as_user=paths.run_as_user,
                        log_dir=paths.log_dir,
                        lock_file=paths.lock_file,
                        storage_backend=paths.storage_backend,
                    )
                    silent_logger = _NullLogger(paths.log_dir)
                    try:
                        with cs.MasterIscsiQuiesce(cfg_uag, silent_logger):
                            with uag.MasterVolumeMount(cfg_uag, silent_logger, read_only=False) as mnt:
                                updated = aia.revert_decision_by_id(
                                    decision_id,
                                    paths.clone_state_dir,
                                    master_mount_root=mnt,
                                    force_files=force_files,
                                    logger=silent_logger,
                                )
                    except nc.SafetyAbortError as exc:
                        raise ApiError("MASTER_BUSY", str(exc)) from exc
                    try:
                        mcc.bump_master_generation(
                            paths.clone_state_dir,
                            updated_by=f"ai:revert:{decision_id}",
                        )
                    except Exception:
                        pass
                finally:
                    lock.release()
            else:
                updated = aia.revert_decision_by_id(decision_id, paths.clone_state_dir)
                if updated.pop("_removed_redirect", False):
                    _sync_master_redirects_best_effort(paths)
            updated.pop("_removed_redirect", None)
            msg = updated.get("applied_summary") or "Decision reverted."
        else:
            raise ApiError("VALIDATION_ERROR", f"Unsupported action: {action!r}", exit_code=2)
    except aia.AiAdvisorError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    return {
        "ok": True,
        "decision": updated,
        "stats": aia.decision_stats(paths.clone_state_dir),
        "message": msg,
    }


def cmd_ai_clear_decisions(paths: ApiPaths, _args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("clear the AI decision log")
    removed = aia.clear_decisions(paths.clone_state_dir)
    return {
        "ok": True,
        "cleared": removed,
        "stats": aia.decision_stats(paths.clone_state_dir),
        "message": f"Cleared {removed} AI decision log entry(ies).",
    }


def cmd_ai_models(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    cfg = aia.get_config(paths.clone_state_dir, env_file=paths.env_file)
    if getattr(args, "provider", None):
        cfg["provider"] = args.provider
    if getattr(args, "llm_url", None):
        try:
            cfg["llm_url"] = aia.validate_http_url(args.llm_url, label="LLM URL")
        except aia.AiAdvisorError as exc:
            raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    res = aia.list_available_models(cfg, paths.clone_state_dir)
    return {
        "ok": True,
        "connected": bool(res.get("ok")),
        "provider": res.get("provider"),
        "models": res.get("models") or [],
        "error": res.get("error"),
    }


def cmd_ai_pull_model(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any] | None:
    require_privileged("pull an Ollama model")
    cfg = aia.get_config(paths.clone_state_dir, env_file=paths.env_file)
    if getattr(args, "provider", None):
        cfg["provider"] = args.provider
    if getattr(args, "llm_url", None):
        try:
            cfg["llm_url"] = aia.validate_http_url(args.llm_url, label="LLM URL")
        except aia.AiAdvisorError as exc:
            raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc

    raw_model = str(getattr(args, "model", "") or "").strip()
    try:
        provider = aia.normalize_provider(cfg.get("provider", "ollama"))
        if provider != "ollama":
            raise aia.AiAdvisorError(
                "Pulling models with 'ollama pull' is only supported when LLM Provider is Ollama."
            )
        model_name = aia.normalize_model(raw_model)
    except aia.AiAdvisorError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc

    stream_mode = bool(getattr(args, "stream", False))
    if not stream_mode:
        try:
            res = aia.pull_ollama_model(model_name, cfg, paths.clone_state_dir)
        except aia.AiAdvisorError as exc:
            raise ApiError("OLLAMA_PULL_FAILED", str(exc)) from exc
        return {
            **res,
            "message": (
                f"Pulled Ollama model '{res['model']}' "
                f"({len(res.get('models') or [])} model(s) installed)."
            ),
        }

    def _emit(payload: dict[str, Any]) -> None:
        print(json.dumps(payload, separators=(",", ":")), flush=True)

    def _handle_term(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt("Cancelled")

    prev_term = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, _handle_term)
    try:
        _emit(
            {
                "event": "start",
                "ok": True,
                "model": model_name,
                "command": f"ollama pull {model_name}",
            }
        )
        res = aia.pull_ollama_model(
            model_name,
            cfg,
            paths.clone_state_dir,
            progress_cb=lambda line: _emit(
                {"event": "progress", "ok": True, "model": model_name, "line": line}
            ),
        )
        _emit(
            {
                "event": "done",
                **res,
                "message": (
                    f"Pulled Ollama model '{res['model']}' "
                    f"({len(res.get('models') or [])} model(s) installed)."
                ),
            }
        )
    except KeyboardInterrupt:
        _emit(
            {
                "event": "error",
                "ok": False,
                "code": "CANCELLED",
                "message": f"Cancelled 'ollama pull {model_name}'.",
            }
        )
    except aia.AiAdvisorError as exc:
        _emit(
            {
                "event": "error",
                "ok": False,
                "code": "OLLAMA_PULL_FAILED",
                "message": str(exc),
            }
        )
    except Exception as exc:
        _emit(
            {
                "event": "error",
                "ok": False,
                "code": "OLLAMA_PULL_FAILED",
                "message": f"Failed to pull Ollama model '{model_name}': {exc}",
            }
        )
    finally:
        signal.signal(signal.SIGTERM, prev_term)
    return None


def cmd_ai_test(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    cfg = aia.get_config(paths.clone_state_dir, env_file=paths.env_file)
    if getattr(args, "config_stdin", False):
        overrides = _read_json_object_stdin("AI config")
        try:
            cfg = aia.normalize_config({**cfg, **overrides}, base_defaults=cfg)
        except aia.AiAdvisorError as exc:
            raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    return aia.test_connections(cfg, paths.clone_state_dir)


def cmd_ai_warmup(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("warm up the AI model in RAM")
    cfg = aia.get_config(paths.clone_state_dir, env_file=paths.env_file)
    if getattr(args, "config_stdin", False):
        overrides = _read_json_object_stdin("AI config")
        try:
            cfg = aia.normalize_config({**cfg, **overrides}, base_defaults=cfg)
        except aia.AiAdvisorError as exc:
            raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    try:
        res = aia.warmup_llm(
            cfg,
            paths.clone_state_dir,
            vm_name=paths.vm_name,
            run_as_user=paths.run_as_user,
        )
    except aia.AiAdvisorError as exc:
        raise ApiError("AI_WARMUP_FAILED", str(exc)) from exc
    return res


def cmd_ai_process_pending(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("process queued AI decisions")
    include_errors = bool(getattr(args, "include_errors", False))
    unload_after = False if bool(getattr(args, "no_unload", False)) else None
    try:
        res = aia.process_pending_decisions(
            paths.clone_state_dir,
            vm_name=paths.vm_name,
            run_as_user=paths.run_as_user,
            include_errors=include_errors,
            unload_after=unload_after,
            sync_master_fn=lambda: _sync_master_redirects_best_effort(paths),
        )
    except aia.AiAdvisorError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    return {
        **res,
        "stats": aia.decision_stats(paths.clone_state_dir),
    }


def cmd_ai_schedule(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("manage the nightly AI schedule")
    action = str(getattr(args, "action", "save") or "save").strip().lower()
    times = getattr(args, "times", None)
    try:
        res = aia.manage_ai_schedule(
            action,
            times=times,
            systemd_dir=paths.systemd_dir,
            repo_dir=paths.repo_dir,
            base=paths.clone_state_dir,
            python_bin=paths.python_bin,
            run_as_user=paths.run_as_user,
            log_dir=paths.log_dir,
        )
    except aia.AiAdvisorError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    cfg = aia.get_config(paths.clone_state_dir, env_file=paths.env_file)
    return {
        **res,
        "ai_schedule": _build_ai_schedule_info(paths, cfg),
    }


def cmd_ai_sync_ludusavi(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("sync the Ludusavi PCGamingWiki manifest")
    cfg = aia.get_config(paths.clone_state_dir, env_file=paths.env_file)
    if getattr(args, "url", None):
        cfg["ludusavi_url"] = args.url
    try:
        res = aia.sync_ludusavi_manifest(cfg, paths.clone_state_dir)
    except aia.AiAdvisorError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    except Exception as exc:
        raise ApiError("SYNC_FAILED", f"Failed to sync Ludusavi manifest: {exc}") from exc
    return {
        **res,
        "ludusavi": aia.ludusavi_cache_status(paths.clone_state_dir),
        "message": f"Synced Ludusavi manifest ({res['game_count']} games, {res['steam_index_count']} Steam IDs).",
    }


def cmd_ai_triage_scan(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    clone_lv = _single_clone(args.clone)
    require_privileged("run AI triage on a clone scan report")
    try:
        res = aia.triage_saved_clone_report(
            clone_lv,
            base=paths.clone_state_dir,
            vm_name=paths.vm_name,
            run_as_user=paths.run_as_user,
        )
    except aia.AiAdvisorError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    return {
        **res,
        "message": (
            f"AI ({res['mode'].upper()}) evaluated {res['decisions_logged']} folder(s) "
            f"for {clone_lv}."
        ),
    }


def cmd_ai_analyze_games(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("scan the master volume for new games with AI")
    cfg_ai = aia.get_config(paths.clone_state_dir, env_file=paths.env_file)
    if cfg_ai.get("mode", "off") == "off":
        raise ApiError(
            "VALIDATION_ERROR",
            "AI Mode is OFF. Switch AI Mode to ADVISORY or ON before analyzing games.",
            exit_code=2,
        )
    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    _maintenance_guard(paths, "analyze installed games with AI")

    lock = nc.ExclusiveLock(paths.lock_file)
    if not lock.acquire():
        raise ApiError(
            "LOCK_BUSY",
            f"Updater lock {lock.active_path or paths.lock_file} is currently busy.",
            "Wait for the running operation to finish.",
        )
    try:
        vm_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
        if not nc.is_vm_quiescent_state(vm_state):
            raise ApiError(
                "MASTER_BUSY",
                f"VM '{paths.vm_name}' is in state '{vm_state}' (expected 'STOPPED').",
                "Stop tiny10 before scanning the master volume.",
            )
        clones = _configured_clones(paths)
        cfg = uag.OrchestratorConfig(
            repo_dir=paths.repo_dir,
            vg=paths.vg,
            master_lv=paths.master_lv,
            thinpool_lv=paths.thinpool_lv,
            clones=clones,
            mount_dir=paths.mount_dir,
            hoyo_subdir=nc.resolve_default_hoyo_subdir(env_file=paths.env_file),
            steam_subdir=nc.resolve_default_steam_subdir(env_file=paths.env_file),
            garena_subdir=nc.resolve_default_garena_subdir(env_file=paths.env_file),
            vm_name=paths.vm_name,
            run_as_user=paths.run_as_user,
            lock_file=paths.lock_file,
            log_dir=paths.log_dir,
            run_fstrim=False,
            storage_backend=paths.storage_backend,
        )
        silent_logger = _NullLogger(paths.log_dir)
        force_all = bool(getattr(args, "force_all", False))
        try:
            with cs.MasterIscsiQuiesce(cfg, silent_logger):
                with uag.MasterVolumeMount(cfg, silent_logger, read_only=True) as mnt:
                    force_scopes: list[str] | None = None
                    if force_all:
                        discovered = aia._discover_games_on_mount(
                            mnt,
                            steam_subdir=cfg.steam_subdir,
                            hoyo_subdir=cfg.hoyo_subdir,
                        )
                        force_scopes = list(discovered.keys())
                    result = aia.detect_new_games_on_mount(
                        mnt,
                        steam_subdir=cfg.steam_subdir,
                        hoyo_subdir=cfg.hoyo_subdir,
                        trigger="manual_analyze",
                        base=paths.clone_state_dir,
                        vm_name=paths.vm_name,
                        run_as_user=paths.run_as_user,
                        force_analyze_scopes=force_scopes,
                    )
        except nc.SafetyAbortError as exc:
            raise ApiError("MASTER_BUSY", str(exc)) from exc
        except Exception as exc:
            raise ApiError("AI_ANALYZE_FAILED", f"AI game analysis failed: {exc}") from exc

        return {
            "ok": True,
            "mode": result["mode"],
            "new_games": result["new_games"],
            "decisions": result["decisions"],
            "message": (
                f"AI ({result['mode'].upper()}) analyzed {len(result['new_games'])} game(s) "
                f"and logged {len(result['decisions'])} decision(s)."
            ),
        }
    finally:
        lock.release()


def cmd_cancel_scan_clone_changes(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    clone_lv = _single_clone(args.clone)
    require_privileged("stop a clone scan")
    requested = mcc.request_scan_cancel(clone_lv, paths.clone_state_dir)
    return {
        "ok": True,
        "clone": clone_lv,
        "cancelled": requested,
        "message": (
            f"Stop requested for {clone_lv}; the scan will save a partial report "
            "and release the clone safely."
            if requested
            else f"No scan is currently running for {clone_lv}."
        ),
    }


def _read_merge_paths_from_stdin(max_bytes: int = 64 * 1024 * 1024) -> list[str]:
    raw = sys.stdin.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ApiError(
            "VALIDATION_ERROR",
            "Selected path list exceeds maximum supported size.",
            exit_code=2,
        )
    stripped = raw.strip()
    if not stripped:
        return []
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ApiError(
                "VALIDATION_ERROR",
                f"Invalid JSON path list on stdin: {exc}",
                exit_code=2,
            ) from exc
        if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
            raise ApiError(
                "VALIDATION_ERROR",
                "Expected a JSON array of path strings on stdin.",
                exit_code=2,
            )
        return parsed
    return [line for line in raw.splitlines() if line.strip()]


def _write_merge_selection_file(
    clone_state_dir: Path, clone_lv: str, paths_list: Sequence[str]
) -> Path:
    clone_state_dir.mkdir(parents=True, exist_ok=True)
    target = clone_state_dir / f"{clone_lv}.merge-selection.json"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{clone_lv}.merge-selection.", suffix=".tmp", dir=str(clone_state_dir)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            os.fchmod(fp.fileno(), 0o600)
            fp.write(json.dumps(list(paths_list), ensure_ascii=False))
            fp.flush()
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target


def _launch_clone_changes_unit(
    paths: ApiPaths,
    *,
    action: str,
    clone_lv: str,
    paths_list: Sequence[str] | None = None,
    roots: str | None = None,
) -> dict[str, Any]:
    require_privileged(f"{action} clone changes")

    if action == "merge":
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in paths_list or []:
            try:
                rel = mcc.normalize_rel_path(raw)
            except mcc.CloneChangesError as exc:
                raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
            if rel not in seen:
                seen.add(rel)
                cleaned.append(rel)
        if not cleaned:
            raise ApiError(
                "VALIDATION_ERROR",
                "Select at least one changed file or folder to merge.",
                exit_code=2,
            )
        if len(cleaned) > 100000:
            raise ApiError(
                "VALIDATION_ERROR",
                "Too many selected paths (maximum 100000).",
                exit_code=2,
            )
        paths_list = cleaned

    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    _maintenance_guard(paths, f"{action} clone changes")

    if not shutil.which("systemd-run"):
        raise ApiError(
            "SYSTEMD_RUN_MISSING",
            "'systemd-run' command is not available on this host.",
        )
    helper = paths.repo_dir / "merge_clone_changes.py"
    if not helper.is_file():
        raise ApiError("SCRIPT_MISSING", f"Required script not found: {helper}")

    nc.run_capture(["systemctl", "reset-failed", CLONE_CHANGES_MANUAL_UNIT], timeout=10)
    unit_base = CLONE_CHANGES_MANUAL_UNIT[:-8]
    cmd = [
        "systemd-run",
        f"--unit={unit_base}",
        f"--description=NAS Clone Changes ({action} {clone_lv})",
        "--service-type=oneshot",
        "--no-block",
        f"--working-directory={paths.repo_dir}",
        "--setenv=PYTHONDONTWRITEBYTECODE=1",
        f"--setenv=PATH={nc.ENRICHED_PATH}",
        "--property=TimeoutStartSec=infinity",
        "--property=KillMode=mixed",
        "--property=StandardOutput=journal",
        "--property=StandardError=journal",
        paths.python_bin,
        str(helper),
        "--run-as",
        paths.run_as_user,
        "--lock-file",
        str(paths.lock_file),
        "--log-dir",
        str(paths.log_dir),
        "--state-dir",
        str(paths.clone_state_dir),
        "--vg",
        paths.vg,
        "--master-lv",
        paths.master_lv,
        "--thinpool",
        paths.thinpool_lv,
        "--vm-name",
        paths.vm_name,
        "--mount-dir",
        str(paths.mount_dir),
        action,
        "--clone",
        clone_lv,
    ]
    if action == "scan" and roots:
        cmd.extend(["--roots", roots])
    if action == "merge":
        selection_file = _write_merge_selection_file(
            paths.clone_state_dir, clone_lv, paths_list or []
        )
        cmd.extend(["--paths-file", str(selection_file)])

    _seed_initial_progress(
        paths,
        unit=CLONE_CHANGES_MANUAL_UNIT,
        action=f"{action}-clone-changes",
        target_type="clone-changes",
        target_id=clone_lv,
        target_name=f"{action.title()} {clone_lv}",
        message=f"Starting {action} for {clone_lv}...",
    )
    _run_helper_command(cmd, env=nc.build_base_env({"PYTHONDONTWRITEBYTECODE": "1"}))
    selected_count = len(paths_list or [])
    return {
        "ok": True,
        "unit": CLONE_CHANGES_MANUAL_UNIT,
        "action": action,
        "clone": clone_lv,
        "path_count": selected_count,
        "paths": list(paths_list or []) if selected_count <= 200 else [],
        "message": f"Started {action} for {clone_lv} asynchronously.",
    }


def cmd_scan_clone_changes(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    clone_lv = _single_clone(args.clone)
    return _launch_clone_changes_unit(
        paths,
        action="scan",
        clone_lv=clone_lv,
        roots=args.roots,
    )


def cmd_merge_clone_changes(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    clone_lv = _single_clone(args.clone)
    selected_paths = list(args.paths or [])
    if getattr(args, "paths_stdin", False):
        selected_paths.extend(_read_merge_paths_from_stdin())
    return _launch_clone_changes_unit(
        paths,
        action="merge",
        clone_lv=clone_lv,
        paths_list=selected_paths,
    )


def cmd_discard_clone_changes(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    clone_lv = _single_clone(args.clone)
    require_privileged("discard clone changes")
    had_hold = mcc.get_hold(clone_lv, paths.clone_state_dir)["exists"]
    result = _launch_refresh_unit(
        paths,
        (clone_lv,),
        dry_run=False,
        force=False,
        disconnect_clients=True,
        discard=True,
        action="discard-clone-changes",
        target_name=f"Discard & Refresh {clone_lv}",
        start_message=f"Discarding changes and refreshing {clone_lv}...",
    )
    result["hold_cleared"] = had_hold
    result["message"] = (
        f"Discarding the review hold for {clone_lv}; the refresh unit will disconnect the client and recreate the clone."
        if had_hold
        else f"No review hold was active for {clone_lv}; a refresh was started asynchronously."
    )
    return result


# ---------------------------------------------------------------------------
# Game Search, Catalog, Read-Only Library Scan & Async Install/Uninstall
# ---------------------------------------------------------------------------


class _NullLogger(nc.RunLogger):
    """In-memory silent RunLogger used for read-only master inspection."""

    def __init__(self, log_dir: Path) -> None:
        super().__init__(log_dir, file_prefix="scan")

    def log(self, message: str) -> None:
        return None


class _CachedHoyoApi:
    """Adapter exposing a pre-fetched HoYoPlay catalog without re-querying the network."""

    def __init__(self, entries: list[Any]) -> None:
        self._entries = entries

    def fetch_catalog(self, regions: list[str] | None = None, language: str = "en-us") -> list[Any]:
        return list(self._entries)


def _configured_clones(paths: ApiPaths) -> tuple[str, ...]:
    watch_env = read_env_file(paths.watcher_config)
    raw_clones = watch_env.get("WATCH_CLONES") or watch_env.get("CLONES") or ""
    if raw_clones:
        if raw_clones.strip().lower() == "none":
            return ()
        try:
            return validate_clone_names(raw_clones)
        except ApiError:
            pass
    env_clones = nc.resolve_env_value("NAS_CLONES", "", env_file=paths.env_file)
    if env_clones:
        if env_clones.strip().lower() == "none":
            return ()
        try:
            return validate_clone_names(env_clones)
        except ApiError:
            pass
    return nc.DEFAULT_CLONES


def _maintenance_config(paths: ApiPaths) -> mm.MaintenanceConfig:
    return mm.MaintenanceConfig(
        vg=paths.vg,
        master_lv=paths.master_lv,
        clones=_configured_clones(paths),
        master_mount_dir=paths.mount_dir,
        clone_mount_root=mm.default_clone_mount_root(),
        vm_name=paths.vm_name,
        run_as_user=paths.run_as_user,
        lock_file=paths.lock_file,
        state_dir=paths.maintenance_state_dir,
        storage_backend=paths.storage_backend,
    )


def cmd_search_steam(query: str) -> dict[str, Any]:
    cleaned = (query or "").strip()
    if not cleaned or len(cleaned) > 120:
        raise ApiError(
            "VALIDATION_ERROR",
            "Search query must be between 1 and 120 characters.",
            exit_code=2,
        )
    items = mg.search_steam_store(cleaned)
    return {
        "ok": True,
        "query": cleaned,
        "items": items,
    }


def cmd_browse_steam_f2p(args: argparse.Namespace) -> dict[str, Any]:
    try:
        free_only = nc.parse_bool_flag(args.free_only, name="free-only")
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc

    if args.start < 0:
        raise ApiError("VALIDATION_ERROR", "Offset '--start' must be >= 0.", exit_code=2)
    if not (1 <= args.count <= 50):
        raise ApiError(
            "VALIDATION_ERROR",
            "Page size '--count' must be between 1 and 50.",
            exit_code=2,
        )

    try:
        result = steam_store.browse_steam_games(
            query=args.query,
            free_only=free_only,
            sort=args.sort,
            tag=args.tag,
            start=args.start,
            count=args.count,
        )
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    except steam_store.SteamStoreError as exc:
        raise ApiError("STEAM_STORE_ERROR", str(exc)) from exc

    return {"ok": True, **result}


def cmd_steam_dlcs(args: argparse.Namespace) -> dict[str, Any]:
    (appid,) = validate_steam_appids(args.appid, single=True)
    try:
        free_only = nc.parse_bool_flag(args.free_only, name="free-only")
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc

    raw_installed = (args.installed_dlcs or "").strip()
    installed_dlcs = (
        validate_steam_appids(raw_installed, single=False) if raw_installed else ()
    )

    try:
        result = steam_store.fetch_steam_game_dlcs(
            appid,
            free_only=free_only,
            installed_dlcs=installed_dlcs,
        )
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    except steam_store.SteamStoreError as exc:
        raise ApiError("STEAM_STORE_ERROR", str(exc)) from exc

    return {"ok": True, **result}


def cmd_steam_branches(args: argparse.Namespace) -> dict[str, Any]:
    (appid,) = validate_steam_appids(args.appid, single=True)
    try:
        result = steam_store.fetch_steam_game_branches(appid)
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    except steam_store.SteamStoreError as exc:
        raise ApiError("STEAM_STORE_ERROR", str(exc)) from exc

    return {"ok": True, **result}


def cmd_hoyo_catalog(raw_regions: str) -> dict[str, Any]:
    regions = validate_hoyo_regions(raw_regions)
    client = _hoyo_api.HoyoApiClient()
    try:
        entries = client.fetch_catalog(list(regions))
    except (_hoyo_api.HoyoApiError, ValueError, OSError) as exc:
        raise ApiError("CATALOG_ERROR", f"Failed to fetch HoYoPlay catalog: {exc}") from exc

    games = [
        {
            "biz": entry.biz,
            "game_id": entry.game_id,
            "short_id": entry.short_id,
            "region": entry.region,
            "name": entry.name,
            "live_version": entry.main_branch.tag if entry.main_branch else None,
            "predownload_version": (
                entry.pre_download_branch.tag if entry.pre_download_branch else None
            ),
            "supports_voice_packs": entry.supports_voice_packs,
            "default_install_dir": entry.default_install_dir,
        }
        for entry in entries
    ]
    return {
        "ok": True,
        "regions": list(regions),
        "games": games,
    }


def _scan_steam_games_mounted(mnt: Path, steam_subdir: str) -> list[dict[str, Any]]:
    steam_dir = uag.resolve_case_insensitive_subdir(mnt, steam_subdir)
    if not steam_dir.is_dir():
        return []
    try:
        steamapps = usl.resolve_steamapps_dir(steam_dir, create_if_missing=False)
    except FileNotFoundError:
        return []

    rows: list[dict[str, Any]] = []
    for app in usl.scan_installed_apps(steamapps):
        dlcs = sorted(
            set(app.mounted_optional_dlcs)
            | set(app.user_optional_dlcs)
            | set(app.installed_dlc_appids),
            key=int,
        )
        clean_state = usl.is_clean_installed_state(app.state_flags)
        incomplete = False
        incomplete_reason = ""
        if not clean_state:
            incomplete = True
            incomplete_reason = f"StateFlags={app.state_flags} (incomplete installation)"
        elif (
            app.appid not in usl.SHARED_REDIST_APPIDS
            and app.has_explicit_zero_size
            and not app.installed_depots
            and not usl._installdir_has_files(steamapps, app)
        ):
            incomplete = True
            incomplete_reason = "No game files downloaded (0 bytes / 0 depots)"
        rows.append(
            {
                "appid": app.appid,
                "name": app.name,
                "installdir": app.installdir,
                "local_buildid": app.local_buildid,
                "state_flags": app.state_flags,
                "clean_state": clean_state,
                "incomplete": incomplete,
                "incomplete_reason": incomplete_reason,
                "branch": app.branch,
                "language": app.language,
                "size_on_disk": app.size_on_disk,
                "dlcs": dlcs,
            }
        )
    return rows


def _call_cs_with_backend(
    fn: Any, *args: Any, storage_backend: str | None, **kwargs: Any
) -> Any:
    """Forward an explicit storage backend only when the callee accepts it."""
    if storage_backend:
        accepts_backend = False
        try:
            params = inspect.signature(fn).parameters
            accepts_backend = "backend" in params or any(
                param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
            )
        except (TypeError, ValueError):
            accepts_backend = False
        if accepts_backend:
            return fn(*args, backend=storage_backend, **kwargs)
    return fn(*args, **kwargs)


def _scan_hoyo_games_mounted(
    mnt: Path,
    hoyo_subdir: str,
    regions: tuple[str, ...],
    catalog: list[Any] | None,
) -> list[dict[str, Any]]:
    hoyo_dir = uag.resolve_case_insensitive_subdir(mnt, hoyo_subdir)
    incomplete_by_biz: dict[str, tuple[Path, dict[str, Any]]] = {}
    if hoyo_dir.is_dir():
        for inc_dir, inc_meta in hoyo_scanner.find_incomplete_game_dirs(hoyo_dir):
            inc_biz = str(inc_meta.get("biz") or "").strip().lower()
            if inc_biz and inc_biz not in incomplete_by_biz:
                incomplete_by_biz[inc_biz] = (inc_dir, inc_meta)

    if catalog is not None:
        engine = _hoyo_engine.HoyoNasEngine(
            games_root=hoyo_dir,
            api=_CachedHoyoApi(catalog),  # type: ignore[arg-type]
            regions=list(regions),
        )
        plans = engine.build_status_plans()
        out_rows: list[dict[str, Any]] = []
        for plan in plans:
            inc_entry = incomplete_by_biz.get(plan.catalog.biz.lower()) if plan.installed is None else None
            is_incomplete = inc_entry is not None
            inc_meta = inc_entry[1] if inc_entry else {}
            inc_langs = list(inc_meta.get("audio_langs") or []) if is_incomplete else []
            out_rows.append(
                {
                    "biz": plan.catalog.biz,
                    "game_id": plan.catalog.game_id,
                    "short_id": plan.catalog.short_id,
                    "region": plan.catalog.region,
                    "name": plan.catalog.name,
                    "installed": plan.installed is not None,
                    "incomplete": is_incomplete,
                    "incomplete_reason": (
                        f"Incomplete install ({inc_meta.get('target_version') or 'interrupted'})"
                        if is_incomplete
                        else ""
                    ),
                    "local_version": plan.installed.local_version if plan.installed else None,
                    "live_version": plan.catalog.main_branch.tag if plan.catalog.main_branch else None,
                    "predownload_version": (
                        plan.catalog.pre_download_branch.tag
                        if plan.catalog.pre_download_branch
                        else None
                    ),
                    "action": "INCOMPLETE" if is_incomplete else plan.action.value,
                    "detail": (
                        f"Incomplete installation in {inc_entry[0].name}"
                        if inc_entry is not None
                        else plan.detail
                    ),
                    "audio_langs": list(plan.installed.audio_langs) if plan.installed else inc_langs,
                    "supports_voice_packs": plan.catalog.supports_voice_packs,
                    "install_folder": (
                        plan.installed.install_path.name
                        if plan.installed
                        else (inc_entry[0].name if inc_entry is not None else plan.catalog.default_install_dir)
                    ),
                }
            )
        return out_rows

    # Offline fallback: inspect local HoYo game directories without remote catalog
    if not hoyo_dir.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for cand in hoyo_scanner._candidate_game_dirs(hoyo_dir):
        cfg_path = cand / "config.ini"
        try:
            ini_data = hoyo_scanner.parse_ini_simple(cfg_path) if cfg_path.is_file() else {}
        except OSError:
            ini_data = {}
        meta = hoyo_scanner.read_game_meta(cand)
        general = ini_data.get("general") or ini_data.get("") or {}
        local_ver = general.get("game_version") or str(meta.get("game_version") or "")
        install_status = str(meta.get("install_status") or "").strip().lower()
        is_incomplete = install_status in {"incomplete", "installing"} or (not local_ver and bool(meta))
        if not local_ver and not is_incomplete:
            continue
        biz = str(meta.get("biz") or general.get("game_biz") or general.get("biz") or cand.name).strip()
        name = str(meta.get("name") or cand.name).strip()
        region = str(meta.get("region") or ("CNREL" if "_cn" in biz.lower() else "OSREL")).strip()
        supports_voice = not biz.lower().startswith("bh3")
        audio_langs = (
            hoyo_scanner.detect_audio_packs(cand)
            if (supports_voice and local_ver)
            else list(meta.get("audio_langs") or [])
        )
        rows.append(
            {
                "biz": biz,
                "game_id": str(meta.get("game_id") or ""),
                "short_id": biz.split("_", 1)[0],
                "region": region,
                "name": name,
                "installed": bool(local_ver and not is_incomplete),
                "incomplete": is_incomplete,
                "incomplete_reason": "Incomplete installation (interrupted)" if is_incomplete else "",
                "local_version": local_ver or None,
                "live_version": None,
                "predownload_version": None,
                "action": "INCOMPLETE" if is_incomplete else "OFFLINE",
                "detail": (
                    "Incomplete installation (interrupted)"
                    if is_incomplete
                    else f"Installed v{local_ver} (catalog unavailable)"
                ),
                "audio_langs": audio_langs,
                "supports_voice_packs": supports_voice,
                "install_folder": cand.name,
            }
        )
    return rows


def cmd_scan_games(paths: ApiPaths, raw_regions: str) -> dict[str, Any]:
    regions = validate_hoyo_regions(raw_regions)
    require_privileged("scan installed games on the master volume")

    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    _maintenance_guard(paths, "scan installed games on the master volume")

    lock = nc.ExclusiveLock(paths.lock_file)
    if not lock.acquire():
        raise ApiError(
            "LOCK_BUSY",
            f"Updater lock {lock.active_path or paths.lock_file} is currently busy.",
            "Wait for the running operation to finish.",
        )

    try:
        vm_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
        if not nc.is_vm_quiescent_state(vm_state):
            raise ApiError(
                "MASTER_BUSY",
                f"VM '{paths.vm_name}' is in state '{vm_state}' (expected 'STOPPED' or not present).",
                "Stop tiny10 before scanning the master volume.",
            )

        catalog: list[Any] | None = None
        catalog_warning = ""
        try:
            catalog = _hoyo_api.HoyoApiClient().fetch_catalog(list(regions))
        except (_hoyo_api.HoyoApiError, ValueError, OSError) as exc:
            catalog_warning = f"HoYoPlay online catalog unavailable: {exc}"

        clones = _configured_clones(paths)
        cfg = uag.OrchestratorConfig(
            repo_dir=paths.repo_dir,
            vg=paths.vg,
            master_lv=paths.master_lv,
            thinpool_lv=paths.thinpool_lv,
            clones=clones,
            mount_dir=paths.mount_dir,
            hoyo_subdir=nc.resolve_default_hoyo_subdir(env_file=paths.env_file),
            steam_subdir=nc.resolve_default_steam_subdir(env_file=paths.env_file),
            garena_subdir=nc.resolve_default_garena_subdir(env_file=paths.env_file),
            vm_name=paths.vm_name,
            run_as_user=paths.run_as_user,
            lock_file=paths.lock_file,
            log_dir=paths.log_dir,
            run_fstrim=False,
            storage_backend=paths.storage_backend,
        )
        silent_logger = _NullLogger(paths.log_dir)

        try:
            with cs.MasterIscsiQuiesce(cfg, silent_logger):
                with uag.MasterVolumeMount(cfg, silent_logger, read_only=True) as mnt:
                    steam_rows = _scan_steam_games_mounted(mnt, cfg.steam_subdir)
                    hoyo_rows = _scan_hoyo_games_mounted(
                        mnt, cfg.hoyo_subdir, regions, catalog
                    )
                    if aia.is_ai_active(paths.clone_state_dir):
                        try:
                            aia.detect_new_games_on_mount(
                                mnt,
                                steam_subdir=cfg.steam_subdir,
                                hoyo_subdir=cfg.hoyo_subdir,
                                trigger="new_game_install",
                                base=paths.clone_state_dir,
                                vm_name=paths.vm_name,
                                run_as_user=paths.run_as_user,
                            )
                        except Exception:
                            pass
        except nc.SafetyAbortError as exc:
            raise ApiError("MASTER_BUSY", str(exc)) from exc
        except ApiError:
            raise
        except Exception as exc:
            raise ApiError("SCAN_FAILED", f"Failed to scan master game volume: {exc}") from exc

        return {
            "ok": True,
            "scanned_at_iso": datetime.now().astimezone().isoformat(timespec="seconds"),
            "regions": list(regions),
            "catalog_warning": catalog_warning,
            "steam": steam_rows,
            "hoyo": hoyo_rows,
        }
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# Anime Games Launcher (AGL) catalog, scan, install/uninstall
# ---------------------------------------------------------------------------


_AGL_GAME_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_AGL_EDITION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _agl_catalog_fetch(paths: ApiPaths, *, force_refresh: bool = False) -> tuple[list[Any], str]:
    from agl_nas.catalog import AglCatalogError, fetch_catalog

    cache_dir = paths.lock_file.parent / "agl-catalog-cache"
    try:
        return (
            fetch_catalog(
                cache_dir=cache_dir,
                force_refresh=force_refresh,
                timeout=15.0,
            ),
            "",
        )
    except AglCatalogError as exc:
        return [], str(exc)


def cmd_agl_catalog(paths: ApiPaths, force_refresh: bool = False) -> dict[str, Any]:
    games, warning = _agl_catalog_fetch(paths, force_refresh=force_refresh)
    if warning and not games:
        raise ApiError("AGL_CATALOG_FAILED", f"Failed to load AGL catalog: {warning}")
    return {
        "ok": True,
        "warning": warning,
        "games": [g.to_dict() for g in games],
    }


def _scan_agl_games_mounted(
    mnt: Path,
    agl_subdir: str,
    catalog: list[Any],
    paths: ApiPaths,
) -> list[dict[str, Any]]:
    from agl_nas.engine import AglNasEngine

    agl_root = uag.resolve_case_insensitive_subdir(mnt, agl_subdir)
    engine = AglNasEngine(
        agl_root,
        catalog=catalog,
        repo_dir=paths.repo_dir,
        registry_url=None,
        log_cb=lambda _msg: None,
    )
    return engine.scan()


def cmd_agl_scan(paths: ApiPaths) -> dict[str, Any]:
    require_privileged("scan installed AGL games on the master volume")

    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    _maintenance_guard(paths, "scan installed AGL games on the master volume")

    lock = nc.ExclusiveLock(paths.lock_file)
    if not lock.acquire():
        raise ApiError(
            "LOCK_BUSY",
            f"Updater lock {lock.active_path or paths.lock_file} is currently busy.",
            "Wait for the running operation to finish.",
        )

    try:
        vm_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
        if not nc.is_vm_quiescent_state(vm_state):
            raise ApiError(
                "MASTER_BUSY",
                f"VM '{paths.vm_name}' is in state '{vm_state}' (expected 'STOPPED' or not present).",
                "Stop tiny10 before scanning the master volume.",
            )

        catalog, catalog_warning = _agl_catalog_fetch(paths)
        agl_subdir = nc.resolve_default_agl_subdir(env_file=paths.env_file)
        clones = _configured_clones(paths)
        cfg = uag.OrchestratorConfig(
            repo_dir=paths.repo_dir,
            vg=paths.vg,
            master_lv=paths.master_lv,
            thinpool_lv=paths.thinpool_lv,
            clones=clones,
            mount_dir=paths.mount_dir,
            hoyo_subdir=nc.resolve_default_hoyo_subdir(env_file=paths.env_file),
            agl_subdir=agl_subdir,
            steam_subdir=nc.resolve_default_steam_subdir(env_file=paths.env_file),
            garena_subdir=nc.resolve_default_garena_subdir(env_file=paths.env_file),
            vm_name=paths.vm_name,
            run_as_user=paths.run_as_user,
            lock_file=paths.lock_file,
            log_dir=paths.log_dir,
            run_fstrim=False,
            storage_backend=paths.storage_backend,
        )
        silent_logger = _NullLogger(paths.log_dir)

        rows: list[dict[str, Any]] = []
        try:
            with cs.MasterIscsiQuiesce(cfg, silent_logger):
                with uag.MasterVolumeMount(cfg, silent_logger, read_only=True) as mnt:
                    rows = _scan_agl_games_mounted(mnt, agl_subdir, catalog, paths)
        except nc.SafetyAbortError as exc:
            raise ApiError("MASTER_BUSY", str(exc)) from exc
        except ApiError:
            raise
        except Exception as exc:
            raise ApiError("SCAN_FAILED", f"Failed to scan AGL games on master volume: {exc}") from exc

        return {
            "ok": True,
            "scanned_at_iso": datetime.now().astimezone().isoformat(timespec="seconds"),
            "catalog_warning": catalog_warning,
            "subdir": agl_subdir,
            "games": rows,
        }
    finally:
        lock.release()


def validate_agl_game(raw: str) -> str:
    cleaned = (raw or "").strip()
    if not _AGL_GAME_ID_RE.fullmatch(cleaned):
        raise ApiError(
            "VALIDATION_ERROR",
            f"Invalid AGL game identifier {raw!r}.",
            exit_code=2,
        )
    from agl_nas.catalog import HOYO_GAMES

    if cleaned.lower() in HOYO_GAMES or cleaned.lower() in {
        str(meta.get("game_name", "")).lower() for meta in HOYO_GAMES.values()
    }:
        raise ApiError(
            "VALIDATION_ERROR",
            f"{cleaned} is a HoYo game and must be installed from the HoYoPlay tab.",
            exit_code=2,
        )
    return cleaned


def cmd_install_agl(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    game_id = validate_agl_game(args.game)
    edition = str(getattr(args, "edition", "") or "").strip()
    if edition and not _AGL_EDITION_RE.fullmatch(edition):
        raise ApiError("VALIDATION_ERROR", f"Invalid AGL edition {edition!r}.", exit_code=2)
    target = f"{game_id}:{edition}" if edition else game_id
    game_name = str(getattr(args, "name", "") or "").strip()
    refresh_flag = "--refresh-clones" if args.refresh_clones is True else "--no-refresh-clones"
    extra = ["--install-agl", target, refresh_flag]
    return _launch_manage_games(
        paths,
        extra,
        f"NAS Game Manager (Install AGL {target})",
        {
            "action": "install-agl",
            "game": game_id,
            "edition": edition,
            "refresh_clones": bool(args.refresh_clones is True),
        },
        action_label="install AGL game",
        progress_seed={
            "action": "install-agl",
            "target_type": "agl",
            "target_id": game_id,
            "target_name": game_name or game_id,
            "message": f"Installing {game_name or game_id}...",
        },
    )


def cmd_uninstall_agl(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    game_id = validate_agl_game(args.game)
    game_name = str(getattr(args, "name", "") or "").strip()
    refresh_flag = "--refresh-clones" if args.refresh_clones is True else "--no-refresh-clones"
    extra = ["--uninstall-agl", game_id, refresh_flag]
    return _launch_manage_games(
        paths,
        extra,
        f"NAS Game Manager (Uninstall AGL {game_id})",
        {
            "action": "uninstall-agl",
            "game": game_id,
            "refresh_clones": bool(args.refresh_clones is True),
        },
        action_label="uninstall AGL game",
        progress_seed={
            "action": "uninstall-agl",
            "target_type": "agl",
            "target_id": game_id,
            "target_name": game_name or game_id,
            "message": f"Removing {game_name or game_id}...",
        },
    )


def _write_secret_file(secret_dir: Path, secret_value: str) -> Path:
    """Write a short-lived 0600 file holding a secret so it never enters argv or unit env."""
    secret_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".nas-secret-", dir=str(secret_dir))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        payload = secret_value.encode("utf-8")
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write creating secret file")
            view = view[written:]
        os.close(fd)
        fd = -1
        return tmp_path
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        tmp_path.unlink(missing_ok=True)
        raise


def _launch_manage_games(
    paths: ApiPaths,
    extra_args: list[str],
    description: str,
    summary_fields: dict[str, Any],
    *,
    action_label: str,
    extra_env: dict[str, str] | None = None,
    beta_password: str = "",
    progress_seed: dict[str, str] | None = None,
) -> dict[str, Any]:
    require_privileged(action_label)

    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    _maintenance_guard(paths, action_label)

    if not shutil.which("systemd-run"):
        raise ApiError(
            "SYSTEMD_RUN_MISSING",
            "'systemd-run' command is not available on this host.",
        )

    manager = paths.repo_dir / "manage_games.py"
    if not manager.is_file():
        raise ApiError("SCRIPT_MISSING", f"Required script not found: {manager}")

    nc.run_capture(["systemctl", "reset-failed", MANAGER_MANUAL_UNIT], timeout=10)

    unit_base = MANAGER_MANUAL_UNIT[:-8]
    clones = _configured_clones(paths)
    env_args = [
        "--setenv=PYTHONDONTWRITEBYTECODE=1",
        "--setenv=PYTHONUNBUFFERED=1",
        f"--setenv=PATH={nc.ENRICHED_PATH}",
    ]
    for env_key, env_val in (extra_env or {}).items():
        env_args.append(f"--setenv={env_key}={env_val}")

    secret_file: Path | None = None
    if beta_password:
        secret_file = _write_secret_file(paths.lock_file.parent, beta_password)

    launch_extra_args = list(extra_args)
    if secret_file is not None:
        launch_extra_args.extend(["--beta-password-file", str(secret_file)])

    cmd = [
        "systemd-run",
        f"--unit={unit_base}",
        f"--description={description}",
        "--service-type=oneshot",
        "--no-block",
        f"--working-directory={paths.repo_dir}",
        *env_args,
        "--property=TimeoutStartSec=infinity",
        "--property=KillMode=mixed",
        "--property=StandardOutput=journal",
        "--property=StandardError=journal",
        paths.python_bin,
        str(manager),
        "--run-as",
        paths.run_as_user,
        "--lock-file",
        str(paths.lock_file),
        "--vg",
        paths.vg,
        "--master-lv",
        paths.master_lv,
        "--thinpool",
        paths.thinpool_lv,
        "--clones",
        ",".join(clones),
        "--vm-name",
        paths.vm_name,
        "--mount-dir",
        str(paths.mount_dir),
        *launch_extra_args,
    ]
    try:
        if progress_seed:
            _seed_initial_progress(
                paths,
                unit=MANAGER_MANUAL_UNIT,
                action=progress_seed.get("action", ""),
                target_type=progress_seed.get("target_type", ""),
                target_id=progress_seed.get("target_id", ""),
                target_name=progress_seed.get("target_name", ""),
                message=progress_seed.get("message", f"Starting {action_label}..."),
            )
        _run_helper_command(cmd, env=nc.build_base_env({"PYTHONDONTWRITEBYTECODE": "1"}))
    except BaseException:
        if secret_file is not None:
            secret_file.unlink(missing_ok=True)
        raise
    payload = {
        "ok": True,
        "unit": MANAGER_MANUAL_UNIT,
        "message": f"Started {MANAGER_MANUAL_UNIT} asynchronously.",
    }
    payload.update(summary_fields)
    return payload


def cmd_install_steam(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    appids = validate_steam_appids(args.appid, single=False)
    branch = validate_steam_branch(args.branch)
    raw_beta_password = getattr(args, "beta_password", "") or ""
    if not raw_beta_password and getattr(args, "beta_password_stdin", False):
        raw_beta_password = sys.stdin.read(4096).rstrip("\r\n")
    beta_password = validate_steam_beta_password(raw_beta_password)
    language = validate_steam_language(getattr(args, "language", "") or "")
    game_name = str(getattr(args, "name", "") or "").strip()
    refresh_flag = "--refresh-clones" if args.refresh_clones is True else "--no-refresh-clones"
    extra = [
        "--install-steam",
        ",".join(appids),
        "--branch",
        branch,
        refresh_flag,
    ]
    if args.validate:
        extra.append("--validate")
    if language:
        extra.extend(["--language", language])

    appids_csv = ",".join(appids)
    verb = "Validating" if args.validate else "Installing"
    return _launch_manage_games(
        paths,
        extra,
        f"NAS Game Manager (Install Steam AppID {appids_csv})",
        {
            "action": "install-steam",
            "appids": list(appids),
            "branch": branch,
            "language": language,
            "validate": bool(args.validate),
            "has_beta_password": bool(beta_password),
            "refresh_clones": bool(args.refresh_clones is True),
        },
        action_label="install Steam games",
        beta_password=beta_password,
        progress_seed={
            "action": "install-steam",
            "target_type": "steam",
            "target_id": appids_csv,
            "target_name": game_name or f"Steam App {appids_csv}",
            "message": f"{verb} {game_name or f'AppID {appids_csv}'}...",
        },
    )


def cmd_uninstall_steam(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    appids = validate_steam_appids(args.appid, single=False, forbid_shared_redist=True)
    appids_csv = ",".join(appids)
    game_name = str(getattr(args, "name", "") or "").strip()
    refresh_flag = "--refresh-clones" if args.refresh_clones is True else "--no-refresh-clones"
    extra = ["--uninstall-steam", appids_csv, refresh_flag]

    return _launch_manage_games(
        paths,
        extra,
        f"NAS Game Manager (Uninstall Steam AppID {appids_csv})",
        {
            "action": "uninstall-steam",
            "appid": appids_csv,
            "appids": list(appids),
            "refresh_clones": bool(args.refresh_clones is True),
        },
        action_label="uninstall Steam game(s)",
        progress_seed={
            "action": "uninstall-steam",
            "target_type": "steam",
            "target_id": appids_csv,
            "target_name": game_name or (f"Steam App {appids_csv}" if len(appids) == 1 else f"{len(appids)} Steam games"),
            "message": f"Removing {game_name or f'AppID {appids_csv}'}...",
        },
    )


def _garena_state_path(paths: ApiPaths) -> Path:
    return paths.clone_state_dir / gpipe.GARENA_STATE_FILENAME


def _collect_garena_cached_status(paths: ApiPaths) -> dict[str, Any]:
    subdir = nc.resolve_default_garena_subdir(env_file=paths.env_file)
    state_path = _garena_state_path(paths)
    cached = gpipe.read_state_file(state_path)
    detected_installs = (
        list(cached.get("detected_installs") or [])
        if isinstance(cached, dict)
        else []
    )
    cached_subdir = str(cached.get("subdir") or "").strip() if isinstance(cached, dict) else ""
    path_matches = bool(
        isinstance(cached, dict)
        and (not cached_subdir or cached_subdir.lower() == subdir.lower())
    )
    return {
        "subdir": subdir,
        "default_subdir": nc.DEFAULT_GARENA_SUBDIR,
        "app_id": gpipe.DEFAULT_APP_ID,
        "branch_id": gpipe.DEFAULT_BRANCH_ID,
        "country": gpipe.DEFAULT_COUNTRY,
        "app_name": gpipe.DEFAULT_APP_NAME,
        "state_file": str(state_path),
        "state": cached if path_matches else None,
        "path_matches_state": path_matches,
        "detected_installs": detected_installs,
    }


def _persist_garena_subdir(paths: ApiPaths, raw_subdir: str) -> str:
    try:
        clean = nc.validate_relative_subdir(raw_subdir, label="subdir")
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    if paths.env_file is None:
        raise ApiError(
            "ENV_FILE_DISABLED",
            "Cannot save NAS_GARENA_SUBDIR when NAS_ENV_FILE is disabled.",
        )
    nc.upsert_env_file(
        paths.env_file,
        {"NAS_GARENA_SUBDIR": clean},
        owner_user=paths.run_as_user or None,
    )
    return clean


def cmd_garena_status(paths: ApiPaths) -> dict[str, Any]:
    """Fetch live remote FC Online build info from Garena API and merge with cached NAS state."""
    cached_info = _collect_garena_cached_status(paths)
    state = dict(cached_info["state"]) if isinstance(cached_info.get("state"), dict) else None
    remote_payload: dict[str, Any] | None = None
    remote_error = ""

    try:
        client = gpipe.GPipeClient()
        remote = client.fetch_latest_build()
        remote_total_bytes = sum(int(d.size) for d in remote.depots)
        remote_payload = {
            "app_id": remote.app_id,
            "branch_id": remote.branch_id,
            "country": remote.country,
            "build_id": remote.build_id,
            "build_name": remote.build_name,
            "description": remote.description,
            "total_bytes": remote_total_bytes,
            "cdn_endpoints": [
                {"base_url": ep.base_url, "concurrency": ep.concurrency}
                for ep in remote.cdn_endpoints
            ],
            "lz4_backend": client.lz4_backend_name,
            "fetched_at_iso": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        if state is not None:
            prev_remote_id = state.get("remote_build_id")
            local_build_id = state.get("local_build_id")
            state["remote_build_id"] = remote.build_id
            state["remote_build_name"] = remote.build_name
            if not state.get("total_build_bytes"):
                state["total_build_bytes"] = remote_total_bytes
            if not state.get("installed"):
                state["status_label"] = "NOT INSTALLED"
                state["download_bytes"] = remote_total_bytes
                state["needs_action"] = True
            elif local_build_id is not None and int(local_build_id) != int(remote.build_id):
                state["status_label"] = "UPDATE AVAILABLE"
                state["needs_action"] = True
                if prev_remote_id != remote.build_id:
                    state["download_size_stale"] = True
    except Exception as exc:
        remote_error = str(exc)

    return {
        "ok": True,
        **cached_info,
        "state": state,
        "remote": remote_payload,
        "remote_error": remote_error,
    }


def cmd_garena_set_path(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("save Garena install folder path")
    clean = _persist_garena_subdir(paths, args.subdir)
    return {
        "ok": True,
        "subdir": clean,
        "env_file": str(paths.env_file),
        "message": f"Saved Garena FC Online folder path '{clean}' to {paths.env_file}.",
    }


def cmd_garena_scan(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("scan NAS master volume for Garena FC Online")
    raw_subdir = getattr(args, "subdir", None)
    if raw_subdir:
        try:
            subdir = nc.validate_relative_subdir(raw_subdir, label="subdir")
        except ValueError as exc:
            raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    else:
        subdir = nc.resolve_default_garena_subdir(env_file=paths.env_file)

    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    _maintenance_guard(paths, "scan NAS master volume for Garena FC Online")

    lock = nc.ExclusiveLock(paths.lock_file)
    if not lock.acquire():
        raise ApiError(
            "LOCK_BUSY",
            f"Updater lock {lock.active_path or paths.lock_file} is currently busy.",
            "Wait for the running operation to finish.",
        )

    try:
        vm_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
        if not nc.is_vm_quiescent_state(vm_state):
            raise ApiError(
                "MASTER_BUSY",
                f"VM '{paths.vm_name}' is in state '{vm_state}' (expected 'STOPPED' or not present).",
                "Stop tiny10 before scanning the master volume.",
            )

        clones = _configured_clones(paths)
        cfg = uag.OrchestratorConfig(
            repo_dir=paths.repo_dir,
            vg=paths.vg,
            master_lv=paths.master_lv,
            thinpool_lv=paths.thinpool_lv,
            clones=clones,
            mount_dir=paths.mount_dir,
            vm_name=paths.vm_name,
            run_as_user=paths.run_as_user,
            lock_file=paths.lock_file,
            log_dir=paths.log_dir,
            run_fstrim=False,
            storage_backend=paths.storage_backend,
        )
        silent_logger = _NullLogger(paths.log_dir)
        client = gpipe.GPipeClient()
        detected_installs: list[dict[str, Any]] = []

        try:
            with cs.MasterIscsiQuiesce(cfg, silent_logger):
                with uag.MasterVolumeMount(cfg, silent_logger, read_only=True) as mnt:
                    found_dirs = gpipe.detect_existing_fco_dirs(mnt, max_depth=3)
                    for cand in found_dirs:
                        try:
                            rel = cand.relative_to(mnt).as_posix()
                        except ValueError:
                            continue
                        if not rel or rel == ".":
                            continue
                        loc = client.inspect_local_install(cand)
                        detected_installs.append(
                            {
                                "subdir": rel,
                                "local_build_id": loc.local_build_id,
                                "local_build_name": loc.local_build_name,
                                "has_mojitodata": loc.has_mojitodata,
                                "is_installed": bool(loc.is_installed or loc.local_build_id is not None),
                            }
                        )

                    target_dir = uag._resolve_case_insensitive_relpath(mnt, subdir)
                    plan, _raw_depots = client.build_diff_plan(target_dir, deep_verify=False)
                    state = gpipe.build_state_dict(
                        plan,
                        subdir=subdir,
                        post_sync=False,
                        deep_verified=False,
                        detected_installs=detected_installs,
                        action="scan",
                    )
        except nc.SafetyAbortError as exc:
            raise ApiError("MASTER_BUSY", str(exc)) from exc
        except ApiError:
            raise
        except Exception as exc:
            raise ApiError("SCAN_FAILED", f"Failed to scan Garena FC Online on master volume: {exc}") from exc

        if getattr(args, "save_path", False) and paths.env_file is not None:
            _persist_garena_subdir(paths, subdir)

        gpipe.write_state_file(_garena_state_path(paths), state)
        remote_total_bytes = int(state.get("total_build_bytes") or 0)
        return {
            "ok": True,
            "subdir": subdir,
            "state": state,
            "detected_installs": detected_installs,
            "remote": {
                "app_id": state["app_id"],
                "branch_id": state["branch_id"],
                "country": state["country"],
                "build_id": state["remote_build_id"],
                "build_name": state["remote_build_name"],
                "total_bytes": remote_total_bytes,
                "fetched_at_iso": state["checked_at_iso"],
            },
            "message": f"Scanned '{subdir}': {state['status_label']}.",
        }
    finally:
        lock.release()


def cmd_garena_action(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    action = str(args.action).strip().lower()
    if action not in ("install", "update", "verify", "repair"):
        raise ApiError(
            "VALIDATION_ERROR",
            f"Unsupported Garena action: {action!r} (expected install, update, verify, or repair).",
            exit_code=2,
        )

    raw_subdir = getattr(args, "subdir", None)
    if raw_subdir:
        try:
            subdir = nc.validate_relative_subdir(raw_subdir, label="subdir")
        except ValueError as exc:
            raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    else:
        subdir = nc.resolve_default_garena_subdir(env_file=paths.env_file)

    if getattr(args, "save_path", False) and paths.env_file is not None:
        require_privileged(f"save Garena path and {action} FC Online")
        _persist_garena_subdir(paths, subdir)

    refresh_clones = bool(args.refresh_clones is True) and action != "verify"
    refresh_flag = "--refresh-clones" if refresh_clones else "--no-refresh-clones"
    extra = [
        "--garena-action",
        action,
        "--garena-subdir",
        subdir,
        refresh_flag,
    ]
    verb_map = {
        "install": "Installing",
        "update": "Updating",
        "verify": "Verifying",
        "repair": "Repairing",
    }
    verb = verb_map[action]
    return _launch_manage_games(
        paths,
        extra,
        f"NAS Game Manager (Garena FC Online: {action} {subdir})",
        {
            "action": f"garena-{action}",
            "garena_action": action,
            "subdir": subdir,
            "refresh_clones": refresh_clones,
        },
        action_label=f"{action} Garena FC Online",
        progress_seed={
            "action": f"garena-{action}",
            "target_type": "garena",
            "target_id": subdir,
            "target_name": "FC Online (Garena)",
            "message": f"{verb} FC Online in '{subdir}'...",
        },
    )


def cmd_install_hoyo(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    biz_list = validate_hoyo_biz_list(args.biz, single=False)
    biz_csv = ",".join(biz_list)
    audio_langs = validate_hoyo_audio(args.audio)
    regions = validate_hoyo_regions(args.regions)
    game_name = str(getattr(args, "name", "") or "").strip()
    refresh_flag = "--refresh-clones" if args.refresh_clones is True else "--no-refresh-clones"
    extra = [
        "--install-hoyo",
        biz_csv,
        "--audio",
        ",".join(audio_langs),
        "--hoyo-regions",
        ",".join(regions),
        refresh_flag,
    ]

    return _launch_manage_games(
        paths,
        extra,
        f"NAS Game Manager (Install HoYo {biz_csv})",
        {
            "action": "install-hoyo",
            "biz": biz_csv,
            "biz_list": list(biz_list),
            "audio": list(audio_langs),
            "regions": list(regions),
            "refresh_clones": bool(args.refresh_clones is True),
        },
        action_label="install HoYoPlay games",
        progress_seed={
            "action": "install-hoyo",
            "target_type": "hoyo",
            "target_id": biz_csv,
            "target_name": game_name or (biz_csv if len(biz_list) == 1 else f"{len(biz_list)} HoYoPlay games"),
            "message": f"Installing {game_name or biz_csv}...",
        },
    )


def cmd_uninstall_hoyo(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    biz_list = validate_hoyo_biz_list(args.biz, single=False)
    biz_csv = ",".join(biz_list)
    regions = validate_hoyo_regions(args.regions)
    game_name = str(getattr(args, "name", "") or "").strip()
    refresh_flag = "--refresh-clones" if args.refresh_clones is True else "--no-refresh-clones"
    extra = [
        "--uninstall-hoyo",
        biz_csv,
        "--hoyo-regions",
        ",".join(regions),
        refresh_flag,
    ]

    return _launch_manage_games(
        paths,
        extra,
        f"NAS Game Manager (Uninstall HoYo {biz_csv})",
        {
            "action": "uninstall-hoyo",
            "biz": biz_csv,
            "biz_list": list(biz_list),
            "regions": list(regions),
            "refresh_clones": bool(args.refresh_clones is True),
        },
        action_label="uninstall HoYoPlay game(s)",
        progress_seed={
            "action": "uninstall-hoyo",
            "target_type": "hoyo",
            "target_id": biz_csv,
            "target_name": game_name or (biz_csv if len(biz_list) == 1 else f"{len(biz_list)} HoYoPlay games"),
            "message": f"Removing {game_name or biz_csv}...",
        },
    )


def cmd_batch_games(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    raw_is = str(getattr(args, "install_steam", "") or "").strip()
    raw_us = str(getattr(args, "uninstall_steam", "") or "").strip()
    raw_ih = str(getattr(args, "install_hoyo", "") or "").strip()
    raw_uh = str(getattr(args, "uninstall_hoyo", "") or "").strip()

    install_steam = validate_steam_appids(raw_is, single=False) if raw_is else ()
    uninstall_steam = (
        validate_steam_appids(raw_us, single=False, forbid_shared_redist=True) if raw_us else ()
    )
    install_hoyo = validate_hoyo_biz_list(raw_ih, single=False) if raw_ih else ()
    uninstall_hoyo = validate_hoyo_biz_list(raw_uh, single=False) if raw_uh else ()

    if not (install_steam or uninstall_steam or install_hoyo or uninstall_hoyo):
        raise ApiError(
            "VALIDATION_ERROR",
            "Specify at least one batch operation (--install-steam, --uninstall-steam, --install-hoyo, or --uninstall-hoyo).",
            exit_code=2,
        )

    branch = validate_steam_branch(getattr(args, "branch", "public") or "public")
    language = validate_steam_language(getattr(args, "language", "") or "")
    audio_langs = validate_hoyo_audio(getattr(args, "audio", "ja-jp") or "ja-jp")
    regions = validate_hoyo_regions(getattr(args, "regions", "OSREL") or "OSREL")
    raw_beta_password = getattr(args, "beta_password", "") or ""
    if not raw_beta_password and getattr(args, "beta_password_stdin", False):
        raw_beta_password = sys.stdin.read(4096).rstrip("\r\n")
    beta_password = validate_steam_beta_password(raw_beta_password)
    label = str(getattr(args, "name", "") or "").strip()
    refresh_flag = "--refresh-clones" if args.refresh_clones is True else "--no-refresh-clones"

    extra: list[str] = [refresh_flag]
    target_parts: list[str] = []
    if uninstall_steam:
        csv_us = ",".join(uninstall_steam)
        extra.extend(["--uninstall-steam", csv_us])
        target_parts.append(f"steam:{csv_us}")
    if uninstall_hoyo:
        csv_uh = ",".join(uninstall_hoyo)
        extra.extend(["--uninstall-hoyo", csv_uh])
        target_parts.append(f"hoyo:{csv_uh}")
    if install_steam:
        csv_is = ",".join(install_steam)
        extra.extend(["--install-steam", csv_is, "--branch", branch])
        if args.validate:
            extra.append("--validate")
        if language:
            extra.extend(["--language", language])
        target_parts.append(f"steam:{csv_is}")
    if install_hoyo:
        csv_ih = ",".join(install_hoyo)
        extra.extend(["--install-hoyo", csv_ih, "--audio", ",".join(audio_langs)])
        target_parts.append(f"hoyo:{csv_ih}")
    if install_hoyo or uninstall_hoyo:
        extra.extend(["--hoyo-regions", ",".join(regions)])

    total_count = len(install_steam) + len(uninstall_steam) + len(install_hoyo) + len(uninstall_hoyo)
    display_name = label or f"Batch ({total_count} game{'s' if total_count == 1 else ''})"
    return _launch_manage_games(
        paths,
        extra,
        f"NAS Game Manager (Batch: {total_count} games)",
        {
            "action": "batch-manage",
            "install_steam": list(install_steam),
            "uninstall_steam": list(uninstall_steam),
            "install_hoyo": list(install_hoyo),
            "uninstall_hoyo": list(uninstall_hoyo),
            "branch": branch,
            "language": language,
            "validate": bool(args.validate),
            "audio": list(audio_langs),
            "regions": list(regions),
            "refresh_clones": bool(args.refresh_clones is True),
        },
        action_label="run batch game install/uninstall",
        beta_password=beta_password,
        progress_seed={
            "action": "batch-manage",
            "target_type": "batch",
            "target_id": ",".join(target_parts),
            "target_name": display_name,
            "message": f"Starting {display_name}...",
        },
    )


_CANCELABLE_PROCESS_MARKERS = (
    "update_all_games.py",
    "manage_games.py",
    "refresh_clones.py",
    "merge_clone_changes.py",
    "maintenance_mount.py",
    "update-fco.sh",
    "update-wine.sh",
    "wine_host_session.py",
    "fco_update_wine.py",
    "update_steam_library.py",
    "hoyo_nas_updater.py",
)


def _verify_cancel_target_pid(pid: int) -> None:
    """Verify a live PID read from a lock file is actually a NAS updater process."""
    if pid == os.getpid():
        raise ApiError("CANCEL_REFUSED", f"Refusing to signal current API process (PID {pid}).")
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    try:
        raw = cmdline_path.read_bytes()
    except FileNotFoundError:
        # Process already exited (or synthetic PID in unit tests where os.kill is mocked).
        return
    except OSError as exc:
        raise ApiError(
            "CANCEL_REFUSED",
            f"Unable to verify process identity for PID {pid} before signalling: {exc}",
        ) from exc
    cmdline_text = raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
    if not cmdline_text or not any(marker in cmdline_text for marker in _CANCELABLE_PROCESS_MARKERS):
        raise ApiError(
            "CANCEL_REFUSED",
            f"Refusing to send SIGTERM to PID {pid}: process does not match a known NAS updater/manager task.",
        )


def cmd_cancel_job(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    """Safely request cancellation of the active updater/manager systemd unit or lock PID."""
    require_privileged("cancel the current game installation or update job")

    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    lock_busy = nc.is_lock_busy(paths.lock_file)
    lock_pid = read_lock_pid(paths.lock_file) if lock_busy else None
    active = detect_active_job(units, lock_busy, lock_pid)

    if not active["running"]:
        return {
            "ok": True,
            "cancelled": False,
            "already_stopped": True,
            "unit": None,
            "message": "No active installation or update job is running.",
        }

    unit = active.get("unit")
    expected_unit = str(getattr(args, "unit", "") or "").strip()
    if expected_unit and unit and expected_unit != unit:
        raise ApiError(
            "UNIT_MISMATCH",
            f"Requested unit {expected_unit} is not the active job ({unit}).",
            exit_code=1,
        )

    prog_path = paths.resolved_progress_file()
    existing_prog = nc.read_progress_file(prog_path) or {}
    now = time.time()
    cancelling_payload = {
        **existing_prog,
        "unit": unit or existing_prog.get("unit") or "",
        "state": "cancelling",
        "stage": "cancelling",
        "message": "Cancelling job and unmounting cleanly...",
        "cancellable": False,
        "updated_at": now,
    }
    try:
        nc.write_progress_file(prog_path, cancelling_payload)
    except OSError:
        pass

    if unit:
        if unit not in ALL_STATUS_UNITS:
            raise ApiError("VALIDATION_ERROR", f"Unsupported unit for cancellation: {unit}", exit_code=2)
        _run_helper_command(
            ["systemctl", "stop", "--no-block", unit],
            env=nc.build_base_env({"PYTHONDONTWRITEBYTECODE": "1"}),
        )
        return {
            "ok": True,
            "cancelled": True,
            "already_stopped": False,
            "unit": unit,
            "method": "systemctl-stop",
            "message": f"Cancellation requested for {unit}; cleaning up & unmounting safely...",
        }

    pid = active.get("pid")
    if not isinstance(pid, int) or pid <= 1:
        raise ApiError(
            "CANCEL_UNAVAILABLE",
            "Active updater lock is held by an external process whose PID could not be determined.",
        )
    _verify_cancel_target_pid(pid)
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return {
            "ok": True,
            "cancelled": False,
            "already_stopped": True,
            "unit": None,
            "pid": pid,
            "message": f"Process {pid} already exited.",
        }
    except OSError as exc:
        raise ApiError("CANCEL_FAILED", f"Failed to signal PID {pid}: {exc}") from exc

    return {
        "ok": True,
        "cancelled": True,
        "already_stopped": False,
        "unit": None,
        "pid": pid,
        "method": "sigterm",
        "message": f"Sent SIGTERM to PID {pid}; cleaning up & unmounting safely...",
    }


def _build_install_queue_status(
    paths: ApiPaths, active_job: dict[str, Any]
) -> dict[str, Any]:
    queue_path = paths.resolved_queue_file()
    raw = nc.read_install_queue(queue_path)
    worker_state = str(raw.get("worker_state") or "idle")
    worker_active = bool(
        active_job.get("running")
        and active_job.get("unit") == MANAGER_MANUAL_UNIT
        and active_job.get("active_state") in {"active", "activating"}
        and worker_state in {"starting", "running"}
    )
    items: list[dict[str, Any]] = []
    pending_count = 0
    running_count = 0
    completed_count = 0
    failed_count = 0
    cancelled_count = 0
    for entry in raw.get("items") or []:
        item = dict(entry)
        st = str(item.get("status") or "pending")
        if st == "pending":
            pending_count += 1
            item["position"] = pending_count
        else:
            item["position"] = None
            if st == "running":
                running_count += 1
            elif st == "completed":
                completed_count += 1
            elif st == "failed":
                failed_count += 1
            elif st == "cancelled":
                cancelled_count += 1
        items.append(item)

    effective_state = worker_state if worker_active else "idle"
    return {
        "queue_path": str(queue_path),
        "worker_state": effective_state,
        "worker_active": worker_active,
        "worker_unit": MANAGER_MANUAL_UNIT if worker_active else "",
        "pending_count": pending_count,
        "running_count": running_count,
        "completed_count": completed_count,
        "failed_count": failed_count,
        "cancelled_count": cancelled_count,
        "total_count": len(items),
        "items": items,
    }


def _build_queue_item_from_args(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    kind = str(getattr(args, "kind", "") or "").strip().lower()
    raw_beta_password = getattr(args, "beta_password", "") or ""
    if not raw_beta_password and getattr(args, "beta_password_stdin", False):
        raw_beta_password = sys.stdin.read(4096).rstrip("\r\n")
    beta_password = validate_steam_beta_password(raw_beta_password)
    game_name = str(getattr(args, "name", "") or "").strip()
    refresh_clones = bool(args.refresh_clones is True)

    if kind == "install-steam":
        appids = validate_steam_appids(getattr(args, "appid", "") or "", single=False)
        branch = validate_steam_branch(getattr(args, "branch", "public") or "public")
        language = validate_steam_language(getattr(args, "language", "") or "")
        appids_csv = ",".join(appids)
        target_name = game_name or (
            f"Steam App {appids_csv}" if len(appids) == 1 else f"{len(appids)} Steam games"
        )
        return (
            {
                "kind": "install-steam",
                "target_type": "steam",
                "target_id": appids_csv,
                "target_name": target_name,
                "refresh_clones": refresh_clones,
                "params": {
                    "appids": list(appids),
                    "branch": branch,
                    "language": language,
                    "validate": bool(getattr(args, "validate", False)),
                    "has_beta_password": bool(beta_password),
                },
            },
            beta_password,
        )

    if kind == "uninstall-steam":
        appids = validate_steam_appids(
            getattr(args, "appid", "") or "", single=False, forbid_shared_redist=True
        )
        appids_csv = ",".join(appids)
        target_name = game_name or (
            f"Steam App {appids_csv}" if len(appids) == 1 else f"{len(appids)} Steam games"
        )
        return (
            {
                "kind": "uninstall-steam",
                "target_type": "steam",
                "target_id": appids_csv,
                "target_name": target_name,
                "refresh_clones": refresh_clones,
                "params": {"appids": list(appids)},
            },
            "",
        )

    if kind == "install-hoyo":
        biz_list = validate_hoyo_biz_list(getattr(args, "biz", "") or "", single=False)
        biz_csv = ",".join(biz_list)
        audio_langs = validate_hoyo_audio(getattr(args, "audio", "ja-jp") or "ja-jp")
        regions = validate_hoyo_regions(getattr(args, "regions", "OSREL") or "OSREL")
        target_name = game_name or (
            biz_csv if len(biz_list) == 1 else f"{len(biz_list)} HoYoPlay games"
        )
        return (
            {
                "kind": "install-hoyo",
                "target_type": "hoyo",
                "target_id": biz_csv,
                "target_name": target_name,
                "refresh_clones": refresh_clones,
                "params": {
                    "biz_list": list(biz_list),
                    "audio": list(audio_langs),
                    "regions": list(regions),
                },
            },
            "",
        )

    if kind == "uninstall-hoyo":
        biz_list = validate_hoyo_biz_list(getattr(args, "biz", "") or "", single=False)
        biz_csv = ",".join(biz_list)
        regions = validate_hoyo_regions(getattr(args, "regions", "OSREL") or "OSREL")
        target_name = game_name or (
            biz_csv if len(biz_list) == 1 else f"{len(biz_list)} HoYoPlay games"
        )
        return (
            {
                "kind": "uninstall-hoyo",
                "target_type": "hoyo",
                "target_id": biz_csv,
                "target_name": target_name,
                "refresh_clones": refresh_clones,
                "params": {
                    "biz_list": list(biz_list),
                    "regions": list(regions),
                },
            },
            "",
        )

    if kind == "batch-manage":
        raw_is = str(getattr(args, "install_steam", "") or "").strip()
        raw_us = str(getattr(args, "uninstall_steam", "") or "").strip()
        raw_ih = str(getattr(args, "install_hoyo", "") or "").strip()
        raw_uh = str(getattr(args, "uninstall_hoyo", "") or "").strip()
        install_steam = validate_steam_appids(raw_is, single=False) if raw_is else ()
        uninstall_steam = (
            validate_steam_appids(raw_us, single=False, forbid_shared_redist=True)
            if raw_us
            else ()
        )
        install_hoyo = validate_hoyo_biz_list(raw_ih, single=False) if raw_ih else ()
        uninstall_hoyo = validate_hoyo_biz_list(raw_uh, single=False) if raw_uh else ()
        if not (install_steam or uninstall_steam or install_hoyo or uninstall_hoyo):
            raise ApiError(
                "VALIDATION_ERROR",
                "Specify at least one batch operation (--install-steam, --uninstall-steam, --install-hoyo, or --uninstall-hoyo).",
                exit_code=2,
            )
        branch = validate_steam_branch(getattr(args, "branch", "public") or "public")
        language = validate_steam_language(getattr(args, "language", "") or "")
        audio_langs = validate_hoyo_audio(getattr(args, "audio", "ja-jp") or "ja-jp")
        regions = validate_hoyo_regions(getattr(args, "regions", "OSREL") or "OSREL")
        target_parts: list[str] = []
        if uninstall_steam:
            target_parts.append(f"steam:{','.join(uninstall_steam)}")
        if uninstall_hoyo:
            target_parts.append(f"hoyo:{','.join(uninstall_hoyo)}")
        if install_steam:
            target_parts.append(f"steam:{','.join(install_steam)}")
        if install_hoyo:
            target_parts.append(f"hoyo:{','.join(install_hoyo)}")
        total_count = (
            len(install_steam)
            + len(uninstall_steam)
            + len(install_hoyo)
            + len(uninstall_hoyo)
        )
        target_name = game_name or f"Batch ({total_count} game{'s' if total_count == 1 else ''})"
        return (
            {
                "kind": "batch-manage",
                "target_type": "batch",
                "target_id": ",".join(target_parts),
                "target_name": target_name,
                "refresh_clones": refresh_clones,
                "params": {
                    "install_steam": list(install_steam),
                    "uninstall_steam": list(uninstall_steam),
                    "install_hoyo": list(install_hoyo),
                    "uninstall_hoyo": list(uninstall_hoyo),
                    "branch": branch,
                    "language": language,
                    "validate": bool(getattr(args, "validate", False)),
                    "audio": list(audio_langs),
                    "regions": list(regions),
                    "has_beta_password": bool(beta_password),
                },
            },
            beta_password,
        )

    raise ApiError("VALIDATION_ERROR", f"Unsupported queue item kind: {kind!r}.", exit_code=2)


def _reset_starting_worker_token(queue_path: Path, launch_token: str) -> None:
    def _mut(data: dict[str, Any]) -> None:
        if (
            data.get("worker_state") == "starting"
            and data.get("worker_launch_token") == launch_token
        ):
            data["worker_state"] = "idle"
            data["worker_active"] = False
            data["worker_unit"] = ""
            data["worker_starting_at"] = None
            data["worker_launch_token"] = ""

    try:
        nc.update_install_queue(queue_path, _mut)
    except Exception:
        pass


def _launch_queue_worker_unit(
    paths: ApiPaths,
    seed_item: dict[str, Any],
    launch_token: str,
) -> None:
    if not shutil.which("systemd-run"):
        _reset_starting_worker_token(paths.resolved_queue_file(), launch_token)
        raise ApiError(
            "SYSTEMD_RUN_MISSING",
            "'systemd-run' command is not available on this host.",
        )

    manager = paths.repo_dir / "manage_games.py"
    if not manager.is_file():
        _reset_starting_worker_token(paths.resolved_queue_file(), launch_token)
        raise ApiError("SCRIPT_MISSING", f"Required script not found: {manager}")

    queue_path = paths.resolved_queue_file()
    nc.run_capture(["systemctl", "reset-failed", MANAGER_MANUAL_UNIT], timeout=10)
    unit_base = MANAGER_MANUAL_UNIT[:-8]
    clones = _configured_clones(paths)
    cmd = [
        "systemd-run",
        f"--unit={unit_base}",
        "--description=NAS Game Manager (Install Queue)",
        "--service-type=oneshot",
        "--no-block",
        f"--working-directory={paths.repo_dir}",
        "--setenv=PYTHONDONTWRITEBYTECODE=1",
        "--setenv=PYTHONUNBUFFERED=1",
        f"--setenv=PATH={nc.ENRICHED_PATH}",
        "--property=TimeoutStartSec=infinity",
        "--property=KillMode=mixed",
        "--property=StandardOutput=journal",
        "--property=StandardError=journal",
        paths.python_bin,
        str(manager),
        "--run-as",
        paths.run_as_user,
        "--lock-file",
        str(paths.lock_file),
        "--queue-file",
        str(queue_path),
        "--vg",
        paths.vg,
        "--master-lv",
        paths.master_lv,
        "--thinpool",
        paths.thinpool_lv,
        "--clones",
        ",".join(clones),
        "--vm-name",
        paths.vm_name,
        "--mount-dir",
        str(paths.mount_dir),
        "--process-queue",
    ]
    try:
        seed_name = str(seed_item.get("target_name") or seed_item.get("target_id") or "queue")
        _seed_initial_progress(
            paths,
            unit=MANAGER_MANUAL_UNIT,
            action=str(seed_item.get("kind") or "process-queue"),
            target_type=str(seed_item.get("target_type") or "queue"),
            target_id=str(seed_item.get("target_id") or ""),
            target_name=seed_name,
            message=f"Starting {seed_name}...",
        )
        _run_helper_command(cmd, env=nc.build_base_env({"PYTHONDONTWRITEBYTECODE": "1"}))
    except BaseException:
        _reset_starting_worker_token(queue_path, launch_token)
        raise


def _query_active_job(paths: ApiPaths) -> dict[str, Any]:
    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    lock_busy = nc.is_lock_busy(paths.lock_file)
    lock_pid = read_lock_pid(paths.lock_file) if lock_busy else None
    return detect_active_job(units, lock_busy, lock_pid)


def _is_pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def cmd_queue_add(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("queue game install/remove operations")
    _maintenance_guard(paths, "queue game install/remove operations")

    item_fields, beta_password = _build_queue_item_from_args(args)
    queue_path = paths.resolved_queue_file()

    active_job = _query_active_job(paths)
    existing_queue = nc.read_install_queue(queue_path)
    now_pre = time.time()
    exiting_at = existing_queue.get("worker_exiting_at")
    if (
        active_job["running"]
        and active_job.get("unit") == MANAGER_MANUAL_UNIT
        and active_job.get("active_state") in {"active", "activating", "deactivating"}
        and existing_queue.get("worker_state") == "idle"
        and isinstance(exiting_at, (int, float))
        and (now_pre - float(exiting_at)) < 15.0
    ):
        for _ in range(10):
            time.sleep(0.25)
            active_job = _query_active_job(paths)
            if not active_job["running"]:
                break

    item_id = nc.new_queue_item_id("q")
    if beta_password:
        nc.write_queue_item_secret(queue_path, item_id, beta_password)

    launch_token = ""
    try:
        def _mut(data: dict[str, Any]) -> dict[str, Any]:
            now = time.time()
            if not beta_password:
                for existing in data["items"]:
                    if (
                        existing.get("status") in {"pending", "running"}
                        and existing.get("kind") == item_fields["kind"]
                        and existing.get("target_type") == item_fields["target_type"]
                        and existing.get("target_id") == item_fields["target_id"]
                        and existing.get("params") == item_fields["params"]
                    ):
                        return {
                            "deduplicated": True,
                            "item": dict(existing),
                            "should_launch": False,
                            "waiting_for_unit": None,
                            "launch_token": "",
                        }

            new_item = {
                "id": item_id,
                "kind": item_fields["kind"],
                "target_type": item_fields["target_type"],
                "target_id": item_fields["target_id"],
                "target_name": item_fields["target_name"],
                "status": "pending",
                "created_at": now,
                "started_at": None,
                "finished_at": None,
                "exit_code": None,
                "error": None,
                "refresh_clones": item_fields["refresh_clones"],
                "params": item_fields["params"],
            }
            data["items"].append(new_item)

            worker_running_alive = (
                data.get("worker_state") == "running"
                and _is_pid_alive(data.get("worker_pid"))
            )
            recent_starting = (
                data.get("worker_state") == "starting"
                and isinstance(data.get("worker_starting_at"), (int, float))
                and (now - float(data["worker_starting_at"])) < 15.0
            )
            mgr_queue_active = (
                active_job["running"]
                and active_job.get("unit") == MANAGER_MANUAL_UNIT
                and active_job.get("active_state") in {"active", "activating"}
                and data.get("worker_state") in {"starting", "running"}
            ) or worker_running_alive
            if mgr_queue_active or recent_starting:
                return {
                    "deduplicated": False,
                    "item": dict(new_item),
                    "should_launch": False,
                    "waiting_for_unit": None,
                    "launch_token": "",
                }
            if active_job["running"]:
                return {
                    "deduplicated": False,
                    "item": dict(new_item),
                    "should_launch": False,
                    "waiting_for_unit": active_job.get("unit") or "external-lock",
                    "launch_token": "",
                }

            tok = nc.new_queue_item_id("tok")
            data["worker_state"] = "starting"
            data["worker_active"] = False
            data["worker_unit"] = MANAGER_MANUAL_UNIT
            data["worker_starting_at"] = now
            data["worker_exiting_at"] = None
            data["worker_launch_token"] = tok
            return {
                "deduplicated": False,
                "item": dict(new_item),
                "should_launch": True,
                "waiting_for_unit": None,
                "launch_token": tok,
            }

        _, outcome = nc.update_install_queue(queue_path, _mut)
    except BaseException:
        if beta_password:
            nc.delete_queue_item_secret(queue_path, item_id)
        raise

    if outcome["deduplicated"] and beta_password:
        nc.delete_queue_item_secret(queue_path, item_id)

    started = False
    launch_token = outcome["launch_token"]
    if outcome["should_launch"]:
        _launch_queue_worker_unit(paths, outcome["item"], launch_token)
        started = True
        active_job = {
            "running": True,
            "unit": MANAGER_MANUAL_UNIT,
            "kind": "manage",
            "active_state": "activating",
            "sub_state": "start",
        }

    queue_status = _build_install_queue_status(paths, active_job)
    item_out = next(
        (it for it in queue_status["items"] if it.get("id") == outcome["item"]["id"]),
        outcome["item"],
    )
    display_name = item_out.get("target_name") or item_out.get("target_id") or item_out.get("kind")
    waiting_for_unit = outcome["waiting_for_unit"]

    if outcome["deduplicated"]:
        pos = item_out.get("position")
        msg = (
            f"{display_name} is already running."
            if item_out.get("status") == "running"
            else (
                f"{display_name} is already queued (#{pos})."
                if pos
                else f"{display_name} is already in the queue."
            )
        )
    elif started:
        msg = f"Queued {display_name} and started installation."
    elif waiting_for_unit:
        msg = f"Queued {display_name}; waiting for {waiting_for_unit} to finish."
    else:
        pos = item_out.get("position")
        msg = (
            f"Added {display_name} to install queue (#{pos})."
            if pos
            else f"Added {display_name} to install queue."
        )

    return {
        "ok": True,
        "queued": True,
        "deduplicated": bool(outcome["deduplicated"]),
        "started": started,
        "unit": MANAGER_MANUAL_UNIT if (started or queue_status["worker_active"]) else None,
        "waiting_for_unit": waiting_for_unit,
        "item": item_out,
        "queue": queue_status,
        "message": msg,
    }


def cmd_queue_remove(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("remove a queued game operation")
    item_id = str(getattr(args, "id", "") or "").strip()
    if not item_id:
        raise ApiError("VALIDATION_ERROR", "Queue item --id is required.", exit_code=2)
    queue_path = paths.resolved_queue_file()

    def _mut(data: dict[str, Any]) -> dict[str, Any]:
        for idx, entry in enumerate(data["items"]):
            if entry.get("id") == item_id:
                if entry.get("status") == "running":
                    raise ApiError(
                        "QUEUE_ITEM_RUNNING",
                        "Cannot remove a currently running item; use Cancel Job instead.",
                        exit_code=1,
                    )
                return dict(data["items"].pop(idx))
        raise ApiError("NOT_FOUND", f"Queue item '{item_id}' was not found.", exit_code=1)

    _, removed = nc.update_install_queue(queue_path, _mut)
    nc.delete_queue_item_secret(queue_path, item_id)
    active_job = _query_active_job(paths)
    return {
        "ok": True,
        "removed": removed,
        "queue": _build_install_queue_status(paths, active_job),
        "message": f"Removed {removed.get('target_name') or item_id} from queue.",
    }


def cmd_queue_clear(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("clear game install queue items")
    scope = str(getattr(args, "scope", "finished") or "finished").strip().lower()
    if scope not in {"finished", "pending", "all"}:
        raise ApiError("VALIDATION_ERROR", f"Unsupported queue clear scope: {scope!r}.", exit_code=2)
    queue_path = paths.resolved_queue_file()
    terminal = {"completed", "failed", "cancelled"}

    def _mut(data: dict[str, Any]) -> list[str]:
        kept: list[dict[str, Any]] = []
        removed_ids: list[str] = []
        for entry in data["items"]:
            st = str(entry.get("status") or "")
            should_remove = (
                (scope == "finished" and st in terminal)
                or (scope == "pending" and st == "pending")
                or (scope == "all" and st != "running")
            )
            if should_remove:
                removed_ids.append(str(entry.get("id") or ""))
            else:
                kept.append(entry)
        data["items"] = kept
        return removed_ids

    _, removed_ids = nc.update_install_queue(queue_path, _mut)
    for rid in removed_ids:
        if rid:
            nc.delete_queue_item_secret(queue_path, rid)
    active_job = _query_active_job(paths)
    return {
        "ok": True,
        "removed_count": len(removed_ids),
        "scope": scope,
        "queue": _build_install_queue_status(paths, active_job),
        "message": f"Cleared {len(removed_ids)} queue item{'s' if len(removed_ids) == 1 else ''}.",
    }


def cmd_queue_start(paths: ApiPaths, _args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("start the game install queue")
    _maintenance_guard(paths, "start the game install queue")
    queue_path = paths.resolved_queue_file()
    active_job = _query_active_job(paths)

    def _mut(data: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        worker_running_alive = (
            data.get("worker_state") == "running"
            and _is_pid_alive(data.get("worker_pid"))
        )
        recent_starting = (
            data.get("worker_state") == "starting"
            and isinstance(data.get("worker_starting_at"), (int, float))
            and (now - float(data["worker_starting_at"])) < 15.0
        )
        mgr_queue_active = (
            active_job["running"]
            and active_job.get("unit") == MANAGER_MANUAL_UNIT
            and active_job.get("active_state") in {"active", "activating"}
            and data.get("worker_state") in {"starting", "running"}
        ) or worker_running_alive
        if mgr_queue_active or recent_starting:
            return {"status": "already_running", "seed": None, "token": ""}
        if active_job["running"]:
            unit = active_job.get("unit")
            msg = (
                f"Another task is already running ({unit})."
                if unit
                else "Updater lock is currently busy."
            )
            raise ApiError("LOCK_BUSY", msg, "Wait for the current operation to finish.")
        first_pending = next((it for it in data["items"] if it.get("status") == "pending"), None)
        if first_pending is None:
            return {"status": "empty", "seed": None, "token": ""}
        tok = nc.new_queue_item_id("tok")
        data["worker_state"] = "starting"
        data["worker_active"] = False
        data["worker_unit"] = MANAGER_MANUAL_UNIT
        data["worker_starting_at"] = now
        data["worker_exiting_at"] = None
        data["worker_launch_token"] = tok
        return {"status": "launch", "seed": dict(first_pending), "token": tok}

    _, outcome = nc.update_install_queue(queue_path, _mut)
    if outcome["status"] == "already_running":
        return {
            "ok": True,
            "started": False,
            "already_running": True,
            "unit": MANAGER_MANUAL_UNIT,
            "queue": _build_install_queue_status(paths, active_job),
            "message": "Install queue worker is already running.",
        }
    if outcome["status"] == "empty":
        return {
            "ok": True,
            "started": False,
            "already_running": False,
            "unit": None,
            "queue": _build_install_queue_status(paths, active_job),
            "message": "Install queue is empty.",
        }

    _launch_queue_worker_unit(paths, outcome["seed"], outcome["token"])
    active_job = {
        "running": True,
        "unit": MANAGER_MANUAL_UNIT,
        "kind": "manage",
        "active_state": "activating",
        "sub_state": "start",
    }
    return {
        "ok": True,
        "started": True,
        "already_running": False,
        "unit": MANAGER_MANUAL_UNIT,
        "queue": _build_install_queue_status(paths, active_job),
        "message": f"Started install queue ({outcome['seed'].get('target_name') or 'next item'}).",
    }


def cmd_maintenance_mount(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("mount or unmount a maintenance volume")
    try:
        enabled = nc.parse_bool_flag(args.enabled, name="enabled")
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc

    force = bool(getattr(args, "force", False))
    cfg = _maintenance_config(paths)
    try:
        target_lv, kind = mm.resolve_target(args.target, cfg)
    except mm.MaintenanceMountError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc

    resolved_target = mm.MASTER_TARGET if kind == mm.MASTER_TARGET else target_lv
    logger = _NullLogger(paths.log_dir)
    try:
        if enabled:
            result = mm.mount_target(args.target, cfg, logger)
        elif force:
            result = mm.unmount_target(args.target, cfg, logger, force=True)
        else:
            result = mm.unmount_target(args.target, cfg, logger)
    except mm.MaintenanceMountBusy as exc:
        raise ApiError(
            "LOCK_BUSY",
            str(exc),
            "Wait for the current operation to finish.",
        ) from exc
    except mm.MaintenanceUnmountBusy as exc:
        detail_parts: list[str] = []
        if exc.busy_processes:
            proc_summary = ", ".join(
                f"{p.get('comm') or 'pid'} (PID {p.get('pid')})"
                for p in exc.busy_processes[:8]
            )
            if len(exc.busy_processes) > 8:
                proc_summary += f", +{len(exc.busy_processes) - 8} more"
            detail_parts.append(f"Processes using mount point: {proc_summary}.")
        if not force:
            detail_parts.append(
                "Retry with Force Unmount to terminate processes holding the mount point busy."
            )
        else:
            detail_parts.append(
                "Check `lsof`, `fuser -vm`, and host logs to see what is still holding the volume open."
            )
        raise ApiError(
            "MAINTENANCE_UNMOUNT_FAILED",
            str(exc),
            " ".join(detail_parts),
            extra={
                "can_force_unmount": not force,
                "target": resolved_target,
                "kind": kind,
                "mount_dir": exc.mount_dir or str(mm.target_mount_dir(args.target, cfg)),
                "busy_processes": exc.busy_processes,
            },
        ) from exc
    except mm.MaintenanceMountError as exc:
        raise ApiError(
            "MAINTENANCE_MOUNT_FAILED",
            str(exc),
            "Check the host logs and `journalctl -u nas-game-updater-*` for details.",
        ) from exc

    try:
        mounts = mm.collect_status(cfg)
    except (OSError, subprocess.TimeoutExpired, mm.MaintenanceMountError):
        mounts = None
    return {
        "ok": True,
        "action": "mount" if enabled else "unmount",
        "forced": bool(force and not enabled),
        "target": resolved_target,
        "kind": kind,
        "mount": result,
        "mounts": mounts,
    }


def cmd_set_master_expose(paths: ApiPaths, expose_raw: str) -> dict[str, Any]:
    try:
        want_expose = nc.parse_bool_flag(expose_raw, name="expose")
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc

    require_privileged("change master LV iSCSI exposure")

    if mm.is_managed(mm.MASTER_TARGET, paths.vg, paths.maintenance_state_dir):
        raise ApiError(
            "MAINTENANCE_MOUNTED",
            "The master volume is currently maintenance-mounted on the host.",
            "Switch the master maintenance mount OFF before changing iSCSI exposure.",
        )

    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)

    lock = nc.ExclusiveLock(paths.lock_file)
    if not lock.acquire():
        raise ApiError(
            "LOCK_BUSY",
            f"Updater lock {lock.active_path or paths.lock_file} is currently busy.",
            "Wait for the running operation to finish.",
        )

    try:
        clones = _configured_clones(paths)
        cfg = cs.ServingConfig(
            vg=paths.vg,
            master_lv=paths.master_lv,
            clones=clones,
            mount_dir=paths.mount_dir,
            vm_name=paths.vm_name,
            run_as_user=paths.run_as_user,
            storage_backend=paths.storage_backend,
        )
        silent_logger = _NullLogger(paths.log_dir)
        try:
            if want_expose:
                res = cs.expose_master_lio(
                    cfg,
                    silent_logger,
                    backup_file=paths.master_lio_backup,
                )
            else:
                res = cs.unexpose_master_lio(
                    cfg,
                    silent_logger,
                    backup_file=paths.master_lio_backup,
                )
        except nc.SafetyAbortError as exc:
            raise ApiError("MASTER_BUSY", str(exc)) from exc
        except (RuntimeError, OSError, ValueError) as exc:
            raise ApiError("ISCSI_ERROR", str(exc)) from exc

        iscsi_status = _call_cs_with_backend(
            cs.get_master_iscsi_status,
            paths.vg,
            paths.master_lv,
            storage_backend=paths.storage_backend,
            backup_file=paths.master_lio_backup,
        )
        return {
            "ok": True,
            "exposed": bool(res.get("exposed", want_expose)),
            "changed": bool(res.get("changed", False)),
            "detail": str(res.get("detail") or ""),
            "iscsi": iscsi_status,
        }
    finally:
        lock.release()


def _classify_log_kind(filename: str) -> str:
    if filename.startswith(("update-", "vm-update-", "steam-update-", "hoyo-update-")):
        return "update"
    if filename.startswith("refresh-"):
        return "refresh"
    if filename.startswith("manage-"):
        return "manage"
    return "other"


def _resolve_safe_log_file(log_dir: Path, name: str) -> Path:
    if not name or "/" in name or "\\" in name or ".." in name or not name.endswith(".log"):
        raise ApiError(
            "VALIDATION_ERROR",
            f"Invalid log filename: {name!r}.",
            exit_code=2,
        )
    if not log_dir.is_dir():
        raise ApiError("NOT_FOUND", f"Log directory does not exist: {log_dir}")
    resolved_dir = log_dir.resolve()
    candidate = log_dir / name
    try:
        resolved_candidate = candidate.resolve(strict=True)
    except OSError as exc:
        raise ApiError("NOT_FOUND", f"Log file not found: {name}") from exc
    if resolved_candidate.parent != resolved_dir or not resolved_candidate.is_file():
        raise ApiError(
            "VALIDATION_ERROR",
            f"Log path resolves outside {log_dir}: {name!r}.",
            exit_code=2,
        )
    return resolved_candidate


def _list_log_dir_entries(
    log_dir: Path,
    *,
    include_kind: bool,
    ignore_errors: bool = False,
) -> list[dict[str, Any]]:
    if not log_dir.is_dir():
        return []

    resolved_dir = log_dir.resolve()
    rows: list[tuple[float, str, dict[str, Any]]] = []
    try:
        entries = list(log_dir.iterdir())
    except OSError as exc:
        if ignore_errors:
            return []
        raise ApiError("IO_ERROR", f"Cannot list log directory {log_dir}: {exc}") from exc

    for entry in entries:
        if entry.suffix != ".log":
            continue
        try:
            resolved = entry.resolve(strict=True)
            if resolved.parent != resolved_dir or not resolved.is_file():
                continue
            st = resolved.stat()
        except OSError:
            continue
        mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).astimezone().isoformat(
            timespec="seconds"
        )
        item: dict[str, Any] = {
            "name": entry.name,
            "size_bytes": st.st_size,
            "mtime_iso": mtime_iso,
            "mtime_epoch_ms": int(round(st.st_mtime * 1000.0)),
        }
        if include_kind:
            item["kind"] = _classify_log_kind(entry.name)
        rows.append((st.st_mtime, entry.name, item))

    rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in rows[:DEFAULT_LOG_LIST_LIMIT]]


def _merge_fco_log_lists(*log_lists: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for items in log_lists:
        for item in items:
            name = str(item.get("name", ""))
            if not name:
                continue
            prev = merged.get(name)
            if prev is None or int(item.get("mtime_epoch_ms", 0)) > int(
                prev.get("mtime_epoch_ms", 0)
            ):
                merged[name] = dict(item)
    rows = list(merged.values())
    rows.sort(
        key=lambda item: (int(item.get("mtime_epoch_ms", 0)), str(item.get("name", ""))),
        reverse=True,
    )
    return rows[:DEFAULT_LOG_LIST_LIMIT]


def _list_fco_logs(*fco_dirs: Path) -> list[dict[str, Any]]:
    if len(fco_dirs) == 1:
        return _list_log_dir_entries(fco_dirs[0], include_kind=False, ignore_errors=True)
    return _merge_fco_log_lists(
        *(
            _list_log_dir_entries(log_dir, include_kind=False, ignore_errors=True)
            for log_dir in fco_dirs
        )
    )


def _resolve_fco_wine_runtime_paths(paths: ApiPaths) -> tuple[Path, Path, Path]:
    """Resolve live Wine status log, session JSON, and live frame JPEG paths."""
    run_dir = Path("/run/nas-game-updater")

    def _pick(explicit: Path | None, env_key: str, run_name: str, tmp_name: str) -> Path:
        if explicit is not None:
            return explicit
        env_val = nc.resolve_env_value(env_key, "", env_file=paths.env_file)
        if env_val:
            return Path(env_val).expanduser()
        run_cand = run_dir / run_name
        tmp_cand = Path("/tmp") / tmp_name
        if not run_cand.exists() and tmp_cand.exists():
            return tmp_cand
        return run_cand

    status_log = _pick(
        paths.fco_wine_status_log,
        "FCO_WINE_STATUS_LOG",
        "fco_wine_status.log",
        "fco_wine_status.log",
    )
    session_file = _pick(
        paths.fco_wine_session_file,
        "FCO_WINE_SESSION_FILE",
        "fco_wine_session.json",
        "fco_wine_session.json",
    )
    live_frame = _pick(
        paths.fco_wine_live_frame,
        "FCO_WINE_LIVE_FRAME",
        "fco_live.jpg",
        "fco_wine_live.jpg",
    )
    return status_log, session_file, live_frame


def _resolve_fco_wine_prefix(paths: ApiPaths) -> Path:
    explicit = nc.resolve_env_value("FCO_WINE_PREFIX", "", env_file=paths.env_file)
    if explicit:
        return Path(explicit).expanduser()
    home_dir = ""
    if paths.run_as_user:
        try:
            _uid, _gid, home_dir = nc.lookup_user_info(paths.run_as_user)
        except KeyError:
            home_dir = ""
    base = Path(home_dir) if home_dir else Path.home()
    return base / ".local" / "share" / "nas-game-updater" / "fco-wine"


def _list_fco_recordings(recordings_dir: Path) -> list[dict[str, Any]]:
    if not recordings_dir.is_dir() or recordings_dir.is_symlink():
        return []
    resolved_dir = recordings_dir.resolve()
    rows: list[tuple[float, str, dict[str, Any]]] = []
    try:
        entries = list(recordings_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        if entry.suffix.lower() != ".mp4":
            continue
        try:
            if entry.is_symlink():
                continue
            resolved = entry.resolve(strict=True)
            if resolved.parent != resolved_dir or not resolved.is_file():
                continue
            st = resolved.stat()
        except OSError:
            continue
        mtime_iso = (
            datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
            .astimezone()
            .isoformat(timespec="seconds")
        )
        rows.append(
            (
                st.st_mtime,
                entry.name,
                {
                    "name": entry.name,
                    "size_bytes": st.st_size,
                    "mtime_iso": mtime_iso,
                    "mtime_epoch_ms": int(round(st.st_mtime * 1000.0)),
                },
            )
        )
    rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in rows[:30]]


def _collect_fco_status(
    paths: ApiPaths, *, wine_logs: Sequence[Mapping[str, Any]] | None = None
) -> dict[str, Any]:
    fco_backend = nc.resolve_default_fco_backend(env_file=paths.env_file)
    wine_runtime = nc.resolve_env_value("FCO_WINE_RUNTIME", "auto", env_file=paths.env_file)
    proton_dir = nc.resolve_env_value("FCO_PROTON_DIR", "", env_file=paths.env_file)
    region = nc.resolve_env_value("FCO_GARENA_REGION", "VN", env_file=paths.env_file)
    vnc_port_raw = nc.resolve_env_value("FCO_WINE_VNC_PORT", "5999", env_file=paths.env_file)
    novnc_port_raw = nc.resolve_env_value("FCO_WINE_NOVNC_PORT", "6080", env_file=paths.env_file)
    record_video_raw = nc.resolve_env_value("FCO_WINE_RECORD_VIDEO", "true", env_file=paths.env_file)
    try:
        record_video = nc.parse_bool_flag(record_video_raw, default=True, name="FCO_WINE_RECORD_VIDEO")
    except ValueError:
        record_video = True

    prefix_base = _resolve_fco_wine_prefix(paths)
    prefix_root = (
        prefix_base / "pfx"
        if (prefix_base / "pfx" / "drive_c").is_dir() and not (prefix_base / "drive_c").is_dir()
        else prefix_base
    )
    prefix_exists = (prefix_root / "drive_c").is_dir()
    garena_dir = prefix_root / "drive_c" / "Program Files (x86)" / "Garena" / "Garena"
    garena_exe = garena_dir / "Garena.exe"
    garena_installed = garena_exe.is_file() or any(
        p.is_file() and p.name.lower() == "garena.exe"
        for p in (list(garena_dir.glob("*")) if garena_dir.is_dir() else [])
    )
    gxx_matches = (
        sorted(garena_dir.glob("*/gxxupdate.exe"))
        if garena_dir.is_dir()
        else []
    )
    gxxupdate_exe = str(gxx_matches[-1]) if gxx_matches else ""
    pdata_dir = prefix_root / "drive_c" / "ProgramData" / "Garena"
    pdata_exists = False
    if pdata_dir.is_dir():
        try:
            with os.scandir(pdata_dir) as it:
                pdata_exists = any(True for _ in it)
        except OSError:
            pdata_exists = False

    search_path = nc.build_base_env().get("PATH", nc.ENRICHED_PATH)
    has_xvfb = bool(shutil.which("Xvfb", path=search_path))
    has_xdotool = bool(shutil.which("xdotool", path=search_path))
    has_tesseract = bool(shutil.which("tesseract", path=search_path))
    has_x11vnc = bool(shutil.which("x11vnc", path=search_path))
    has_ffmpeg = bool(shutil.which("ffmpeg", path=search_path))
    has_novnc = bool(
        shutil.which("websockify", path=search_path)
        and any(Path(d, "vnc.html").is_file() for d in ("/usr/share/novnc", "/usr/share/webapps/novnc"))
    )
    home_dir = ""
    if paths.run_as_user:
        try:
            _uid, _gid, home_dir = nc.lookup_user_info(paths.run_as_user)
        except KeyError:
            home_dir = ""
    run_home = Path(home_dir) if home_dir else Path.home()
    home_bin = run_home / ".local" / "bin" / "umu-run"
    has_umu = bool(
        shutil.which("umu-run", path=search_path)
        or Path("/usr/local/bin/umu-run").is_file()
        or home_bin.is_file()
    )
    has_wine = bool(
        shutil.which("wine", path=search_path) or shutil.which("wine64", path=search_path)
    )
    runtime_ready = (
        (wine_runtime == "umu" and has_umu)
        or (wine_runtime == "wine" and has_wine)
        or (wine_runtime == "auto" and (has_umu or has_wine))
    )
    deps_ready = bool(has_xvfb and has_xdotool and has_tesseract and runtime_ready)

    status_log, session_file, live_frame = _resolve_fco_wine_runtime_paths(paths)
    session: dict[str, Any] | None = None
    if not session_file.is_symlink() and session_file.is_file():
        try:
            raw_sess = json.loads(session_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw_sess, dict):
                sess = dict(raw_sess)
                if sess.get("active") and not _is_pid_alive(sess.get("pid")):
                    sess["active"] = False
                session = sess
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            session = None

    live_frame_exists = False
    live_frame_mtime_ms: int | None = None
    if not live_frame.is_symlink() and live_frame.is_file():
        try:
            st = live_frame.stat()
            live_frame_exists = st.st_size > 0
            live_frame_mtime_ms = int(round(st.st_mtime * 1000.0))
        except OSError:
            pass

    recordings = _list_fco_recordings(paths.repo_dir / "wine" / "recordings")
    if wine_logs is None:
        wine_logs = _list_fco_logs(paths.repo_dir / "wine")

    return {
        "backend": fco_backend,
        "wine": {
            "runtime": wine_runtime,
            "runtime_ready": runtime_ready,
            "deps_ready": deps_ready,
            "tools": {
                "xvfb": has_xvfb,
                "xdotool": has_xdotool,
                "tesseract": has_tesseract,
                "x11vnc": has_x11vnc,
                "novnc": has_novnc,
                "ffmpeg": has_ffmpeg,
                "umu": has_umu,
                "wine": has_wine,
            },
            "prefix": str(prefix_base),
            "prefix_exists": prefix_exists,
            "proton_dir": proton_dir,
            "region": region,
            "vnc_port": int(vnc_port_raw) if vnc_port_raw.isdigit() else 5999,
            "novnc_port": int(novnc_port_raw) if novnc_port_raw.isdigit() else 6080,
            "record_video": record_video,
            "garena_installed": garena_installed,
            "gxxupdate_exe": gxxupdate_exe,
            "gxxupdate_found": bool(gxxupdate_exe),
            "pdata_exists": pdata_exists,
            "session": session,
            "status_log": str(status_log),
            "status_log_exists": not status_log.is_symlink() and status_log.is_file(),
            "live_frame_path": str(live_frame),
            "live_frame_exists": live_frame_exists,
            "live_frame_mtime_ms": live_frame_mtime_ms,
            "recordings": recordings,
            "logs": list(wine_logs),
        },
    }


def discover_vm_games(
    paths: ApiPaths, fco_logs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    fco_backend = nc.resolve_default_fco_backend(env_file=paths.env_file)
    if fco_backend == "wine":
        wine_script = paths.repo_dir / "wine" / "fco_update_wine.py"
        return [
            {
                "id": "fco",
                "name": "FC Online",
                "launcher": "Garena (Wine / gxxupdate.exe)",
                "phase": "fco",
                "backend": "wine",
                "vm_name": "Wine (headless X11)",
                "script": str(wine_script),
                "script_exists": wine_script.is_file(),
                "description": (
                    "Runs Garena updater in Wine/Proton on Xvfb while master drive is mounted, "
                    "records video, and syncs ProgramData metadata."
                ),
                "last_log": fco_logs[0] if fco_logs else None,
            }
        ]
    fco_script = paths.repo_dir / "fco" / "update-fco.sh"
    return [
        {
            "id": "fco",
            "name": "FC Online",
            "launcher": "Garena (gxxupdate.exe)",
            "phase": "fco",
            "backend": "vm",
            "vm_name": paths.vm_name,
            "script": str(fco_script),
            "script_exists": fco_script.is_file(),
            "description": (
                "Boots Windows VM, runs Garena updater via COM1 serial logging, "
                "mirrors ProgramData to master drive, and shuts down cleanly."
            ),
            "last_log": fco_logs[0] if fco_logs else None,
        }
    ]


def _read_tail_lines(
    log_path: Path,
    tail: int,
    *,
    strip_null_cr: bool = False,
) -> tuple[list[str], bool]:
    tail_clamped = max(1, min(5000, int(tail)))
    truncated = False

    try:
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(log_path, os.O_RDONLY | nofollow)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(f"Refusing non-regular log path: {log_path.name}")
            size = st.st_size
            with os.fdopen(fd, "rb") as fp:
                fd = -1
                if size > DEFAULT_LOG_MAX_BYTES:
                    fp.seek(-DEFAULT_LOG_MAX_BYTES, os.SEEK_END)
                    raw_bytes = fp.read(DEFAULT_LOG_MAX_BYTES)
                    truncated = True
                    nl = raw_bytes.find(b"\n")
                    if nl != -1:
                        raw_bytes = raw_bytes[nl + 1 :]
                else:
                    raw_bytes = fp.read(DEFAULT_LOG_MAX_BYTES)
        finally:
            if fd >= 0:
                os.close(fd)
    except OSError as exc:
        raise ApiError("IO_ERROR", f"Cannot read log file {log_path.name}: {exc}") from exc

    if strip_null_cr:
        raw_bytes = raw_bytes.replace(b"\x00", b"").replace(b"\r", b"")

    text = raw_bytes.decode("utf-8", errors="replace")
    all_lines = text.splitlines()
    if len(all_lines) > tail_clamped:
        all_lines = all_lines[-tail_clamped:]
        truncated = True
    return all_lines, truncated


def cmd_list_logs(paths: ApiPaths) -> dict[str, Any]:
    files = _list_log_dir_entries(paths.log_dir, include_kind=True, ignore_errors=False)
    return {
        "ok": True,
        "log_dir": str(paths.log_dir),
        "files": files,
    }


def cmd_read_log(paths: ApiPaths, name: str, tail: int) -> dict[str, Any]:
    log_path = _resolve_safe_log_file(paths.log_dir, name)
    all_lines, truncated = _read_tail_lines(log_path, tail)

    return {
        "ok": True,
        "name": name,
        "lines": len(all_lines),
        "truncated": truncated,
        "content": "\n".join(all_lines),
    }


def cmd_vm_power(paths: ApiPaths, action: str) -> dict[str, Any]:
    if action not in ("start", "stop", "force-stop"):
        raise ApiError(
            "VALIDATION_ERROR",
            f"Unsupported VM power action {action!r}. Expected start, stop, or force-stop.",
            exit_code=2,
        )

    require_privileged(f"{action} Windows VM '{paths.vm_name}'")

    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)

    lock = nc.ExclusiveLock(paths.lock_file)
    if not lock.acquire():
        raise ApiError(
            "LOCK_BUSY",
            f"Updater lock {lock.active_path or paths.lock_file} is currently busy.",
            "Wait for the running operation to finish.",
        )

    try:
        current_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
        if current_state in nc.VM_ABSENT_STATES:
            raise ApiError(
                "VM_NOT_FOUND",
                f"Windows VM '{paths.vm_name}' is not available ({current_state}).",
                "Install Incus and configure the VM first, or leave Windows VM phases skipped until ready.",
            )
        if action == "start":
            if current_state == "RUNNING":
                return {
                    "ok": True,
                    "changed": False,
                    "action": action,
                    "vm_name": paths.vm_name,
                    "vm_state": "RUNNING",
                    "message": f"VM '{paths.vm_name}' is already running.",
                }
            if mm.is_managed(mm.MASTER_TARGET, paths.vg, paths.maintenance_state_dir):
                raise ApiError(
                    "MAINTENANCE_MOUNTED",
                    "The master volume is maintenance-mounted on the host.",
                    "Switch the master maintenance mount OFF before starting the VM.",
                )
            clones = _configured_clones(paths)
            serving_cfg = cs.ServingConfig(
                vg=paths.vg,
                master_lv=paths.master_lv,
                clones=clones,
                mount_dir=paths.mount_dir,
                vm_name=paths.vm_name,
                run_as_user=paths.run_as_user,
                storage_backend=paths.storage_backend,
            )
            try:
                cs.verify_master_quiescent(serving_cfg)
            except nc.SafetyAbortError as exc:
                raise ApiError("MASTER_BUSY", str(exc)) from exc
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ApiError(
                    "VM_ERROR",
                    f"Unable to verify master LV safety before starting VM '{paths.vm_name}': {exc}",
                ) from exc

            if wr.needs_recovery(paths.clone_state_dir):
                try:
                    wr.recover_swapped_links_if_needed(
                        serving_cfg,
                        _NullLogger(paths.log_dir),
                        base=paths.clone_state_dir,
                    )
                except Exception as exc:
                    raise ApiError(
                        "WINLINK_RECOVERY_FAILED",
                        f"Failed to restore stashed Windows junctions before starting VM '{paths.vm_name}': {exc}",
                    ) from exc

            try:
                aia.unload_llm_before_vm_start(base=paths.clone_state_dir)
            except Exception:
                pass
            if nc.is_zfs_backend(paths.storage_backend):
                try:
                    zb.shrink_arc_before_vm_start(env_file=paths.env_file)
                except Exception:
                    pass

            incus_args = ["incus", "start", paths.vm_name]
            timeout_sec = 60
        else:
            if current_state == "STOPPED":
                return {
                    "ok": True,
                    "changed": False,
                    "action": action,
                    "vm_name": paths.vm_name,
                    "vm_state": "STOPPED",
                    "message": f"VM '{paths.vm_name}' is already stopped.",
                }
            incus_args = (
                ["incus", "stop", "--force", paths.vm_name]
                if action == "force-stop"
                else ["incus", "stop", paths.vm_name]
            )
            timeout_sec = 60 if action == "force-stop" else 120

        cmd, env = nc.build_user_command(incus_args, run_as_user=paths.run_as_user)
        try:
            res = nc.run_capture(cmd, env=env, timeout=timeout_sec)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ApiError(
                "VM_ERROR",
                f"Failed to {action} VM '{paths.vm_name}': {exc}",
            ) from exc

        if res.returncode != 0:
            detail = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()
            raise ApiError(
                "VM_ERROR",
                f"Incus command {action!r} failed for VM '{paths.vm_name}': {detail}",
            )

        new_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
        if action in ("stop", "force-stop") and new_state == "STOPPED" and nc.is_zfs_backend(paths.storage_backend):
            try:
                zb.restore_arc_after_vm_stop(env_file=paths.env_file)
            except Exception:
                pass
        return {
            "ok": True,
            "changed": True,
            "action": action,
            "vm_name": paths.vm_name,
            "vm_state": new_state,
            "message": f"VM '{paths.vm_name}' {action} completed (state: {new_state}).",
        }
    finally:
        lock.release()


def cmd_read_vm_log(
    paths: ApiPaths, source: str, name: str | None, tail: int
) -> dict[str, Any]:
    if source not in ("serial", "wine", "file"):
        raise ApiError(
            "VALIDATION_ERROR",
            f"Unsupported VM log source {source!r}. Expected serial, wine, or file.",
            exit_code=2,
        )

    if source in ("serial", "wine"):
        if source == "wine":
            log_target, _sess, _frame = _resolve_fco_wine_runtime_paths(paths)
        else:
            log_target = paths.vm_status_log
        if log_target.is_symlink():
            raise ApiError(
                "VALIDATION_ERROR",
                f"Refusing symlinked status log path {log_target}.",
                exit_code=2,
            )
        if not log_target.is_file():
            return {
                "ok": True,
                "source": source,
                "name": str(log_target),
                "exists": False,
                "lines": 0,
                "truncated": False,
                "content": "",
            }
        all_lines, truncated = _read_tail_lines(
            log_target, tail, strip_null_cr=(source == "serial")
        )
        return {
            "ok": True,
            "source": source,
            "name": str(log_target),
            "exists": True,
            "lines": len(all_lines),
            "truncated": truncated,
            "content": "\n".join(all_lines),
        }

    cleaned_name = (name or "").strip()
    if not cleaned_name:
        raise ApiError(
            "VALIDATION_ERROR",
            "Parameter '--name' is required when reading a VM run log file.",
            exit_code=2,
        )
    log_path: Path | None = None
    last_not_found: ApiError | None = None
    for log_dir in (paths.repo_dir / "wine", paths.repo_dir / "fco"):
        try:
            log_path = _resolve_safe_log_file(log_dir, cleaned_name)
            break
        except ApiError as exc:
            if exc.code == "NOT_FOUND":
                last_not_found = exc
                continue
            raise
    if log_path is None:
        if last_not_found is not None:
            raise last_not_found
        raise ApiError("NOT_FOUND", f"Log file not found: {cleaned_name}")
    all_lines, truncated = _read_tail_lines(log_path, tail)
    return {
        "ok": True,
        "source": "file",
        "name": cleaned_name,
        "exists": True,
        "lines": len(all_lines),
        "truncated": truncated,
        "content": "\n".join(all_lines),
    }


def _resolve_safe_recording_file(recordings_dir: Path, name: str) -> Path:
    if not name or "/" in name or "\\" in name or ".." in name or not name.lower().endswith(".mp4"):
        raise ApiError("VALIDATION_ERROR", f"Invalid recording filename: {name!r}.", exit_code=2)
    if not recordings_dir.is_dir() or recordings_dir.is_symlink():
        raise ApiError("NOT_FOUND", f"Recordings directory does not exist: {recordings_dir}")
    resolved_dir = recordings_dir.resolve()
    candidate = recordings_dir / name
    if candidate.is_symlink():
        raise ApiError("VALIDATION_ERROR", f"Refusing symlinked recording: {name!r}.", exit_code=2)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise ApiError("NOT_FOUND", f"Recording not found: {name}") from exc
    if resolved.parent != resolved_dir or not resolved.is_file():
        raise ApiError("VALIDATION_ERROR", f"Recording path outside directory: {name!r}.", exit_code=2)
    return resolved


def cmd_set_legacy_vm_update(paths: ApiPaths, enabled_raw: str) -> dict[str, Any]:
    require_privileged("configure legacy Windows VM updating")
    if paths.env_file is None:
        raise ApiError("ENV_FILE_DISABLED", "Cannot save .env settings when NAS_ENV_FILE is disabled.")
    try:
        enabled = nc.parse_bool_flag(enabled_raw, name="enabled")
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    try:
        nc.upsert_env_file(
            paths.env_file,
            {"NAS_ALLOW_LEGACY_VM_UPDATE": "true" if enabled else "false"},
            owner_user=paths.run_as_user,
        )
    except (OSError, ValueError) as exc:
        raise ApiError("IO_ERROR", f"Failed to update {paths.env_file}: {exc}") from exc
    return {
        "ok": True,
        "allow_legacy_update": enabled,
        "message": (
            "Enabled legacy updating using Windows VM."
            if enabled
            else "Disabled legacy updating using Windows VM (maintenance & recovery mode only)."
        ),
    }


def cmd_fco_set_backend(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("configure FC Online updater backend")
    if paths.env_file is None:
        raise ApiError("ENV_FILE_DISABLED", "Cannot save .env settings when NAS_ENV_FILE is disabled.")

    backend = str(args.backend or "").strip().lower()
    if backend not in nc.SUPPORTED_FCO_BACKENDS:
        raise ApiError(
            "VALIDATION_ERROR",
            f"Unsupported FCO backend {backend!r}. Expected 'vm' or 'wine'.",
            exit_code=2,
        )

    updates: dict[str, str | None] = {"FCO_BACKEND": backend}
    if getattr(args, "runtime", None) is not None:
        rt = str(args.runtime).strip().lower()
        if rt not in ("auto", "umu", "wine"):
            raise ApiError("VALIDATION_ERROR", f"Unsupported Wine runtime {rt!r}.", exit_code=2)
        updates["FCO_WINE_RUNTIME"] = rt
    if getattr(args, "prefix", None) is not None:
        pfx = str(args.prefix).strip()
        if pfx and any(c in pfx for c in ("\n", "\r", "\x00", '"')):
            raise ApiError("VALIDATION_ERROR", "Invalid FCO_WINE_PREFIX value.", exit_code=2)
        updates["FCO_WINE_PREFIX"] = pfx or None
    if getattr(args, "proton_dir", None) is not None:
        pdir = str(args.proton_dir).strip()
        if pdir and any(c in pdir for c in ("\n", "\r", "\x00", '"')):
            raise ApiError("VALIDATION_ERROR", "Invalid FCO_PROTON_DIR value.", exit_code=2)
        updates["FCO_PROTON_DIR"] = pdir or None
    if getattr(args, "region", None) is not None:
        reg = str(args.region).strip().upper()
        if reg and not re.fullmatch(r"[A-Z0-9_-]{2,12}", reg):
            raise ApiError("VALIDATION_ERROR", f"Invalid Garena region {reg!r}.", exit_code=2)
        updates["FCO_GARENA_REGION"] = reg or "VN"
    if getattr(args, "record_video", None) is not None:
        try:
            rec = nc.parse_bool_flag(args.record_video, name="record-video")
        except ValueError as exc:
            raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
        updates["FCO_WINE_RECORD_VIDEO"] = "true" if rec else "false"
    if getattr(args, "vnc_port", None) is not None:
        vp = int(args.vnc_port)
        if vp != 0 and not (1024 <= vp <= 65535):
            raise ApiError("VALIDATION_ERROR", "VNC port must be 0 or 1024..65535.", exit_code=2)
        updates["FCO_WINE_VNC_PORT"] = str(vp)
    if getattr(args, "novnc_port", None) is not None:
        np = int(args.novnc_port)
        if np != 0 and not (1024 <= np <= 65535):
            raise ApiError("VALIDATION_ERROR", "noVNC port must be 0 or 1024..65535.", exit_code=2)
        updates["FCO_WINE_NOVNC_PORT"] = str(np)

    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)

    try:
        nc.upsert_env_file(paths.env_file, updates, owner_user=paths.run_as_user)
    except (OSError, ValueError) as exc:
        raise ApiError("IO_ERROR", f"Failed to update {paths.env_file}: {exc}") from exc

    service_updated = False
    vm_svc = paths.systemd_dir / TARGET_SERVICE_UNITS["vm"]
    sched_script = paths.repo_dir / "install_schedule.sh"
    if vm_svc.is_file() and sched_script.is_file():
        env = nc.build_base_env(
            {
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHON_BIN": paths.python_bin,
                "CONFIG_PATH": str(paths.schedule_config),
                "SYSTEMD_DIR": str(paths.systemd_dir),
                "RUN_AS_USER": paths.run_as_user,
                "FCO_BACKEND": backend,
            }
        )
        _run_helper_command(["bash", str(sched_script), "--targets", "vm"], env=env)
        service_updated = True

    return {
        "ok": True,
        "backend": backend,
        "service_updated": service_updated,
        "fco": _collect_fco_status(paths),
        "message": f"FC Online backend set to '{backend}'.",
    }


def _launch_fco_wine_host_session(
    paths: ApiPaths,
    *,
    mode: str,
    installer: str = "",
    vnc_port: int | None = None,
    novnc_port: int | None = None,
    record_setup: bool = False,
) -> dict[str, Any]:
    require_privileged(f"launch FC Online Wine {mode}")
    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    _maintenance_guard(paths, f"launch FC Online Wine {mode}")

    if not shutil.which("systemd-run"):
        raise ApiError("SYSTEMD_RUN_MISSING", "'systemd-run' command is not available on this host.")

    host_script = paths.repo_dir / "wine" / "wine_host_session.py"
    if not host_script.is_file():
        raise ApiError("SCRIPT_MISSING", f"Required script not found: {host_script}")

    if installer:
        if any(c in installer for c in ("\n", "\r", "\x00")):
            raise ApiError("VALIDATION_ERROR", "Invalid installer path.", exit_code=2)
        inst_path = Path(installer).expanduser()
        if not inst_path.is_file():
            raise ApiError("NOT_FOUND", f"Installer executable not found: {installer}")

    nc.run_capture(["systemctl", "reset-failed", UPDATER_MANUAL_UNIT], timeout=10)
    unit_base = UPDATER_MANUAL_UNIT[:-8]
    cmd = [
        "systemd-run",
        f"--unit={unit_base}",
        f"--description=NAS FC Online Wine {mode.capitalize()} (Cockpit)",
        "--service-type=oneshot",
        "--no-block",
        f"--working-directory={paths.repo_dir}",
        "--setenv=PYTHONDONTWRITEBYTECODE=1",
        f"--setenv=PATH={nc.ENRICHED_PATH}",
        "--property=TimeoutStartSec=infinity",
        "--property=TimeoutStopSec=45",
        "--property=KillMode=mixed",
        "--property=StandardOutput=journal",
        "--property=StandardError=journal",
        paths.python_bin,
        str(host_script),
        "--mode",
        mode,
        "--run-as",
        paths.run_as_user,
        "--lock-file",
        str(paths.lock_file),
        "--vg",
        paths.vg,
        "--master-lv",
        paths.master_lv,
        "--thinpool",
        paths.thinpool_lv,
        "--clones",
        ",".join(_configured_clones(paths)),
        "--vm-name",
        paths.vm_name,
        "--mount-dir",
        str(paths.mount_dir),
        "--storage-backend",
        paths.storage_backend,
    ]
    if installer:
        cmd.extend(["--installer", installer])
    if vnc_port is not None:
        cmd.extend(["--vnc-port", str(int(vnc_port))])
    if novnc_port is not None:
        cmd.extend(["--novnc-port", str(int(novnc_port))])
    if record_setup:
        cmd.append("--record-setup")

    action_name = f"fco-wine-{mode}"
    title = "FC Online Wine Setup" if mode == "setup" else "FC Online Metadata Import"
    msg = (
        "Starting interactive Garena Wine desktop..."
        if mode == "setup"
        else "Importing Garena metadata from E:\\_garena_pdata..."
    )
    _seed_initial_progress(
        paths,
        unit=UPDATER_MANUAL_UNIT,
        action=action_name,
        target_type="fco",
        target_id="fco",
        target_name=title,
        message=msg,
    )
    _run_helper_command(cmd, env=nc.build_base_env({"PYTHONDONTWRITEBYTECODE": "1"}))
    return {
        "ok": True,
        "unit": UPDATER_MANUAL_UNIT,
        "mode": mode,
        "message": f"Started {title} in {UPDATER_MANUAL_UNIT}.",
    }


def cmd_fco_wine_live_frame(paths: ApiPaths) -> dict[str, Any]:
    _log_p, _sess_p, frame_path = _resolve_fco_wine_runtime_paths(paths)
    if frame_path.is_symlink():
        raise ApiError("VALIDATION_ERROR", f"Refusing symlinked live frame path {frame_path}.", exit_code=2)
    if not frame_path.is_file():
        return {"ok": True, "exists": False, "mtime_epoch_ms": None, "mime": "image/jpeg", "data_base64": ""}
    max_bytes = 2 * 1024 * 1024
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(frame_path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return {"ok": True, "exists": False, "mtime_epoch_ms": None, "mime": "image/jpeg", "data_base64": ""}
            with os.fdopen(fd, "rb") as fp:
                fd = -1
                raw = fp.read(max_bytes + 1)
        finally:
            if fd >= 0:
                os.close(fd)
    except OSError as exc:
        raise ApiError("IO_ERROR", f"Failed to read live frame: {exc}") from exc

    if len(raw) > max_bytes or not raw:
        return {"ok": True, "exists": False, "mtime_epoch_ms": None, "mime": "image/jpeg", "data_base64": ""}
    return {
        "ok": True,
        "exists": True,
        "mtime_epoch_ms": int(round(st.st_mtime * 1000.0)),
        "size_bytes": len(raw),
        "mime": "image/jpeg",
        "data_base64": base64.b64encode(raw).decode("ascii"),
    }


def cmd_fco_wine_read_recording(
    paths: ApiPaths, name: str, offset: int, length: int
) -> dict[str, Any]:
    rec_path = _resolve_safe_recording_file(paths.repo_dir / "wine" / "recordings", name)
    off = max(0, int(offset))
    chunk_len = max(1, min(4 * 1024 * 1024, int(length)))
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(rec_path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ApiError("NOT_FOUND", f"Not a regular recording file: {name}")
            size_bytes = st.st_size
            with os.fdopen(fd, "rb") as fp:
                fd = -1
                if off < size_bytes:
                    fp.seek(off)
                    data = fp.read(chunk_len)
                else:
                    data = b""
        finally:
            if fd >= 0:
                os.close(fd)
    except OSError as exc:
        raise ApiError("IO_ERROR", f"Failed to read recording {name}: {exc}") from exc

    eof = (off + len(data)) >= size_bytes
    return {
        "ok": True,
        "name": name,
        "offset": off,
        "bytes_read": len(data),
        "size_bytes": size_bytes,
        "eof": eof,
        "data_base64": base64.b64encode(data).decode("ascii"),
    }


def cmd_fco_wine_delete_recording(paths: ApiPaths, name: str) -> dict[str, Any]:
    require_privileged("delete FC Online Wine recording")
    rec_path = _resolve_safe_recording_file(paths.repo_dir / "wine" / "recordings", name)
    try:
        rec_path.unlink()
    except OSError as exc:
        raise ApiError("IO_ERROR", f"Failed to delete recording {name}: {exc}") from exc
    return {
        "ok": True,
        "name": name,
        "recordings": _list_fco_recordings(paths.repo_dir / "wine" / "recordings"),
        "message": f"Deleted recording {name}.",
    }


def cmd_journal(unit: str, lines: int) -> dict[str, Any]:
    if unit not in ALLOWED_JOURNAL_UNITS:
        raise ApiError(
            "VALIDATION_ERROR",
            f"Unsupported unit {unit!r}. Allowed: {', '.join(ALLOWED_JOURNAL_UNITS)}.",
            exit_code=2,
        )
    lines_clamped = max(1, min(2000, int(lines)))
    if not shutil.which("journalctl"):
        raise ApiError("NOT_FOUND", "'journalctl' command not found on this host.")

    res = nc.run_capture(
        ["journalctl", "-u", unit, "-n", str(lines_clamped), "--no-pager", "-o", "short-iso"],
        timeout=20,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()
        raise ApiError("JOURNAL_FAILED", f"Failed to read journal for {unit}: {detail}")

    return {
        "ok": True,
        "unit": unit,
        "lines": lines_clamped,
        "content": res.stdout.rstrip("\r\n"),
    }


# ---------------------------------------------------------------------------
# Disk, Partition, LVM RAID, LVM Cache, Mount Points, Clones & IQN Management
# ---------------------------------------------------------------------------


def _wrap_storage_error(exc: Exception) -> ApiError:
    code = getattr(exc, "code", "STORAGE_ERROR")
    message = getattr(exc, "message", str(exc))
    detail = getattr(exc, "detail", "")
    exit_code = 2 if code == "VALIDATION_ERROR" else 1
    return ApiError(code, message, detail, exit_code=exit_code)


def _acquire_exclusive_lock_or_raise(paths: ApiPaths) -> nc.ExclusiveLock:
    lock = nc.ExclusiveLock(paths.lock_file)
    try:
        acquired = lock.acquire()
    except RuntimeError as exc:
        raise ApiError("LOCK_ERROR", str(exc)) from exc
    if not acquired:
        lock_pid = read_lock_pid(paths.lock_file)
        detail = f"Held by PID {lock_pid}." if lock_pid else "Wait for the current operation to finish."
        raise ApiError(
            "LOCK_BUSY",
            f"Updater lock {paths.lock_file} is currently busy.",
            detail,
        )
    return lock


def _acquire_storage_lock_or_raise(paths: ApiPaths) -> nc.ExclusiveLock:
    storage_lock_path = paths.resolved_storage_lock_file()
    lock = nc.ExclusiveLock(storage_lock_path)
    try:
        acquired = lock.acquire()
    except RuntimeError as exc:
        raise ApiError("LOCK_ERROR", str(exc)) from exc
    if not acquired:
        lock_pid = read_lock_pid(storage_lock_path)
        detail = f"Held by PID {lock_pid}." if lock_pid else "Wait for the current storage operation to finish."
        raise ApiError(
            "STORAGE_LOCK_BUSY",
            f"Another storage operation is already in progress ({storage_lock_path}).",
            detail,
        )
    return lock


def _configured_game_lvs(paths: ApiPaths) -> set[str]:
    return {x for x in (paths.master_lv, paths.thinpool_lv, *_configured_clones(paths)) if x}


def _resolved_staging_path(paths: ApiPaths) -> str:
    raw = nc.resolve_env_value("STEAM_DOWNLOAD_STAGING", "", env_file=paths.env_file).strip()
    return os.path.normpath(raw) if raw else ""


def _paths_overlap_or_ancestor(path_a: str, path_b: str) -> bool:
    clean_a = (path_a or "").strip()
    clean_b = (path_b or "").strip()
    if not clean_a or not clean_b:
        return False
    a = os.path.normpath(clean_a)
    b = os.path.normpath(clean_b)
    if a == b:
        return True
    if a != "/" and b.startswith(a + "/"):
        return True
    if b != "/" and a.startswith(b + "/"):
        return True
    return False


def _game_managed_mount_devices(paths: ApiPaths) -> set[str]:
    try:
        mounts = sm.parse_proc_mounts()
    except OSError:
        return set()
    master_mp = str(paths.mount_dir)
    staging_mp = _resolved_staging_path(paths)
    ids: set[str] = set()
    for m in mounts:
        mp = str(m.get("mountpoint") or "").strip()
        dev = str(m.get("device") or "").strip()
        if not mp or not dev.startswith("/dev/"):
            continue
        if _paths_overlap_or_ancestor(mp, master_mp) or (
            staging_mp and _paths_overlap_or_ancestor(mp, staging_mp)
        ):
            ids.update(nc.canonical_dev_identities(dev))
    return ids


def _configured_game_lv_identities(paths: ApiPaths) -> set[str]:
    ids: set[str] = set()
    if not paths.vg:
        return ids
    for lv in _configured_game_lvs(paths):
        ids.update(nc.clone_dev_identities(paths.vg, lv))
    return ids


def _device_touches_game_resources(paths: ApiPaths, device: str) -> bool:
    cleaned = (device or "").strip()
    if not cleaned:
        return False
    dev_ids = nc.canonical_dev_identities(cleaned)
    protected_ids = _configured_game_lv_identities(paths) | _game_managed_mount_devices(paths)
    return bool(dev_ids & protected_ids)


def _is_game_managed_mount_target(paths: ApiPaths, target_or_dev: str) -> bool:
    cleaned = (target_or_dev or "").strip()
    if not cleaned:
        return False
    if cleaned.startswith("/dev/"):
        return _device_touches_game_resources(paths, cleaned)
    if _paths_overlap_or_ancestor(cleaned, str(paths.mount_dir)):
        return True
    staging = _resolved_staging_path(paths)
    if staging and _paths_overlap_or_ancestor(cleaned, staging):
        return True
    norm_target = os.path.normpath(cleaned)
    try:
        mounts = sm.parse_proc_mounts()
    except OSError:
        mounts = []
    for m in mounts:
        mp = str(m.get("mountpoint") or "").strip()
        dev = str(m.get("device") or "").strip()
        if mp and os.path.normpath(mp) == norm_target and dev:
            if _device_touches_game_resources(paths, dev):
                return True
    return False


def _vg_touches_game_resources(paths: ApiPaths, vg_name: str) -> bool:
    vg_clean = (vg_name or "").strip()
    if not vg_clean:
        return False
    if vg_clean == paths.vg:
        return True
    mount_devs = _game_managed_mount_devices(paths)
    if not mount_devs:
        return False
    try:
        lvs = sm.query_lvs()
    except (sm.StorageError, OSError):
        return False
    for lv in lvs:
        if str(lv.get("vg_name") or "").strip() == vg_clean:
            lv_name = str(lv.get("lv_name") or "").strip()
            if lv_name and (nc.clone_dev_identities(vg_clean, lv_name) & mount_devs):
                return True
    return False


def _md_touches_game_resources(paths: ApiPaths, md_device: str, upper_vg: str = "") -> bool:
    if upper_vg and _vg_touches_game_resources(paths, upper_vg):
        return True
    if _device_touches_game_resources(paths, md_device):
        return True
    cleaned = (md_device or "").strip()
    if not cleaned:
        return False
    md_ids = nc.canonical_dev_identities(cleaned)
    try:
        pvs = sm.query_pvs()
    except (sm.StorageError, OSError):
        return False
    for pv in pvs:
        pv_name = str(pv.get("pv_name") or "").strip()
        if not pv_name or not (nc.canonical_dev_identities(pv_name) & md_ids):
            continue
        pv_vg = str(pv.get("vg_name") or "").strip()
        if pv_vg and _vg_touches_game_resources(paths, pv_vg):
            return True
    return False


@contextmanager
def _storage_mutation_locks(
    paths: ApiPaths,
    *,
    require_updater_lock: bool,
    units: dict[str, dict[str, Any]] | None = None,
) -> Iterator[None]:
    if not require_updater_lock:
        storage_lock = _acquire_storage_lock_or_raise(paths)
        try:
            yield
        finally:
            storage_lock.release()
        return

    eff_units = units if units is not None else query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, eff_units)
    updater_lock = _acquire_exclusive_lock_or_raise(paths)
    try:
        storage_lock = _acquire_storage_lock_or_raise(paths)
    except BaseException:
        updater_lock.release()
        raise
    try:
        yield
    finally:
        storage_lock.release()
        updater_lock.release()


def _sync_configured_clones_list(
    paths: ApiPaths,
    clones_tuple: tuple[str, ...],
) -> dict[str, Any]:
    """Persist updated clone list to `.env` (`NAS_CLONES`) and watcher config (`WATCH_CLONES`)."""
    csv_val = ",".join(clones_tuple)
    persisted_val = csv_val if csv_val else "none"
    restarted_watcher = False
    watcher_output = ""

    if paths.env_file is not None:
        nc.upsert_env_file(
            paths.env_file,
            {"NAS_CLONES": persisted_val},
            default_mode=0o600,
            owner_user=paths.run_as_user,
        )

    script = paths.repo_dir / "install_watcher.sh"
    if (
        script.is_file()
        and (
            paths.watcher_config.is_file()
            or (paths.systemd_dir / WATCHER_SERVICE_UNIT).is_file()
            or paths.env_file is None
        )
    ):
        env = nc.build_base_env(
            {
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHON_BIN": paths.python_bin,
                "CONFIG_PATH": str(paths.watcher_config),
                "SERVICE_PATH": str(paths.systemd_dir / WATCHER_SERVICE_UNIT),
                "RUN_AS_USER": paths.run_as_user,
            }
        )
        watcher_output = _run_helper_command(
            ["bash", str(script), "--config-only", "--clones", persisted_val],
            env=env,
        )
        restarted_watcher = f"Restarted {WATCHER_SERVICE_UNIT}" in watcher_output

    return {
        "clones": list(clones_tuple),
        "clones_csv": csv_val,
        "watcher_restarted": restarted_watcher,
        "watcher_output": watcher_output,
    }


def cmd_storage_status(
    paths: ApiPaths,
    *,
    include_health: bool = False,
    force_smart: bool = False,
    health_ttl_sec: int | None = None,
) -> dict[str, Any]:
    try:
        inv = sm.collect_storage_inventory(
            env_file=paths.env_file,
            watcher_config=paths.watcher_config,
        )
    except sm.StorageError as exc:
        raise _wrap_storage_error(exc) from exc

    # Include suggested next clone name and IQN to streamline the Add Clone dialog
    cur_clones = _configured_clones(paths)
    existing_targets: list[str] = []
    try:
        statuses = cs.get_clone_serving_statuses(
            paths.vg, cur_clones, backend=paths.storage_backend
        )
        for st in statuses.values():
            existing_targets.extend(st.targets)
    except Exception:
        pass
    if not existing_targets:
        try:
            m_st = _call_cs_with_backend(
                cs.get_master_iscsi_status,
                paths.vg,
                paths.master_lv,
                storage_backend=paths.storage_backend,
                backup_file=paths.master_lio_backup,
            )
            existing_targets.extend(m_st.get("targets") or m_st.get("saved_targets") or [])
        except Exception:
            pass

    next_idx = len(cur_clones) + 1
    while f"lv_game_pc{next_idx}" in cur_clones:
        next_idx += 1
    suggested_clone_lv = f"lv_game_pc{next_idx}"

    if nc.is_zfs_backend(paths.storage_backend):
        zfs_zvols = (inv.get("zfs") or {}).get("zvols") or []
        zfs_names = {str(z.get("name") or "") for z in zfs_zvols}
        existing_vg_lv_names = {
            c
            for c in cur_clones
            if paths.zfs_pool and zb.zvol_dataset_name(paths.vg, c) in zfs_names
        }
    else:
        existing_vg_lv_names = {
            str(lv.get("lv_name") or "")
            for lv in (inv.get("lvs") or [])
            if lv.get("vg_name") == paths.vg
        }
    unprovisioned_clones = [c for c in cur_clones if c not in existing_vg_lv_names]

    out: dict[str, Any] = {
        "ok": True,
        **inv,
        "clone_defaults": {
            "suggested_clone_lv": suggested_clone_lv,
            "suggested_backstore": cs.suggest_backstore_name(suggested_clone_lv),
            "suggested_iqn": cs.suggest_clone_iqn(suggested_clone_lv, existing_targets),
            "unprovisioned_clones": unprovisioned_clones,
        },
        "master_defaults": {
            "vg": paths.vg,
            "master_lv": paths.master_lv,
            "suggested_backstore": cs.suggest_backstore_name(paths.master_lv),
            "suggested_iqn": cs.suggest_clone_iqn(paths.master_lv, existing_targets),
        },
        "setup_mode": _read_setup_mode_state(paths),
    }
    if include_health:
        try:
            ttl_sec = max(
                60,
                int(health_ttl_sec or sm.DEFAULT_SMART_CACHE_TTL_SEC),
            )
            out["health"] = {
                "ok": True,
                **sm.collect_storage_health(
                    inv,
                    cache_file=paths.smart_cache_file,
                    ttl_sec=ttl_sec,
                    force_smart=force_smart,
                ),
            }
        except sm.StorageError as exc:
            out["health_error"] = str(exc)
    return out


def cmd_storage_health(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    """Return RAID health (MD + LVM) and 30-min/boot-cached SMART disk health."""
    try:
        inv = sm.collect_storage_inventory(
            env_file=paths.env_file,
            watcher_config=paths.watcher_config,
        )
        ttl_sec = max(60, int(getattr(args, "ttl_sec", sm.DEFAULT_SMART_CACHE_TTL_SEC) or sm.DEFAULT_SMART_CACHE_TTL_SEC))
        health = sm.collect_storage_health(
            inv,
            cache_file=paths.smart_cache_file,
            ttl_sec=ttl_sec,
            force_smart=bool(getattr(args, "force", False)),
        )
    except sm.StorageError as exc:
        raise _wrap_storage_error(exc) from exc
    return {
        "ok": True,
        **health,
    }


def _build_disk_activity_payload(
    vg_disks: list[dict[str, Any]],
    available_vgs: list[str],
    vg_filter: str,
    prev_stats: dict[str, dict[str, int]],
    curr_stats: dict[str, dict[str, int]],
    elapsed_sec: float,
) -> dict[str, Any]:
    rates = sm.compute_disk_io_rates(prev_stats, curr_stats, elapsed_sec)
    rows: list[dict[str, Any]] = []
    tot_r_bps = 0.0
    tot_w_bps = 0.0
    tot_r_iops = 0.0
    tot_w_iops = 0.0
    for item in vg_disks:
        stat_k = item["stat_kname"]
        disk_k = item["disk_kname"]
        r = rates.get(stat_k) or rates.get(disk_k) or {
            "read_bytes_per_sec": 0.0,
            "write_bytes_per_sec": 0.0,
            "read_iops": 0.0,
            "write_iops": 0.0,
            "total_iops": 0.0,
            "util_percent": 0.0,
            "queue_depth": 0,
        }
        tot_r_bps += float(r["read_bytes_per_sec"])
        tot_w_bps += float(r["write_bytes_per_sec"])
        tot_r_iops += float(r["read_iops"])
        tot_w_iops += float(r["write_iops"])
        rows.append({**item, **r})
    return {
        "ok": True,
        "timestamp": time.time(),
        "interval_sec": round(elapsed_sec, 3),
        "vg_filter": vg_filter,
        "vgs": available_vgs,
        "disks": rows,
        "totals": {
            "read_bytes_per_sec": round(tot_r_bps, 1),
            "write_bytes_per_sec": round(tot_w_bps, 1),
            "read_iops": round(tot_r_iops, 1),
            "write_iops": round(tot_w_iops, 1),
            "total_iops": round(tot_r_iops + tot_w_iops, 1),
        },
    }


def cmd_storage_disk_activity(
    paths: ApiPaths,
    args: argparse.Namespace,
) -> dict[str, Any] | None:
    """Sample or stream real-time read/write throughput & IOPS for VG backing disks."""
    try:
        inv = sm.collect_storage_inventory(
            env_file=paths.env_file,
            watcher_config=paths.watcher_config,
        )
    except sm.StorageError as exc:
        raise _wrap_storage_error(exc) from exc

    vg_filter = str(getattr(args, "vg", "") or "").strip()
    zfs_pools = list((inv.get("zfs") or {}).get("pools") or [])
    available_vgs = sorted(
        {str(v.get("vg_name") or "").strip() for v in (inv.get("vgs") or []) if str(v.get("vg_name") or "").strip()}
        | {f"zfs:{str(p.get('name') or '').strip()}" for p in zfs_pools if str(p.get("name") or "").strip()}
    )
    vg_disks = sm.resolve_vg_backing_disks(
        inv.get("vgs") or [],
        inv.get("pvs") or [],
        inv.get("md_arrays") or [],
        inv.get("disks") or [],
        vg_filter=vg_filter or None,
        zfs_pools=zfs_pools,
    )
    # Release full storage inventory before entering the persistent stream loop
    del inv

    interval = float(getattr(args, "interval", 1.0) or 1.0)
    interval = max(0.25, min(10.0, interval))
    stream_mode = bool(getattr(args, "stream", False))
    count = int(getattr(args, "count", 0 if stream_mode else 1) or 0)

    prev_stats = sm.parse_proc_diskstats()
    prev_t = time.monotonic()

    if not stream_mode:
        time.sleep(interval)
        curr_stats = sm.parse_proc_diskstats()
        curr_t = time.monotonic()
        return _build_disk_activity_payload(
            vg_disks, available_vgs, vg_filter, prev_stats, curr_stats, curr_t - prev_t
        )

    # Streaming NDJSON mode: emit an immediate baseline row, then sample every `interval` sec
    emitted = 0
    try:
        init_payload = _build_disk_activity_payload(
            vg_disks, available_vgs, vg_filter, prev_stats, prev_stats, interval
        )
        print(json.dumps(init_payload, separators=(",", ":")), flush=True)
        while count == 0 or emitted < count:
            time.sleep(interval)
            curr_stats = sm.parse_proc_diskstats()
            curr_t = time.monotonic()
            payload = _build_disk_activity_payload(
                vg_disks, available_vgs, vg_filter, prev_stats, curr_stats, curr_t - prev_t
            )
            print(json.dumps(payload, separators=(",", ":")), flush=True)
            prev_stats = curr_stats
            prev_t = curr_t
            emitted += 1
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    return None


def _clone_activity_cache_provider(paths: ApiPaths) -> Any:
    if nc.is_zfs_backend(paths.storage_backend):
        return lambda: iotel.collect_zfs_arc_snapshot()
    return lambda: iotel.collect_lvm_cache_snapshot(
        vg=paths.vg,
        preferred_lvs=(paths.thinpool_lv, paths.master_lv),
    )


def cmd_clone_activity(
    paths: ApiPaths,
    args: argparse.Namespace,
) -> dict[str, Any] | None:
    """
    Read-only per-clone / all-client I/O, latency, shared cache hit/miss, and
    advisory suggestions stream. Uses only /proc/diskstats + existing cache
    counters; never requires elevation.
    """
    raw_clone = str(getattr(args, "clone", "") or "").strip()
    if raw_clone:
        clones = validate_clone_names(raw_clone)
    else:
        clones = _configured_clones(paths)
    interval = float(getattr(args, "interval", 1.0) or 1.0)
    interval = max(0.25, min(10.0, interval))
    backend = paths.storage_backend
    raw_cache_int = getattr(args, "cache_interval", None)
    if raw_cache_int is None:
        cache_interval = 1.0 if nc.is_zfs_backend(backend) else iotel.DEFAULT_CACHE_INTERVAL_SEC
    else:
        cache_interval = max(0.25, min(60.0, float(raw_cache_int)))
    stream_mode = bool(getattr(args, "stream", False))
    count = int(getattr(args, "count", 0 if stream_mode else 1) or 0)

    monitor = iotel.CloneActivityMonitor(
        vg=paths.vg,
        clones=clones,
        backend=backend,
        cache_provider=_clone_activity_cache_provider(paths),
        cache_interval_sec=cache_interval,
    )

    if not stream_mode:
        monitor.sample()  # baseline snapshot
        time.sleep(interval)
        return monitor.sample()

    emitted = 0
    try:
        # Immediate baseline row (zero rates) so the UI connects instantly.
        print(json.dumps(monitor.sample(), separators=(",", ":")), flush=True)
        while count == 0 or emitted < count:
            time.sleep(interval)
            print(json.dumps(monitor.sample(), separators=(",", ":")), flush=True)
            emitted += 1
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    return None


def cmd_save_storage_paths(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    require_privileged("save storage paths and mount points")
    if paths.env_file is None:
        raise ApiError(
            "ENV_FILE_DISABLED",
            "Cannot save .env settings when NAS_ENV_FILE is disabled.",
        )

    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    _maintenance_guard(paths, "modify configured storage paths or mount points")

    with _storage_mutation_locks(paths, require_updater_lock=True, units=units):
        try:
            res = sm.save_storage_paths_config(
                paths.env_file,
                storage_backend=getattr(args, "storage_backend", None),
                zfs_pool=getattr(args, "zfs_pool", None),
                zfs_parent_dataset=getattr(args, "zfs_parent_dataset", None),
                zfs_max_pool_pct=getattr(args, "zfs_max_pool_pct", None),
                zfs_snap_keep=getattr(args, "zfs_snap_keep", None),
                zfs_arc_daytime_mb=getattr(args, "zfs_arc_daytime_mb", None),
                zfs_arc_vm_mb=getattr(args, "zfs_arc_vm_mb", None),
                vg=args.vg,
                master_lv=args.master_lv,
                thinpool_lv=args.thinpool_lv,
                mount_dir=args.mount_dir,
                steam_download_staging=args.steam_download_staging,
                maintenance_mount_root=args.maintenance_mount_root,
                hoyo_subdir=args.hoyo_subdir,
                steam_subdir=args.steam_subdir,
                vm_name=args.vm_name,
                owner_user=paths.run_as_user,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc

    # Restart active disconnect watcher if core storage/VM identifiers changed
    watcher_restarted = False
    lvm_keys = {
        "NAS_STORAGE_BACKEND",
        "NAS_ZFS_POOL",
        "NAS_ZFS_PARENT_DATASET",
        "NAS_ZFS_SNAP_KEEP",
        "NAS_VG",
        "NAS_MASTER_LV",
        "NAS_THINPOOL_LV",
        "NAS_VM_NAME",
    }
    if (
        lvm_keys.intersection(res["updated_keys"])
        and units.get(WATCHER_SERVICE_UNIT, {}).get("running")
        and shutil.which("systemctl")
    ):
        r = nc.run_capture(["systemctl", "restart", WATCHER_SERVICE_UNIT], timeout=30)
        watcher_restarted = r.returncode == 0

    return {
        "ok": True,
        **res,
        "watcher_restarted": watcher_restarted,
        "message": f"Saved storage paths ({', '.join(res['updated_keys'])}) to {paths.env_file}.",
    }


def cmd_storage_partition_format(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged("partition or format a storage device")

    cluster_size = getattr(args, "ntfs_cluster_size", None)
    if dry_run:
        try:
            res = sm.partition_and_format_device(
                args.device,
                scheme=args.scheme,
                label=args.label,
                ntfs_cluster_size=cluster_size,
                init_game_dirs=bool(args.init_game_dirs),
                run_as_user=paths.run_as_user,
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    touches_game = _device_touches_game_resources(paths, args.device) or args.device.startswith("/dev/zvol/")
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        dev_ids = nc.canonical_dev_identities(args.device)
        master_ids = nc.clone_dev_identities(paths.vg, paths.master_lv)
        if dev_ids & master_ids:
            _maintenance_guard(paths, "format master volume")
            vm_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
            if not nc.is_vm_quiescent_state(vm_state):
                raise ApiError(
                    "VM_RUNNING",
                    f"Stop VM '{paths.vm_name}' (currently {vm_state}) before formatting {paths.vg}/{paths.master_lv}.",
                )
        try:
            res = sm.partition_and_format_device(
                args.device,
                scheme=args.scheme,
                label=args.label,
                ntfs_cluster_size=cluster_size,
                init_game_dirs=bool(args.init_game_dirs),
                run_as_user=paths.run_as_user,
                dry_run=False,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc

    return {"ok": True, **res}


def cmd_storage_vg(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"{args.action} an LVM Volume Group")
    devices = [d.strip() for d in (args.devices or "").split(",") if d.strip()]

    if dry_run:
        try:
            res = sm.manage_volume_group(
                args.vg,
                devices,
                action=args.action,
                wipe_signatures=bool(args.wipe_signatures),
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    touches_game = any(_device_touches_game_resources(paths, d) for d in devices)
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        try:
            res = sm.manage_volume_group(
                args.vg,
                devices,
                action=args.action,
                wipe_signatures=bool(args.wipe_signatures),
                dry_run=False,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc

    return {"ok": True, **res}


def cmd_storage_lv_create(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged("create an LVM Logical Volume")
    pv_devices = [p.strip() for p in (args.pvs or "").split(",") if p.strip()]

    if dry_run:
        try:
            res = sm.create_lvm_volume(
                args.vg,
                args.lv,
                kind=args.kind,
                size=args.size,
                raid_type=args.raid_type,
                thinpool_lv=args.thinpool,
                meta_size=args.meta_size,
                stripes=args.stripes,
                stripe_size_kb=args.stripe_size_kb,
                mirrors=getattr(args, "mirrors", None),
                pv_devices=pv_devices,
                filesystem=args.filesystem,
                fs_label=args.fs_label,
                init_game_dirs=bool(args.init_game_dirs),
                run_as_user=paths.run_as_user,
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    vg_name = args.vg.strip()
    lv_name = args.lv.strip()
    touches_game = (
        vg_name == paths.vg and lv_name in _configured_game_lvs(paths)
    ) or any(_device_touches_game_resources(paths, d) for d in pv_devices)
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        try:
            res = sm.create_lvm_volume(
                args.vg,
                args.lv,
                kind=args.kind,
                size=args.size,
                raid_type=args.raid_type,
                thinpool_lv=args.thinpool,
                meta_size=args.meta_size,
                stripes=args.stripes,
                stripe_size_kb=args.stripe_size_kb,
                mirrors=getattr(args, "mirrors", None),
                pv_devices=pv_devices,
                filesystem=args.filesystem,
                fs_label=args.fs_label,
                init_game_dirs=bool(args.init_game_dirs),
                run_as_user=paths.run_as_user,
                dry_run=False,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc

    return {"ok": True, **res}


def cmd_storage_lv_remove(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    vg_name = args.vg.strip()
    lv_name = args.lv.strip()
    force_configured = bool(args.force_configured)
    unexport_iscsi = bool(args.unexport_iscsi)
    disconnect_clients = bool(args.disconnect_clients)
    if not dry_run:
        require_privileged("remove an LVM Logical Volume")

    protected: tuple[str, ...] = ()
    if vg_name == paths.vg:
        protected = (paths.master_lv, paths.thinpool_lv, *_configured_clones(paths))

    deprov_info: dict[str, Any] = {"removed_backstores": [], "removed_targets": []}
    if dry_run:
        try:
            res = sm.remove_lvm_volume(
                vg_name,
                lv_name,
                protected_lvs=protected,
                allow_configured=force_configured,
                assume_unexported_for_dry_run=unexport_iscsi,
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        if unexport_iscsi:
            res["commands"] = [
                f"# Unexport any LIO/tgt iSCSI targets for {vg_name}/{lv_name}",
                *res["commands"],
            ]
        return {"ok": True, **deprov_info, **res}

    touches_game = (
        vg_name == paths.vg and lv_name in _configured_game_lvs(paths)
    ) or _is_game_managed_mount_target(paths, f"/dev/{vg_name}/{lv_name}")
    logger: _NullLogger | None = None
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        if vg_name == paths.vg and (
            lv_name == paths.master_lv
            or mm.is_managed(lv_name, vg_name, paths.maintenance_state_dir)
        ):
            _maintenance_guard(paths, f"remove LV {vg_name}/{lv_name}")
        if vg_name == paths.vg and lv_name == paths.master_lv:
            vm_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
            if not nc.is_vm_quiescent_state(vm_state):
                raise ApiError(
                    "VM_RUNNING",
                    f"Stop VM '{paths.vm_name}' (currently {vm_state}) before deleting {vg_name}/{lv_name}.",
                )

        try:
            if unexport_iscsi:
                if not force_configured and lv_name in set(protected):
                    raise sm.StorageError(
                        "PROTECTED_LV",
                        f"Refusing to unexport/delete active configured volume {vg_name}/{lv_name}.",
                        "Confirm deletion of configured NAS volumes to proceed.",
                    )
                logger = _NullLogger(paths.log_dir)
                deprov_info = cs.deprovision_clone_target(
                    vg_name,
                    lv_name,
                    logger,
                    disconnect_clients=disconnect_clients,
                )

            res = sm.remove_lvm_volume(
                vg_name,
                lv_name,
                protected_lvs=protected,
                allow_configured=force_configured,
                assume_unexported_for_dry_run=unexport_iscsi,
                dry_run=False,
            )
            if vg_name == paths.vg and lv_name == paths.master_lv:
                paths.master_lio_backup.unlink(missing_ok=True)
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        except nc.SafetyAbortError as exc:
            raise ApiError("SAFETY_ABORT", str(exc)) from exc
        finally:
            if logger is not None:
                logger.close()

    return {"ok": True, **deprov_info, **res}


def cmd_storage_vg_remove(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    try:
        vg_name = sm.validate_lvm_name(args.vg, "Volume Group")
    except sm.StorageError as exc:
        raise _wrap_storage_error(exc) from exc

    force_remove_lvs = bool(args.force_remove_lvs)
    unmount_non_system = bool(args.unmount_non_system)
    unexport_iscsi = bool(args.unexport_iscsi)
    disconnect_clients = bool(args.disconnect_clients)
    wipe_pvs = not bool(args.keep_pvs)

    if not dry_run:
        require_privileged(f"delete Volume Group {vg_name}")

    deprov_targets: list[str] = []
    deprov_backstores: list[str] = []
    if dry_run:
        try:
            res = sm.remove_volume_group(
                vg_name,
                force_remove_lvs=force_remove_lvs,
                unmount_non_system=unmount_non_system,
                wipe_pvs=wipe_pvs,
                assume_unexported_for_dry_run=unexport_iscsi,
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        if unexport_iscsi:
            res["commands"] = [
                f"# Unexport any LIO/tgt iSCSI targets for LVs in VG {vg_name}",
                *res["commands"],
            ]
        return {
            "ok": True,
            "removed_targets": deprov_targets,
            "removed_backstores": deprov_backstores,
            **res,
        }

    touches_game = _vg_touches_game_resources(paths, vg_name)
    logger: _NullLogger | None = None
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        if vg_name == paths.vg:
            _maintenance_guard(paths, f"delete Volume Group {vg_name}")
            vm_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
            if not nc.is_vm_quiescent_state(vm_state):
                raise ApiError(
                    "VM_RUNNING",
                    f"Stop VM '{paths.vm_name}' (currently {vm_state}) before deleting VG '{vg_name}'.",
                )

        try:
            if unexport_iscsi:
                # Verify VG is non-OS and inspect pre-conditions before unexporting targets
                sm.remove_volume_group(
                    vg_name,
                    force_remove_lvs=force_remove_lvs,
                    unmount_non_system=unmount_non_system,
                    wipe_pvs=wipe_pvs,
                    assume_unexported_for_dry_run=True,
                    dry_run=True,
                )
                logger = _NullLogger(paths.log_dir)
                vg_lvs = [
                    item
                    for item in sm.query_lvs()
                    if item.get("vg_name") == vg_name and item.get("role") != "thin-pool"
                ]
                for lv in vg_lvs:
                    dep = cs.deprovision_clone_target(
                        vg_name,
                        lv["lv_name"],
                        logger,
                        disconnect_clients=disconnect_clients,
                    )
                    deprov_targets.extend(dep.get("removed_targets") or [])
                    deprov_backstores.extend(dep.get("removed_backstores") or [])

            res = sm.remove_volume_group(
                vg_name,
                force_remove_lvs=force_remove_lvs,
                unmount_non_system=unmount_non_system,
                wipe_pvs=wipe_pvs,
                assume_unexported_for_dry_run=unexport_iscsi,
                dry_run=False,
            )
            if vg_name == paths.vg:
                paths.master_lio_backup.unlink(missing_ok=True)
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        except nc.SafetyAbortError as exc:
            raise ApiError("SAFETY_ABORT", str(exc)) from exc
        finally:
            if logger is not None:
                logger.close()

    return {
        "ok": True,
        "removed_targets": deprov_targets,
        "removed_backstores": deprov_backstores,
        **res,
    }


def cmd_storage_pv_remove(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"remove Physical Volume {args.device}")

    if dry_run:
        try:
            res = sm.manage_physical_volume(
                args.device,
                wipe_signatures=not bool(args.keep_signatures),
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    touches_game = _device_touches_game_resources(paths, args.device)
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        try:
            res = sm.manage_physical_volume(
                args.device,
                wipe_signatures=not bool(args.keep_signatures),
                dry_run=False,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc

    return {"ok": True, **res}


def cmd_storage_raid_setup(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"provision RAID LVM stack {args.vg}")

    devices = [d.strip() for d in (args.devices or "").split(",") if d.strip()]
    update_env = bool(args.update_env_paths)
    plan_payload: dict[str, Any] = {}
    raw_plan = (getattr(args, "plan_json", "") or "").strip()
    if raw_plan:
        try:
            parsed_plan = json.loads(raw_plan)
        except json.JSONDecodeError as exc:
            raise ApiError("VALIDATION_ERROR", f"Invalid --plan-json payload: {exc}", exit_code=2) from exc
        if not isinstance(parsed_plan, Mapping):
            raise ApiError("VALIDATION_ERROR", "--plan-json must be a JSON object.", exit_code=2)
        plan_payload = dict(parsed_plan)

    if dry_run:
        try:
            res = sm.setup_raid_lvm_stack(
                args.vg,
                use_existing_vg=bool(args.use_existing_vg),
                devices=devices,
                wipe_signatures=bool(args.wipe_signatures),
                raid_type=args.raid_type,
                stripe_size_kb=args.stripe_size_kb,
                mirrors=getattr(args, "mirrors", None),
                layout=args.layout,
                pool_name=args.pool_name,
                pool_size=args.pool_size,
                meta_size=args.meta_size,
                lv_name=args.lv_name,
                lv_size=args.lv_size,
                filesystem=args.filesystem,
                fs_label=args.fs_label,
                init_game_dirs=bool(args.init_game_dirs),
                run_as_user=paths.run_as_user,
                cache_config=plan_payload.get("cache_config"),
                staging_config=plan_payload.get("staging_config"),
                save_env_paths=False,
                env_file=paths.env_file,
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        if update_env:
            env_keys = (
                f"NAS_VG={res['vg']}, NAS_THINPOOL_LV={res['pool_name']}, NAS_MASTER_LV={res['lv_name']}"
                if res["layout"] == "thinpool_master"
                else f"NAS_VG={res['vg']}, NAS_MASTER_LV={res['lv_name']}"
            )
            res["commands"] = [*res["commands"], f"# Save .env paths: {env_keys}"]
        return {"ok": True, "env_updated": False, **res}

    vg_name = args.vg.strip()
    layout = (args.layout or "").strip().lower()
    lv_name = (args.lv_name or "").strip()
    pool_name = (args.pool_name or "").strip()
    configured_lvs = _configured_game_lvs(paths)
    touches_game = (
        update_env
        or bool(plan_payload.get("staging_config"))
        or (
            vg_name == paths.vg
            and (
                lv_name in configured_lvs
                or (layout == "thinpool_master" and pool_name in configured_lvs)
            )
        )
        or any(_device_touches_game_resources(paths, d) for d in devices)
    )
    env_updated = False
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        if touches_game and vg_name == paths.vg:
            _maintenance_guard(paths, f"provision RAID LVM on VG {paths.vg}")
        try:
            res = sm.setup_raid_lvm_stack(
                args.vg,
                use_existing_vg=bool(args.use_existing_vg),
                devices=devices,
                wipe_signatures=bool(args.wipe_signatures),
                raid_type=args.raid_type,
                stripe_size_kb=args.stripe_size_kb,
                mirrors=getattr(args, "mirrors", None),
                layout=args.layout,
                pool_name=args.pool_name,
                pool_size=args.pool_size,
                meta_size=args.meta_size,
                lv_name=args.lv_name,
                lv_size=args.lv_size,
                filesystem=args.filesystem,
                fs_label=args.fs_label,
                init_game_dirs=bool(args.init_game_dirs),
                run_as_user=paths.run_as_user,
                cache_config=plan_payload.get("cache_config"),
                staging_config=plan_payload.get("staging_config"),
                save_env_paths=False,
                env_file=paths.env_file,
                dry_run=False,
            )
            if update_env and paths.env_file is not None:
                staging_mp = None
                staging_res = res.get("staging")
                if isinstance(staging_res, Mapping) and staging_res.get("mount_point"):
                    staging_mp = str(staging_res["mount_point"])
                sm.save_storage_paths_config(
                    paths.env_file,
                    storage_backend="lvm",
                    vg=res["vg"],
                    thinpool_lv=res["pool_name"] if res["layout"] == "thinpool_master" else None,
                    master_lv=res["lv_name"],
                    steam_download_staging=staging_mp,
                    owner_user=paths.run_as_user,
                )
                env_updated = True
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc

    return {"ok": True, "env_updated": env_updated, **res}


def cmd_storage_cache_attach(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged("attach an LVM SSD/NVMe cache")

    chunk_size = str(getattr(args, "chunk_size", "auto") or "auto")
    migration_threshold = getattr(args, "migration_threshold", None)
    if isinstance(migration_threshold, str) and not migration_threshold.strip():
        migration_threshold = None

    if dry_run:
        try:
            res = sm.attach_lvm_cache(
                args.vg,
                args.target_lv,
                args.fast_device,
                cache_size=args.cache_size,
                cache_lv_name=args.cache_lv,
                cache_type=args.cache_type,
                cache_mode=args.cache_mode,
                chunk_size=chunk_size,
                migration_threshold=migration_threshold,
                auto_extend_vg=not bool(args.no_auto_extend_vg),
                wipe_signatures=bool(getattr(args, "wipe_signatures", False)),
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    vg_name = args.vg.strip()
    target_lv = args.target_lv.strip()
    touches_game = (
        (vg_name == paths.vg and target_lv in _configured_game_lvs(paths))
        or _is_game_managed_mount_target(paths, f"/dev/{vg_name}/{target_lv}")
        or _device_touches_game_resources(paths, args.fast_device)
    )
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        try:
            res = sm.attach_lvm_cache(
                args.vg,
                args.target_lv,
                args.fast_device,
                cache_size=args.cache_size,
                cache_lv_name=args.cache_lv,
                cache_type=args.cache_type,
                cache_mode=args.cache_mode,
                chunk_size=chunk_size,
                migration_threshold=migration_threshold,
                auto_extend_vg=not bool(args.no_auto_extend_vg),
                wipe_signatures=bool(getattr(args, "wipe_signatures", False)),
                dry_run=False,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc

    return {"ok": True, **res}


def cmd_storage_cache_tune(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged("tune live LVM dm-cache settings")

    cache_mode = str(getattr(args, "cache_mode", "") or "").strip() or None
    migration_threshold = str(getattr(args, "migration_threshold", "") or "").strip() or None

    if dry_run:
        try:
            res = sm.tune_lvm_cache(
                args.vg,
                args.target_lv,
                cache_mode=cache_mode,
                migration_threshold=migration_threshold,
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    # Online dm-cache tuning (`lvchange --cachemode / --cachesettings`) is safe even while
    # game jobs or clones are active, so only serialize against other storage mutations.
    with _storage_mutation_locks(paths, require_updater_lock=False):
        try:
            res = sm.tune_lvm_cache(
                args.vg,
                args.target_lv,
                cache_mode=cache_mode,
                migration_threshold=migration_threshold,
                dry_run=False,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc

    return {"ok": True, **res}


def cmd_storage_cache_detach(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged("flush and detach an LVM cache")

    if dry_run:
        try:
            res = sm.detach_lvm_cache(
                args.vg,
                args.target_lv,
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    vg_name = args.vg.strip()
    target_lv = args.target_lv.strip()
    touches_game = (
        vg_name == paths.vg and target_lv in _configured_game_lvs(paths)
    ) or _is_game_managed_mount_target(paths, f"/dev/{vg_name}/{target_lv}")
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        try:
            res = sm.detach_lvm_cache(
                args.vg,
                args.target_lv,
                dry_run=False,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc

    return {"ok": True, **res}


def cmd_storage_mount(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged("mount a host filesystem")

    if dry_run:
        try:
            res = sm.mount_host_filesystem(
                args.device,
                args.mount_point,
                fstype=args.fstype,
                persist_fstab=bool(args.persist_fstab),
                chown_user=paths.run_as_user,
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        return {
            "ok": True,
            **res,
            "steam_staging_updated": False,
        }

    touches_game = (
        bool(args.set_steam_staging)
        or _is_game_managed_mount_target(paths, args.mount_point)
        or _device_touches_game_resources(paths, args.device)
    )
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        try:
            res = sm.mount_host_filesystem(
                args.device,
                args.mount_point,
                fstype=args.fstype,
                persist_fstab=bool(args.persist_fstab),
                chown_user=paths.run_as_user,
                dry_run=False,
            )
            staging_saved = False
            if bool(args.set_steam_staging) and paths.env_file is not None:
                sm.save_storage_paths_config(
                    paths.env_file,
                    steam_download_staging=res["mount_point"],
                    owner_user=paths.run_as_user,
                )
                staging_saved = True
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc

    return {
        "ok": True,
        **res,
        "steam_staging_updated": staging_saved,
    }


def cmd_storage_disk_plan(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"partition disk {args.device}")

    try:
        parsed_plan = json.loads(args.plan_json)
    except json.JSONDecodeError as exc:
        raise ApiError("VALIDATION_ERROR", f"Invalid --plan-json payload: {exc}", exit_code=2) from exc
    if not isinstance(parsed_plan, list):
        raise ApiError("VALIDATION_ERROR", "--plan-json must be a JSON array of partition specs.", exit_code=2)

    if dry_run:
        try:
            res = sm.apply_disk_partition_plan(
                args.device,
                table_type=args.table_type,
                partitions=parsed_plan,
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    touches_game = _device_touches_game_resources(paths, args.device)
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        try:
            res = sm.apply_disk_partition_plan(
                args.device,
                table_type=args.table_type,
                partitions=parsed_plan,
                dry_run=False,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res}


def cmd_storage_part_add(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"create a partition in free space on {args.device}")

    if dry_run:
        try:
            res = sm.add_disk_partition(
                args.device,
                role=args.role,
                size=args.size,
                fs_label=args.fs_label,
                part_label=args.part_label,
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    with _storage_mutation_locks(paths, require_updater_lock=False):
        try:
            res = sm.add_disk_partition(
                args.device,
                role=args.role,
                size=args.size,
                fs_label=args.fs_label,
                part_label=args.part_label,
                dry_run=False,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res}


def cmd_storage_part_delete(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"delete unused partition {args.device}")

    if dry_run:
        try:
            res = sm.delete_disk_partition(
                args.device,
                wipe_signatures=not bool(args.keep_signatures),
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    touches_game = _device_touches_game_resources(paths, args.device)
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        try:
            res = sm.delete_disk_partition(
                args.device,
                wipe_signatures=not bool(args.keep_signatures),
                dry_run=False,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res}


def cmd_storage_unmount(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"unmount host filesystem {args.target}")

    if dry_run:
        try:
            res = sm.unmount_host_filesystem(
                args.target,
                remove_fstab=bool(args.remove_fstab),
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    touches_game = _is_game_managed_mount_target(paths, args.target)
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        try:
            res = sm.unmount_host_filesystem(
                args.target,
                remove_fstab=bool(args.remove_fstab),
                dry_run=False,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res}


def cmd_storage_setup_staging(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged("configure ext4 Steam download staging")

    pv_devices = [p.strip() for p in (args.pvs or "").split(",") if p.strip()]
    zfs_ds_arg = str(getattr(args, "zfs_dataset", "") or "").strip()
    zfs_quota_arg = str(getattr(args, "zfs_quota", "") or "").strip()
    if dry_run:
        try:
            res = sm.setup_steam_staging_volume(
                source_kind=args.source_kind,
                vg_name=args.vg or paths.vg,
                lv_name=args.lv,
                lv_size=args.size,
                raid_type=args.raid_type,
                pv_devices=pv_devices,
                device=args.device,
                format_ext4=not bool(args.no_format),
                fs_label=args.fs_label,
                mount_point=args.mount_point,
                existing_path=args.existing_path,
                zfs_dataset=zfs_ds_arg,
                zfs_quota=zfs_quota_arg,
                persist_fstab=bool(args.persist_fstab),
                run_as_user=paths.run_as_user,
                env_file=paths.env_file,
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    with _storage_mutation_locks(paths, require_updater_lock=True):
        try:
            res = sm.setup_steam_staging_volume(
                source_kind=args.source_kind,
                vg_name=args.vg or paths.vg,
                lv_name=args.lv,
                lv_size=args.size,
                raid_type=args.raid_type,
                pv_devices=pv_devices,
                device=args.device,
                format_ext4=not bool(args.no_format),
                fs_label=args.fs_label,
                mount_point=args.mount_point,
                existing_path=args.existing_path,
                zfs_dataset=zfs_ds_arg,
                zfs_quota=zfs_quota_arg,
                persist_fstab=bool(args.persist_fstab),
                run_as_user=paths.run_as_user,
                env_file=paths.env_file,
                dry_run=False,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res}


def cmd_add_clone(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    clone_lv = _single_clone(args.clone)
    cur_clones = _configured_clones(paths)
    replace_clones = bool(getattr(args, "replace_clones", False))
    create_lv = not bool(args.no_create_lv)
    serve_iscsi = not bool(args.no_serve_iscsi)
    in_configured_clones = clone_lv in cur_clones
    try:
        precheck_lv = nc.query_lv_info(
            paths.vg, clone_lv, backend=paths.storage_backend
        )
    except (OSError, subprocess.TimeoutExpired):
        precheck_lv = None
    if not replace_clones and in_configured_clones and precheck_lv is not None:
        already_served = False
        if serve_iscsi:
            try:
                cur_st = cs.get_clone_serving_statuses(
                    paths.vg, (clone_lv,), backend=paths.storage_backend
                ).get(clone_lv)
                already_served = bool(cur_st and (cur_st.targets or cur_st.backend in {"lio", "tgt"}))
            except Exception:
                already_served = False
        if not serve_iscsi or already_served:
            raise ApiError(
                "VALIDATION_ERROR",
                f"Clone {clone_lv!r} is already configured and provisioned.",
                exit_code=2,
            )
    if clone_lv in {paths.master_lv, paths.thinpool_lv}:
        raise ApiError(
            "VALIDATION_ERROR",
            f"Clone LV name {clone_lv!r} conflicts with master/thinpool LV.",
            exit_code=2,
        )

    acl_mode = (args.acl_mode or "demo").strip().lower()
    if acl_mode not in {"demo", "static"}:
        raise ApiError("VALIDATION_ERROR", f"Invalid ACL mode: {args.acl_mode!r}", exit_code=2)
    initiators = [i.strip() for i in (args.initiators or "").split(",") if i.strip()]

    target_iqn = (args.iqn or "").strip()
    backstore_name = (args.backstore or "").strip() or cs.suggest_backstore_name(clone_lv)
    if serve_iscsi:
        if not target_iqn:
            existing_targets: list[str] = []
            try:
                statuses = cs.get_clone_serving_statuses(
                    paths.vg, cur_clones, backend=paths.storage_backend
                )
                for st in statuses.values():
                    existing_targets.extend(st.targets)
            except Exception:
                pass
            target_iqn = cs.suggest_clone_iqn(clone_lv, existing_targets)
        try:
            target_iqn = cs.validate_iscsi_iqn(target_iqn, "Target IQN")
            backstore_name = cs.validate_backstore_name(backstore_name)
            initiators = [cs.validate_iscsi_iqn(i, "Initiator IQN") for i in initiators]
        except ValueError as exc:
            raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc

    require_privileged(f"add thin clone {clone_lv}")
    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    _maintenance_guard(paths, f"add clone {clone_lv}")

    lock = _acquire_exclusive_lock_or_raise(paths)
    logger = _NullLogger(paths.log_dir)
    created_snapshot = False
    provision_info: dict[str, Any] | None = None
    try:
        existing_lv = nc.query_lv_info(
            paths.vg, clone_lv, backend=paths.storage_backend
        )
        if existing_lv is None and not create_lv:
            vol_kind = (
                "ZFS ZVOL" if nc.is_zfs_backend(paths.storage_backend) else "Logical Volume"
            )
            raise ApiError(
                "LV_NOT_FOUND",
                f"{vol_kind} {paths.vg}/{clone_lv} does not exist (omit --no-create-lv to create a clone).",
            )

        if existing_lv is None and create_lv:
            is_zfs = nc.is_zfs_backend(paths.storage_backend)
            refresh_cfg = rc_mod.RefreshConfig(
                vg=paths.vg,
                master_lv=paths.master_lv,
                thinpool_lv=paths.thinpool_lv,
                clones=cur_clones,
                mount_dir=paths.mount_dir,
                vm_name=paths.vm_name,
                run_as_user=paths.run_as_user,
                lock_file=paths.lock_file,
                log_dir=paths.log_dir,
                storage_backend=paths.storage_backend,
            )
            nc.check_thinpool_headroom(refresh_cfg, logger)
            with cs.MasterIscsiQuiesce(refresh_cfg, logger):
                cs.verify_master_quiescent(refresh_cfg)
                if is_zfs:
                    m_gen = int(mcc.get_master_state(paths.clone_state_dir).get("master_gen", 0))
                    snap_arg = str(getattr(args, "snapshot", "") or "").strip() or None
                    vmode_arg = str(getattr(args, "volmode", "") or "dev").strip()
                    sync_arg = str(getattr(args, "sync", "") or "disabled").strip()
                    rc_mod.recreate_thin_snapshot(
                        paths.vg,
                        paths.master_lv,
                        clone_lv,
                        logger,
                        dry_run=False,
                        storage_backend="zfs",
                        snapshot_name=snap_arg,
                        generation=m_gen,
                        volmode=vmode_arg,
                        sync=sync_arg,
                    )
                else:
                    rc_mod.recreate_thin_snapshot(
                        paths.vg, paths.master_lv, clone_lv, logger, dry_run=False
                    )
                created_snapshot = True

        if serve_iscsi:
            try:
                provision_info = _call_cs_with_backend(
                    cs.provision_lio_clone_target,
                    paths.vg,
                    clone_lv,
                    target_iqn,
                    logger,
                    storage_backend=paths.storage_backend,
                    backstore_name=backstore_name,
                    portal_ip=args.portal_ip,
                    portal_port=args.portal_port,
                    acl_mode=acl_mode,
                    initiator_iqns=initiators,
                )
            except BaseException:
                if created_snapshot:
                    if nc.is_zfs_backend(paths.storage_backend):
                        nc.run_capture(
                            ["zfs", "destroy", zb.zvol_dataset_name(paths.vg, clone_lv)],
                            timeout=30,
                        )
                    else:
                        nc.run_capture(["lvremove", "-y", f"{paths.vg}/{clone_lv}"], timeout=30)
                raise

        if replace_clones:
            next_clones = (clone_lv,)
        else:
            next_clones = cur_clones if clone_lv in cur_clones else (*cur_clones, clone_lv)
        sync_info = _sync_configured_clones_list(paths, next_clones)

        boot_autostart: dict[str, Any] | None = None
        if serve_iscsi and not cs.is_boot_autostart_user_disabled(paths.clone_state_dir):
            boot_autostart = cs.ensure_iscsi_boot_persistence(
                paths.vg,
                next_clones,
                storage_backend=paths.storage_backend,
                systemd_dir=paths.systemd_dir,
                state_dir=paths.clone_state_dir,
                logger=logger,
                clear_user_disabled=False,
                best_effort=True,
            )
    except nc.SafetyAbortError as exc:
        raise ApiError("SAFETY_ABORT", str(exc)) from exc
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError("ADD_CLONE_FAILED", str(exc)) from exc
    finally:
        logger.close()
        lock.release()

    return {
        "ok": True,
        "clone": clone_lv,
        "vg": paths.vg,
        "created_lv": created_snapshot,
        "iscsi": provision_info,
        "boot_autostart": boot_autostart,
        **sync_info,
        "message": (
            f"Added clone {paths.vg}/{clone_lv}"
            + (f" and served via {provision_info['target_iqn']}." if provision_info else ".")
        ),
    }


def cmd_set_clone_boot_autostart(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    """Enable or disable iSCSI clone auto-serve on every NAS reboot."""
    try:
        enabled = nc.parse_bool_flag(args.enabled, name="enabled")
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc

    dry_run = bool(getattr(args, "dry_run", False))
    if not dry_run:
        require_privileged(
            "enable clone reboot auto-serve" if enabled else "disable clone reboot auto-serve"
        )

    cur_clones = _configured_clones(paths)
    lock = None if dry_run else _acquire_exclusive_lock_or_raise(paths)
    logger = _NullLogger(paths.log_dir)
    try:
        if enabled:
            res = cs.ensure_iscsi_boot_persistence(
                paths.vg,
                cur_clones,
                storage_backend=paths.storage_backend,
                systemd_dir=paths.systemd_dir,
                state_dir=paths.clone_state_dir,
                logger=logger,
                dry_run=dry_run,
            )
        else:
            res = cs.disable_iscsi_boot_persistence(
                paths.vg,
                cur_clones,
                storage_backend=paths.storage_backend,
                systemd_dir=paths.systemd_dir,
                state_dir=paths.clone_state_dir,
                logger=logger,
                dry_run=dry_run,
            )
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError("BOOT_AUTOSTART_FAILED", str(exc)) from exc
    finally:
        logger.close()
        if lock is not None:
            lock.release()

    return {
        "ok": True,
        "enabled": enabled,
        "boot_autostart": res,
        "commands": res.get("commands", []),
        "message": res.get("detail") or (
            "Enabled automatic clone serving on every reboot."
            if enabled
            else "Disabled automatic clone serving on reboot."
        ),
    }


def cmd_remove_clone(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    clone_lv = _single_clone(args.clone)
    cur_clones = _configured_clones(paths)
    if clone_lv not in cur_clones:
        raise ApiError(
            "VALIDATION_ERROR",
            f"Clone {clone_lv!r} is not in the configured clones list ({', '.join(cur_clones)}).",
            exit_code=2,
        )

    require_privileged(f"remove thin clone {clone_lv}")
    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    if mm.is_managed(clone_lv, paths.vg, paths.maintenance_state_dir):
        raise ApiError(
            "MAINTENANCE_MOUNTED",
            f"Cannot remove {clone_lv} while its host maintenance mount is active.",
            "Switch the maintenance mount OFF for this clone first.",
        )

    delete_lv = not bool(args.keep_lv)
    clean_state = not bool(args.keep_state)
    disconnect_clients = bool(args.disconnect_clients)

    lock = _acquire_exclusive_lock_or_raise(paths)
    logger = _NullLogger(paths.log_dir)
    lv_removed = False
    try:
        deprov = cs.deprovision_clone_target(
            paths.vg,
            clone_lv,
            logger,
            disconnect_clients=disconnect_clients,
        )

        if delete_lv:
            lv_info = nc.query_lv_info(
                paths.vg, clone_lv, backend=paths.storage_backend
            )
            if lv_info is not None:
                if lv_info.is_open:
                    raise nc.SafetyAbortError(
                        f"Clone {paths.vg}/{clone_lv} is still open (attr={lv_info.attr}); refusing removal."
                    )
                if nc.is_zfs_backend(paths.storage_backend):
                    cds = zb.zvol_dataset_name(paths.vg, clone_lv)
                    rm_res = nc.run_capture(["zfs", "destroy", cds], timeout=60)
                    if rm_res.returncode != 0:
                        raise RuntimeError(
                            f"zfs destroy {cds} failed: {(rm_res.stderr or rm_res.stdout).strip()}"
                        )
                else:
                    rm_res = nc.run_capture(["lvremove", "-y", f"{paths.vg}/{clone_lv}"], timeout=60)
                    if rm_res.returncode != 0:
                        raise RuntimeError(
                            f"lvremove -y {paths.vg}/{clone_lv} failed: {(rm_res.stderr or rm_res.stdout).strip()}"
                        )
                nc.udev_settle()
                lv_removed = True

        if clean_state:
            clones_state_sub = paths.clone_state_dir / "clones"
            if clones_state_sub.is_dir():
                for st_file in clones_state_sub.glob(f"{clone_lv}.*.json"):
                    st_file.unlink(missing_ok=True)

        remaining = tuple(c for c in cur_clones if c != clone_lv)
        sync_info = _sync_configured_clones_list(paths, remaining)
    except nc.SafetyAbortError as exc:
        raise ApiError("SAFETY_ABORT", str(exc)) from exc
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError("REMOVE_CLONE_FAILED", str(exc)) from exc
    finally:
        logger.close()
        lock.release()

    vol_desc = "ZFS ZVOL" if nc.is_zfs_backend(paths.storage_backend) else "snapshot LV"
    return {
        "ok": True,
        "clone": clone_lv,
        "vg": paths.vg,
        "lv_removed": lv_removed,
        "removed_backstores": deprov["removed_backstores"],
        "removed_targets": deprov["removed_targets"],
        **sync_info,
        "message": (
            f"Removed clone {paths.vg}/{clone_lv}"
            + (f" ({vol_desc} deleted)." if lv_removed else f" ({vol_desc} kept).")
        ),
    }


def cmd_set_target_iqn(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    raw_target = (args.target or "").strip()
    if not raw_target:
        raise ApiError("VALIDATION_ERROR", "--target is required.", exit_code=2)

    cur_clones = _configured_clones(paths)
    is_master = raw_target in {"master", paths.master_lv}
    if is_master:
        lv_name = paths.master_lv
        maint_key = mm.MASTER_TARGET
    else:
        lv_name = _single_clone(raw_target)
        if lv_name not in cur_clones:
            raise ApiError(
                "VALIDATION_ERROR",
                f"Unknown clone target {lv_name!r}; configured clones: {', '.join(cur_clones)}.",
                exit_code=2,
            )
        maint_key = lv_name

    try:
        norm_new_iqn = cs.validate_iscsi_iqn(args.iqn, "New target IQN")
        norm_old_iqn = (
            cs.validate_iscsi_iqn(args.old_iqn, "Current target IQN")
            if (args.old_iqn or "").strip()
            else ""
        )
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc

    require_privileged(f"change iSCSI target IQN for {lv_name}")
    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    if mm.is_managed(maint_key, paths.vg, paths.maintenance_state_dir):
        raise ApiError(
            "MAINTENANCE_MOUNTED",
            f"Cannot change IQN for {raw_target} while its host maintenance mount is active.",
            "Switch the maintenance mount OFF first.",
        )

    lock = _acquire_exclusive_lock_or_raise(paths)
    logger = _NullLogger(paths.log_dir)
    try:
        res = _call_cs_with_backend(
            cs.change_lv_target_iqn,
            paths.vg,
            lv_name,
            norm_new_iqn,
            logger,
            storage_backend=paths.storage_backend,
            old_iqn=norm_old_iqn,
            disconnect_clients=bool(args.disconnect_clients),
            backup_file=paths.master_lio_backup if is_master else None,
        )
    except nc.SafetyAbortError as exc:
        raise ApiError("SAFETY_ABORT", str(exc)) from exc
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    except Exception as exc:
        raise ApiError("SET_IQN_FAILED", str(exc)) from exc
    finally:
        logger.close()
        lock.release()

    return {
        "ok": True,
        "target": "master" if is_master else lv_name,
        **res,
        "message": res["detail"],
    }


def cmd_provision_master_iscsi(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    acl_mode = (args.acl_mode or "demo").strip().lower()
    if acl_mode not in {"demo", "static"}:
        raise ApiError("VALIDATION_ERROR", f"Invalid ACL mode: {args.acl_mode!r}", exit_code=2)
    initiators = [i.strip() for i in (args.initiators or "").split(",") if i.strip()]
    backstore_name = (args.backstore or "").strip() or cs.suggest_backstore_name(paths.master_lv)
    target_iqn = (args.iqn or "").strip()
    if not target_iqn:
        existing_targets: list[str] = []
        try:
            statuses = cs.get_clone_serving_statuses(
                paths.vg, _configured_clones(paths), backend=paths.storage_backend
            )
            for st in statuses.values():
                existing_targets.extend(st.targets)
        except Exception:
            pass
        target_iqn = cs.suggest_clone_iqn(paths.master_lv, existing_targets)

    try:
        target_iqn = cs.validate_iscsi_iqn(target_iqn, "Master target IQN")
        backstore_name = cs.validate_backstore_name(backstore_name)
        initiators = [cs.validate_iscsi_iqn(i, "Initiator IQN") for i in initiators]
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    if acl_mode == "static" and not initiators:
        raise ApiError(
            "VALIDATION_ERROR",
            "Static ACL mode requires at least one client initiator IQN.",
            exit_code=2,
        )

    require_privileged(f"provision master LIO iSCSI target for {paths.vg}/{paths.master_lv}")
    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    _maintenance_guard(paths, "provision master LIO iSCSI target")

    vm_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
    if not nc.is_vm_quiescent_state(vm_state):
        raise ApiError(
            "VM_RUNNING",
            f"Stop VM '{paths.vm_name}' (currently {vm_state}) before provisioning master iSCSI target.",
        )

    is_zfs = nc.is_zfs_backend(paths.storage_backend)
    if is_zfs and not paths.zfs_pool:
        raise ApiError(
            "ZFS_POOL_NOT_CONFIGURED",
            "NAS_STORAGE_BACKEND=zfs is active, but NAS_ZFS_POOL is not configured. Set ZFS Pool in Paths (.env) first.",
        )

    master_info = nc.get_lv_info(paths.vg, paths.master_lv, backend=paths.storage_backend)
    if master_info is None:
        vol_kind = "Master ZFS ZVOL" if is_zfs else "Master Logical Volume"
        raise ApiError(
            "LV_NOT_FOUND",
            f"{vol_kind} {paths.vg}/{paths.master_lv} does not exist yet. Create and format it first.",
        )

    lock = _acquire_exclusive_lock_or_raise(paths)
    logger = _NullLogger(paths.log_dir)
    try:
        res = _call_cs_with_backend(
            cs.provision_master_lio_target,
            paths.vg,
            paths.master_lv,
            target_iqn,
            paths.master_lio_backup,
            logger,
            storage_backend=paths.storage_backend,
            backstore_name=backstore_name,
            portal_ip=args.portal_ip,
            portal_port=args.portal_port,
            acl_mode=acl_mode,
            initiator_iqns=initiators,
            expose_now=bool(args.expose_now),
        )
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    except nc.SafetyAbortError as exc:
        raise ApiError("SAFETY_ABORT", str(exc)) from exc
    except Exception as exc:
        raise ApiError("PROVISION_MASTER_FAILED", str(exc)) from exc
    finally:
        logger.close()
        lock.release()

    return {"ok": True, **res, "message": res["detail"]}


def cmd_set_master_initiator(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    acl_mode = (args.acl_mode or "static").strip().lower()
    if acl_mode not in {"demo", "static"}:
        raise ApiError("VALIDATION_ERROR", f"Invalid ACL mode: {args.acl_mode!r}", exit_code=2)

    initiators = [i.strip() for i in (args.initiators or "").split(",") if i.strip()]
    target_iqn = (args.target_iqn or "").strip()
    try:
        if acl_mode == "static":
            initiators = [cs.validate_iscsi_iqn(i, "Initiator IQN") for i in initiators]
        else:
            initiators = []
        if target_iqn:
            target_iqn = cs.validate_iscsi_iqn(target_iqn, "Target IQN")
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc

    if acl_mode == "static" and not initiators:
        raise ApiError(
            "VALIDATION_ERROR",
            "Static ACL mode requires at least one client initiator IQN.",
            exit_code=2,
        )

    require_privileged(f"change master iSCSI initiator ACLs for {paths.vg}/{paths.master_lv}")
    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    if mm.is_managed(mm.MASTER_TARGET, paths.vg, paths.maintenance_state_dir):
        raise ApiError(
            "MAINTENANCE_MOUNTED",
            "Cannot change master initiator ACLs while its host maintenance mount is active.",
            "Switch the maintenance mount OFF first.",
        )

    lock = _acquire_exclusive_lock_or_raise(paths)
    logger = _NullLogger(paths.log_dir)
    try:
        res = _call_cs_with_backend(
            cs.set_master_initiator_acls,
            paths.vg,
            paths.master_lv,
            acl_mode,
            logger,
            storage_backend=paths.storage_backend,
            initiator_iqns=initiators,
            target_iqn=target_iqn,
            disconnect_clients=bool(args.disconnect_clients),
            backup_file=paths.master_lio_backup,
        )
    except nc.SafetyAbortError as exc:
        raise ApiError("SAFETY_ABORT", str(exc)) from exc
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    except Exception as exc:
        raise ApiError("SET_MASTER_INITIATOR_FAILED", str(exc)) from exc
    finally:
        logger.close()
        lock.release()

    return {"ok": True, **res, "message": res["detail"]}


def cmd_set_clone_initiator(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    clone_lv = _single_clone(args.clone)
    cur_clones = _configured_clones(paths)
    if clone_lv not in cur_clones:
        raise ApiError(
            "VALIDATION_ERROR",
            f"Unknown clone target {clone_lv!r}; configured clones: {', '.join(cur_clones)}.",
            exit_code=2,
        )

    acl_mode = (args.acl_mode or "static").strip().lower()
    if acl_mode not in {"demo", "static"}:
        raise ApiError("VALIDATION_ERROR", f"Invalid ACL mode: {args.acl_mode!r}", exit_code=2)

    initiators = [i.strip() for i in (args.initiators or "").split(",") if i.strip()]
    target_iqn = (args.target_iqn or "").strip()
    try:
        if acl_mode == "static":
            initiators = [cs.validate_iscsi_iqn(i, "Initiator IQN") for i in initiators]
        else:
            initiators = []
        if target_iqn:
            target_iqn = cs.validate_iscsi_iqn(target_iqn, "Target IQN")
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc

    require_privileged(f"change iSCSI initiator ACLs for clone {clone_lv}")
    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    _check_busy_or_raise(paths, units)
    if mm.is_managed(clone_lv, paths.vg, paths.maintenance_state_dir):
        raise ApiError(
            "MAINTENANCE_MOUNTED",
            f"Cannot change initiator ACLs for {clone_lv} while its host maintenance mount is active.",
            "Switch the maintenance mount OFF first.",
        )

    lock = _acquire_exclusive_lock_or_raise(paths)
    logger = _NullLogger(paths.log_dir)
    try:
        res = _call_cs_with_backend(
            cs.set_clone_initiator_acls,
            paths.vg,
            clone_lv,
            acl_mode,
            logger,
            storage_backend=paths.storage_backend,
            initiator_iqns=initiators,
            target_iqn=target_iqn,
            disconnect_clients=bool(args.disconnect_clients),
        )
    except nc.SafetyAbortError as exc:
        raise ApiError("SAFETY_ABORT", str(exc)) from exc
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", str(exc), exit_code=2) from exc
    except Exception as exc:
        raise ApiError("SET_CLONE_INITIATOR_FAILED", str(exc)) from exc
    finally:
        logger.close()
        lock.release()

    return {"ok": True, **res, "message": res["detail"]}


# ---------------------------------------------------------------------------
# OpenZFS Storage Management Endpoints
# ---------------------------------------------------------------------------


def _parse_csv_arg(raw: str | None) -> list[str]:
    return [x.strip() for x in (raw or "").split(",") if x.strip()]


def _parse_json_arg(raw: str | None, label: str = "JSON payload") -> Any:
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ApiError("VALIDATION_ERROR", f"Invalid {label}: {exc}", exit_code=2) from exc


def _zfs_pool_touches_game(paths: ApiPaths, pool_name: str) -> bool:
    if not nc.is_zfs_backend(paths.storage_backend):
        return False
    active_pool = paths.zfs_pool or zb.pool_from_dataset(paths.vg)
    return bool(active_pool and active_pool == pool_name)


def _unexport_zfs_zvol_iscsi(
    paths: ApiPaths,
    dataset: str,
    *,
    disconnect_clients: bool,
    logger: _NullLogger,
) -> dict[str, Any]:
    container = dataset.rsplit("/", 1)[0] if "/" in dataset else ""
    leaf = dataset.rsplit("/", 1)[-1]
    if not container or not leaf:
        return {"removed_backstores": [], "removed_targets": []}
    return cs.deprovision_clone_target(
        container,
        leaf,
        logger,
        disconnect_clients=disconnect_clients,
    )


def cmd_storage_zfs_pool_create(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged("create OpenZFS pool")
    custom_vdevs = None
    if (args.custom_vdevs_json or "").strip():
        parsed = _parse_json_arg(args.custom_vdevs_json, "custom vdevs JSON")
        if not isinstance(parsed, list):
            raise ApiError("VALIDATION_ERROR", "custom_vdevs JSON must be a list.", exit_code=2)
        for idx, spec in enumerate(parsed):
            if not isinstance(spec, dict):
                raise ApiError(
                    "VALIDATION_ERROR",
                    f"custom_vdevs entry #{idx + 1} must be an object with 'type' and 'devices'.",
                    exit_code=2,
                )
        custom_vdevs = parsed

    kwargs = dict(
        raid_type=args.raid_type,
        custom_vdevs=custom_vdevs,
        ashift=args.ashift,
        autotrim=args.autotrim,
        compression=args.compression,
        atime=args.atime,
        cache_devices=_parse_csv_arg(args.cache_devices),
        log_devices=_parse_csv_arg(args.log_devices),
        log_mirror=bool(args.log_mirror),
        special_devices=_parse_csv_arg(args.special_devices),
        special_mirror=bool(args.special_mirror),
        spare_devices=_parse_csv_arg(args.spare_devices),
        force=bool(args.force),
        wipe_signatures=bool(args.wipe_signatures),
        dry_run=dry_run,
    )
    devices = _parse_csv_arg(args.devices)
    if dry_run:
        try:
            res = zb.create_zpool(args.pool, devices, **kwargs)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    with _storage_mutation_locks(paths, require_updater_lock=False):
        try:
            res = zb.create_zpool(args.pool, devices, **kwargs)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res, "message": res["detail"]}


def cmd_storage_zfs_pool_manage(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"manage ZFS pool '{args.pool}' ({args.action})")
    kwargs = dict(
        action=args.action,
        vdev_role=args.vdev_role,
        vdev_raid_type=args.vdev_raid_type,
        devices=_parse_csv_arg(args.devices),
        old_device=args.old_device,
        new_device=args.new_device,
        prop_name=args.prop_name,
        prop_value=args.prop_value,
        force=bool(args.force),
        expand=bool(args.expand),
        wipe_signatures=bool(args.wipe_signatures),
        dry_run=dry_run,
    )
    if dry_run:
        try:
            res = zb.manage_zpool(args.pool, **kwargs)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    online_safe = args.action in {
        "scrub",
        "scrub_stop",
        "trim",
        "clear",
        "flush_l2arc",
        "add_vdev",
        "set_property",
    }
    req_upd = (not online_safe) and _zfs_pool_touches_game(paths, args.pool)
    with _storage_mutation_locks(paths, require_updater_lock=req_upd):
        try:
            res = zb.manage_zpool(args.pool, **kwargs)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res, "message": res["detail"]}


def cmd_storage_zfs_pool_destroy(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"destroy ZFS pool '{args.pool}'")
    if dry_run:
        try:
            res = zb.destroy_zpool(
                args.pool,
                force=bool(args.force),
                clear_labels=bool(args.clear_labels),
                dry_run=True,
            )
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    req_upd = _zfs_pool_touches_game(paths, args.pool)
    with _storage_mutation_locks(paths, require_updater_lock=req_upd):
        if req_upd:
            _maintenance_guard(paths, f"destroy ZFS pool {args.pool}")
        if args.unexport_iscsi:
            logger = _NullLogger(paths.log_dir)
            try:
                inv = zb.query_zfs_datasets(pool_filter=args.pool)
                for zv in inv.get("zvols") or []:
                    try:
                        _unexport_zfs_zvol_iscsi(
                            paths,
                            zv["name"],
                            disconnect_clients=bool(args.disconnect_clients),
                            logger=logger,
                        )
                    except Exception:
                        pass
            finally:
                logger.close()
        try:
            res = zb.destroy_zpool(
                args.pool,
                force=bool(args.force),
                clear_labels=bool(args.clear_labels),
                dry_run=False,
            )
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res, "message": res["detail"]}


def cmd_storage_zfs_zvol_create(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"create ZFS ZVOL '{args.dataset}'")
    kwargs = dict(
        size=args.size,
        sparse=not bool(args.thick),
        volblocksize=args.volblocksize,
        compression=args.compression,
        volmode=args.volmode,
        sync=args.sync,
        primarycache=args.primarycache,
        secondarycache=args.secondarycache,
        logbias=args.logbias,
        filesystem=args.filesystem,
        fs_label=args.fs_label,
        ntfs_cluster_size=args.ntfs_cluster_size or None,
        init_game_dirs=bool(args.init_game_dirs),
        run_as_user=paths.run_as_user,
        dry_run=dry_run,
    )
    if dry_run:
        try:
            res = zb.create_zfs_volume(args.dataset, **kwargs)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    with _storage_mutation_locks(paths, require_updater_lock=False):
        try:
            res = zb.create_zfs_volume(args.dataset, **kwargs)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res, "message": res["detail"]}


def cmd_storage_zfs_dataset_create(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"create ZFS dataset '{args.dataset}'")
    kwargs = dict(
        mountpoint=args.mountpoint,
        compression=args.compression,
        atime=args.atime,
        sync=args.sync,
        recordsize=args.recordsize,
        casesensitivity=args.casesensitivity,
        primarycache=args.primarycache,
        secondarycache=args.secondarycache,
        logbias=args.logbias,
        quota=args.quota,
        chown_user=paths.run_as_user,
        set_steam_staging=bool(args.set_steam_staging),
        env_file=paths.env_file,
        dry_run=dry_run,
    )
    if dry_run:
        try:
            res = zb.create_zfs_filesystem(args.dataset, **kwargs)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    with _storage_mutation_locks(paths, require_updater_lock=bool(args.set_steam_staging)):
        try:
            res = zb.create_zfs_filesystem(args.dataset, **kwargs)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res, "message": res["detail"]}


def cmd_storage_zfs_set_props(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"update ZFS properties on '{args.dataset}'")
    props = _parse_json_arg(args.props_json, "ZFS properties JSON")
    if not isinstance(props, dict):
        raise ApiError("VALIDATION_ERROR", "--props-json must be a JSON object.", exit_code=2)
    if dry_run:
        try:
            res = zb.set_zfs_properties(args.dataset, props, dry_run=True)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    with _storage_mutation_locks(paths, require_updater_lock=False):
        try:
            res = zb.set_zfs_properties(args.dataset, props, dry_run=False)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res, "message": res["detail"]}


def cmd_storage_zfs_dataset_destroy(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"destroy ZFS dataset/ZVOL '{args.dataset}'")
    protected: list[str] = []
    if nc.is_zfs_backend(paths.storage_backend):
        protected.append(zb.zvol_dataset_name(paths.vg, paths.master_lv))
        for c in _configured_clones(paths):
            protected.append(zb.zvol_dataset_name(paths.vg, c))

    if dry_run:
        try:
            res = zb.destroy_zfs_dataset(
                args.dataset,
                recursive=bool(args.recursive),
                force_configured=bool(args.force_configured),
                protected_datasets=protected,
                dry_run=True,
            )
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    touches_game = args.dataset in set(protected)
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        if touches_game:
            _maintenance_guard(paths, f"destroy {args.dataset}")
        if args.unexport_iscsi:
            logger = _NullLogger(paths.log_dir)
            try:
                _unexport_zfs_zvol_iscsi(
                    paths,
                    args.dataset,
                    disconnect_clients=bool(args.disconnect_clients),
                    logger=logger,
                )
            except Exception as exc:
                raise ApiError("UNEXPORT_FAILED", f"Failed to unexport iSCSI for {args.dataset}: {exc}") from exc
            finally:
                logger.close()
        try:
            res = zb.destroy_zfs_dataset(
                args.dataset,
                recursive=bool(args.recursive),
                force_configured=bool(args.force_configured),
                protected_datasets=protected,
                dry_run=False,
            )
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res, "message": res["detail"]}


def cmd_storage_zfs_snapshot_create(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"create ZFS snapshot on '{args.dataset}'")
    master_ds = zb.zvol_dataset_name(paths.vg, paths.master_lv) if nc.is_zfs_backend(paths.storage_backend) else ""
    if dry_run:
        try:
            res = zb.create_zfs_snapshot(args.dataset, args.snapshot, dry_run=True)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    is_master = bool(master_ds and args.dataset == master_ds)
    with _storage_mutation_locks(paths, require_updater_lock=is_master):
        if is_master:
            _maintenance_guard(paths, "snapshot master ZVOL")
            vm_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
            if not nc.is_vm_quiescent_state(vm_state):
                raise ApiError(
                    "VM_RUNNING",
                    f"Stop VM '{paths.vm_name}' before snapshotting master ZVOL '{master_ds}' so NTFS is clean.",
                )
        try:
            res = zb.create_zfs_snapshot(args.dataset, args.snapshot, dry_run=False)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res, "message": res["detail"]}


def cmd_storage_zfs_snapshot_rollback(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"roll back '{args.dataset}' to '@{args.snapshot}'")
    if dry_run:
        try:
            res = zb.rollback_zfs_snapshot(
                args.dataset,
                args.snapshot,
                destroy_later_snaps=bool(args.destroy_later_snaps),
                dry_run=True,
            )
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    master_ds = zb.zvol_dataset_name(paths.vg, paths.master_lv) if nc.is_zfs_backend(paths.storage_backend) else ""
    is_master = bool(master_ds and args.dataset == master_ds)
    with _storage_mutation_locks(paths, require_updater_lock=True):
        if is_master:
            _maintenance_guard(paths, "roll back master ZVOL")
            serving_cfg = cs.ServingConfig(
                vg=paths.vg,
                master_lv=paths.master_lv,
                clones=_configured_clones(paths),
                mount_dir=paths.mount_dir,
                vm_name=paths.vm_name,
                run_as_user=paths.run_as_user,
                storage_backend=paths.storage_backend,
            )
            logger = _NullLogger(paths.log_dir)
            try:
                with cs.MasterIscsiQuiesce(serving_cfg, logger):
                    cs.verify_master_quiescent(serving_cfg)
                    res = zb.rollback_zfs_snapshot(
                        args.dataset,
                        args.snapshot,
                        destroy_later_snaps=bool(args.destroy_later_snaps),
                        dry_run=False,
                    )
            except nc.SafetyAbortError as exc:
                raise ApiError("MASTER_BUSY", str(exc)) from exc
            except zb.ZfsError as exc:
                raise _wrap_storage_error(exc) from exc
            finally:
                logger.close()
        else:
            try:
                res = zb.rollback_zfs_snapshot(
                    args.dataset,
                    args.snapshot,
                    destroy_later_snaps=bool(args.destroy_later_snaps),
                    dry_run=False,
                )
            except zb.ZfsError as exc:
                raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res, "message": res["detail"]}


def cmd_storage_zfs_snapshot_destroy(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"destroy ZFS snapshot '{args.full_name}'")
    if dry_run:
        try:
            res = zb.destroy_zfs_snapshot(args.full_name, defer=bool(args.defer), dry_run=True)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    with _storage_mutation_locks(paths, require_updater_lock=False):
        try:
            res = zb.destroy_zfs_snapshot(args.full_name, defer=bool(args.defer), dry_run=False)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res, "message": res["detail"]}


def cmd_storage_zfs_snapshot_gc(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged("garbage-collect old ZFS snapshots")
    ds = (args.dataset or "").strip() or zb.zvol_dataset_name(paths.vg, paths.master_lv)
    keep = args.keep_recent if args.keep_recent is not None else nc.resolve_default_zfs_snap_keep(env_file=paths.env_file)
    if dry_run:
        try:
            res = zb.gc_master_snapshots(ds, keep_recent=keep, dry_run=True)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    with _storage_mutation_locks(paths, require_updater_lock=False):
        try:
            res = zb.gc_master_snapshots(ds, keep_recent=keep, dry_run=False)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
    return {"ok": True, **res, "message": res["detail"]}


def cmd_storage_zfs_clone_create(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"create ZFS clone '{args.clone_dataset}'")
    m_gen = int(mcc.get_master_state(paths.clone_state_dir).get("master_gen", 0))
    kwargs = dict(
        snapshot_name=(args.snapshot or "").strip() or None,
        generation=m_gen,
        volmode=args.volmode,
        sync=args.sync,
        compression=(args.compression or "").strip() or None,
        primarycache=(args.primarycache or "").strip() or None,
        secondarycache=(args.secondarycache or "").strip() or None,
        dry_run=dry_run,
    )
    if dry_run:
        try:
            res = zb.create_zfs_clone(args.master_dataset, args.clone_dataset, **kwargs)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    with _storage_mutation_locks(paths, require_updater_lock=True):
        try:
            res = zb.create_zfs_clone(args.master_dataset, args.clone_dataset, **kwargs)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc

        iscsi_info = None
        boot_autostart: dict[str, Any] | None = None
        if args.serve_iscsi:
            container = args.clone_dataset.rsplit("/", 1)[0]
            leaf = args.clone_dataset.rsplit("/", 1)[-1]
            cur_clones = _configured_clones(paths)
            iqn = (args.iqn or "").strip() or cs.suggest_clone_iqn(leaf, [])
            bs = (args.backstore or "").strip() or cs.suggest_backstore_name(leaf)
            initiators = _parse_csv_arg(args.initiators)
            logger = _NullLogger(paths.log_dir)
            try:
                iscsi_info = _call_cs_with_backend(
                    cs.provision_lio_clone_target,
                    container,
                    leaf,
                    iqn,
                    logger,
                    storage_backend=paths.storage_backend,
                    backstore_name=bs,
                    portal_ip=args.portal_ip,
                    portal_port=args.portal_port,
                    acl_mode=args.acl_mode,
                    initiator_iqns=initiators,
                )
            except Exception as exc:
                nc.run_capture(["zfs", "destroy", args.clone_dataset], timeout=30)
                raise ApiError("PROVISION_CLONE_FAILED", str(exc)) from exc
            finally:
                logger.close()
            next_clones = (*cur_clones, leaf) if leaf not in cur_clones else cur_clones
            if args.register_clone and leaf not in cur_clones:
                _sync_configured_clones_list(paths, next_clones)
            if not cs.is_boot_autostart_user_disabled(paths.clone_state_dir):
                boot_autostart = cs.ensure_iscsi_boot_persistence(
                    container,
                    next_clones,
                    storage_backend=paths.storage_backend,
                    systemd_dir=paths.systemd_dir,
                    state_dir=paths.clone_state_dir,
                    clear_user_disabled=False,
                    best_effort=True,
                )
        elif args.register_clone:
            leaf = args.clone_dataset.rsplit("/", 1)[-1]
            cur_clones = _configured_clones(paths)
            if leaf not in cur_clones:
                _sync_configured_clones_list(paths, (*cur_clones, leaf))

    return {
        "ok": True,
        **res,
        "iscsi": iscsi_info,
        "boot_autostart": boot_autostart,
        "message": res["detail"] + (f" Served via {iscsi_info['target_iqn']}." if iscsi_info else ""),
    }


def cmd_storage_zfs_tuning(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    action = (args.action or "apply").strip().lower()
    if not dry_run:
        require_privileged(f"configure ZFS ARC/L2ARC cache tuning ({action})")

    if action == "shrink-now":
        try:
            res = zb.shrink_arc_before_vm_start(
                target_mb=args.vm_mb,
                daytime_mb=args.daytime_mb,
                env_file=paths.env_file,
                dry_run=dry_run,
            )
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, "action": action, **res, "message": "Shrank ZFS ARC to VM target."}
    if action == "restore-now":
        try:
            res = zb.restore_arc_after_vm_stop(
                daytime_mb=args.daytime_mb,
                env_file=paths.env_file,
                dry_run=dry_run,
            )
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, "action": action, **res, "message": "Restored daytime ZFS ARC target."}

    params = _parse_json_arg(args.params_json, "ZFS tuning parameters JSON")
    if not isinstance(params, dict):
        raise ApiError("VALIDATION_ERROR", "--params-json must be a JSON object.", exit_code=2)

    tune_res: dict[str, Any] = {"commands": [], "params": {}}
    if params:
        try:
            tune_res = zb.apply_zfs_tuning(
                params,
                persist_modprobe=bool(args.persist_modprobe),
                dry_run=dry_run,
            )
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc

    dyn_updated: list[str] = []
    if args.daytime_mb is not None or args.vm_mb is not None:
        if dry_run:
            tune_res.setdefault("commands", []).append(
                f"# update .env: NAS_ZFS_ARC_DAYTIME_MB={args.daytime_mb} NAS_ZFS_ARC_VM_MB={args.vm_mb}"
            )
        elif paths.env_file is not None:
            try:
                save_res = sm.save_storage_paths_config(
                    paths.env_file,
                    zfs_arc_daytime_mb=args.daytime_mb,
                    zfs_arc_vm_mb=args.vm_mb,
                    owner_user=paths.run_as_user,
                )
                dyn_updated = list(save_res.get("updated_keys") or [])
            except sm.StorageError as exc:
                raise _wrap_storage_error(exc) from exc

    return {
        "ok": True,
        "action": action,
        **tune_res,
        "dynamic_arc_updated_keys": dyn_updated,
        "message": tune_res.get("detail") or f"Updated dynamic ARC config ({', '.join(dyn_updated)}).",
    }


def cmd_storage_zfs_setup_stack(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged("provision OpenZFS Gaming NAS stack")
    plan = _parse_json_arg(args.plan_json, "ZFS stack plan JSON")
    if not isinstance(plan, dict):
        raise ApiError("VALIDATION_ERROR", "--plan-json must be a JSON object.", exit_code=2)
    pool_name = str(plan.get("pool_name") or "").strip()
    if not pool_name:
        raise ApiError("VALIDATION_ERROR", "plan_json.pool_name is required.", exit_code=2)
    raw_custom_vdevs = plan.get("custom_vdevs")
    if raw_custom_vdevs is not None and not isinstance(raw_custom_vdevs, list):
        raise ApiError("VALIDATION_ERROR", "plan_json.custom_vdevs must be a list.", exit_code=2)
    if isinstance(raw_custom_vdevs, list):
        for idx, spec in enumerate(raw_custom_vdevs):
            if not isinstance(spec, dict):
                raise ApiError(
                    "VALIDATION_ERROR",
                    f"plan_json.custom_vdevs entry #{idx + 1} must be an object with 'type' and 'devices'.",
                    exit_code=2,
                )

    kwargs = dict(
        use_existing_pool=bool(plan.get("use_existing_pool", False)),
        devices=list(plan.get("devices") or []),
        raid_type=str(plan.get("raid_type") or "raidz1"),
        custom_vdevs=raw_custom_vdevs or None,
        ashift=int(plan.get("ashift", 12)),
        autotrim=str(plan.get("autotrim") or "on"),
        pool_compression=str(plan.get("pool_compression") or "lz4"),
        cache_devices=list(plan.get("cache_devices") or []),
        log_devices=list(plan.get("log_devices") or []),
        special_devices=list(plan.get("special_devices") or []),
        spare_devices=list(plan.get("spare_devices") or []),
        force=bool(plan.get("force", False)),
        wipe_signatures=bool(plan.get("wipe_signatures", False)),
        parent_dataset=str(plan.get("parent_dataset") or ""),
        master_name=str(plan.get("master_name") or "lv_game_master"),
        master_size=str(plan.get("master_size") or "2T"),
        master_sparse=bool(plan.get("master_sparse", True)),
        volblocksize=str(plan.get("volblocksize") or "64k"),
        master_compression=str(plan.get("master_compression") or "lz4"),
        master_sync=str(plan.get("master_sync") or "standard"),
        master_volmode=str(plan.get("master_volmode") or "full"),
        filesystem=str(plan.get("filesystem") or "gpt-ntfs"),
        fs_label=str(plan.get("fs_label") or "Games"),
        ntfs_cluster_size=plan.get("ntfs_cluster_size", 65536),
        init_game_dirs=bool(plan.get("init_game_dirs", True)),
        create_staging_dataset=bool(plan.get("create_staging_dataset", False)),
        staging_dataset_name=str(plan.get("staging_dataset_name") or "steam_staging"),
        staging_mount_point=str(plan.get("staging_mount_point") or "/mnt/steam-staging"),
        staging_quota=str(plan.get("staging_quota") or ""),
        initial_clones=list(plan.get("initial_clones") or []),
        run_as_user=paths.run_as_user,
        save_env_paths=bool(plan.get("save_env_paths", True)),
        env_file=paths.env_file,
        dry_run=dry_run,
    )

    if dry_run:
        try:
            res = zb.setup_zfs_nas_stack(pool_name, **kwargs)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    with _storage_mutation_locks(paths, require_updater_lock=True):
        try:
            res = zb.setup_zfs_nas_stack(pool_name, **kwargs)
        except zb.ZfsError as exc:
            raise _wrap_storage_error(exc) from exc
        if plan.get("initial_clones"):
            _sync_configured_clones_list(paths, tuple(plan["initial_clones"]))
    return {"ok": True, **res, "message": res["detail"]}


def _read_setup_mode_state(paths: ApiPaths) -> dict[str, Any]:
    state_file = paths.setup_mode_state_file
    default: dict[str, Any] = {
        "active": False,
        "state_file": str(state_file),
        "entered_at_iso": None,
        "saved_units": {},
        "stopped_timers": [],
        "stopped_watcher": False,
        "unmounted_paths": [],
        "unexposed_targets": [],
        "deactivated_vgs": [],
        "stopped_md_arrays": [],
        "warnings": [],
    }
    if not state_file.is_file():
        return default
    try:
        parsed = json.loads(state_file.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return default
    if not isinstance(parsed, Mapping):
        return default
    return {**default, **dict(parsed), "state_file": str(state_file)}


def _write_setup_mode_state(paths: ApiPaths, payload: Mapping[str, Any]) -> None:
    sm._atomic_write_text(
        paths.setup_mode_state_file,
        json.dumps(dict(payload), indent=2) + "\n",
        default_mode=0o600,
    )


def _unexport_vg_iscsi_targets(
    paths: ApiPaths,
    vg_name: str,
    disconnect_clients: bool,
) -> tuple[list[str], list[str]]:
    """Deprovision all active LIO/tgt iSCSI targets pointing at any LV inside `vg_name`."""
    deprov_targets: list[str] = []
    deprov_backstores: list[str] = []
    logger = _NullLogger(paths.log_dir)
    try:
        vg_lvs = [
            item
            for item in sm.query_lvs()
            if item.get("vg_name") == vg_name and item.get("role") != "thin-pool"
        ]
        for lv in vg_lvs:
            dep = cs.deprovision_clone_target(
                vg_name,
                lv["lv_name"],
                logger,
                disconnect_clients=disconnect_clients,
            )
            deprov_targets.extend(dep.get("removed_targets") or [])
            deprov_backstores.extend(dep.get("removed_backstores") or [])
    finally:
        logger.close()
    return deprov_targets, deprov_backstores


def cmd_storage_md_create(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"create MD RAID array {args.name}")

    devices = [d.strip() for d in (args.devices or "").split(",") if d.strip()]
    spares = [s.strip() for s in (args.spares or "").split(",") if s.strip()]
    lvm_vg = (args.vg or "").strip()
    lvm_layout = (args.lvm_layout or "none").strip().lower()
    update_env = bool(args.update_env_paths) and lvm_layout in {"thinpool_master", "direct_lv"}

    if dry_run:
        try:
            res = sm.create_md_array(
                args.name,
                devices,
                raid_level=args.raid_level,
                spare_devices=spares,
                chunk_kb=args.chunk_kb,
                metadata=args.metadata,
                wipe_signatures=bool(args.wipe_signatures),
                persist_mdadm_conf=not bool(args.no_persist_conf),
                lvm_layout=lvm_layout,
                lvm_vg_name=lvm_vg,
                pool_name=args.pool_name,
                pool_size=args.pool_size,
                meta_size=args.meta_size,
                lv_name=args.lv_name,
                lv_size=args.lv_size,
                filesystem=args.filesystem,
                fs_label=args.fs_label,
                init_game_dirs=bool(args.init_game_dirs),
                run_as_user=paths.run_as_user,
                save_env_paths=False,
                env_file=paths.env_file,
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        if update_env:
            env_keys = (
                f"NAS_VG={lvm_vg}, NAS_THINPOOL_LV={args.pool_name}, NAS_MASTER_LV={args.lv_name}"
                if lvm_layout == "thinpool_master"
                else f"NAS_VG={lvm_vg}, NAS_MASTER_LV={args.lv_name}"
            )
            res["commands"] = [*res["commands"], f"# Save .env paths: {env_keys}"]
        return {"ok": True, "env_updated": False, **res}

    configured_lvs = _configured_game_lvs(paths)
    touches_game = (
        update_env
        or (
            lvm_vg == paths.vg
            and (
                (args.lv_name or "").strip() in configured_lvs
                or (lvm_layout == "thinpool_master" and (args.pool_name or "").strip() in configured_lvs)
            )
        )
        or any(_device_touches_game_resources(paths, d) for d in [*devices, *spares])
    )
    env_updated = False
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        if touches_game and lvm_vg and lvm_vg == paths.vg:
            _maintenance_guard(paths, f"create MD RAID + VG {paths.vg}")
        try:
            res = sm.create_md_array(
                args.name,
                devices,
                raid_level=args.raid_level,
                spare_devices=spares,
                chunk_kb=args.chunk_kb,
                metadata=args.metadata,
                wipe_signatures=bool(args.wipe_signatures),
                persist_mdadm_conf=not bool(args.no_persist_conf),
                lvm_layout=lvm_layout,
                lvm_vg_name=lvm_vg,
                pool_name=args.pool_name,
                pool_size=args.pool_size,
                meta_size=args.meta_size,
                lv_name=args.lv_name,
                lv_size=args.lv_size,
                filesystem=args.filesystem,
                fs_label=args.fs_label,
                init_game_dirs=bool(args.init_game_dirs),
                run_as_user=paths.run_as_user,
                save_env_paths=False,
                env_file=paths.env_file,
                dry_run=False,
            )
            if update_env and paths.env_file is not None:
                sm.save_storage_paths_config(
                    paths.env_file,
                    vg=lvm_vg,
                    thinpool_lv=args.pool_name if lvm_layout == "thinpool_master" else None,
                    master_lv=args.lv_name,
                    owner_user=paths.run_as_user,
                )
                env_updated = True
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc

    return {"ok": True, "env_updated": env_updated, **res}


def cmd_storage_md_manage(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"manage MD RAID array {args.device}")

    if dry_run:
        try:
            res = sm.manage_md_array(
                args.device,
                action=args.action,
                member_device=args.member,
                raid_devices=args.raid_devices,
                wipe_signatures=bool(args.wipe_signatures),
                dry_run=True,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc
        return {"ok": True, **res}

    touches_game = _md_touches_game_resources(paths, args.device) or (
        bool(args.member) and _device_touches_game_resources(paths, args.member)
    )
    with _storage_mutation_locks(paths, require_updater_lock=touches_game):
        try:
            res = sm.manage_md_array(
                args.device,
                action=args.action,
                member_device=args.member,
                raid_devices=args.raid_devices,
                wipe_signatures=bool(args.wipe_signatures),
                dry_run=False,
            )
        except sm.StorageError as exc:
            raise _wrap_storage_error(exc) from exc

    return {"ok": True, **res}


def cmd_storage_md_delete(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    unmount_non_system = bool(args.unmount_non_system)
    remove_upper_vg = bool(args.remove_upper_vg)
    force_remove_lvs = bool(args.force_remove_lvs)
    unexport_iscsi = bool(args.unexport_iscsi)
    disconnect_clients = bool(args.disconnect_clients)
    zero_superblocks = not bool(args.keep_superblocks)
    update_conf = not bool(args.keep_mdadm_conf)

    if not dry_run:
        require_privileged(f"delete MD RAID array {args.device}")

    storage_lock: nc.ExclusiveLock | None = None
    updater_lock: nc.ExclusiveLock | None = None
    deprov_targets: list[str] = []
    deprov_backstores: list[str] = []

    if not dry_run:
        storage_lock = _acquire_storage_lock_or_raise(paths)

    removed_vg = ""
    try:
        pre_res = sm.delete_md_array(
            args.device,
            unmount_non_system=unmount_non_system,
            remove_upper_vg=remove_upper_vg,
            force_remove_lvs=force_remove_lvs,
            zero_superblocks=zero_superblocks,
            update_mdadm_conf=update_conf,
            assume_unexported_for_dry_run=unexport_iscsi,
            dry_run=True,
        )
        upper_vg = str(pre_res.get("removed_vg") or "")
        if not dry_run and _md_touches_game_resources(paths, args.device, upper_vg):
            units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
            _check_busy_or_raise(paths, units)
            updater_lock = _acquire_exclusive_lock_or_raise(paths)
        if not dry_run and upper_vg and upper_vg == paths.vg:
            _maintenance_guard(paths, f"delete MD array {args.device} holding VG {upper_vg}")
            vm_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
            if not nc.is_vm_quiescent_state(vm_state):
                raise ApiError(
                    "VM_RUNNING",
                    f"Stop VM '{paths.vm_name}' (currently {vm_state}) before deleting MD array backing VG '{upper_vg}'.",
                )
        if not dry_run and upper_vg and unexport_iscsi:
            dt, db = _unexport_vg_iscsi_targets(paths, upper_vg, disconnect_clients)
            deprov_targets.extend(dt)
            deprov_backstores.extend(db)

        res = sm.delete_md_array(
            args.device,
            unmount_non_system=unmount_non_system,
            remove_upper_vg=remove_upper_vg,
            force_remove_lvs=force_remove_lvs,
            zero_superblocks=zero_superblocks,
            update_mdadm_conf=update_conf,
            assume_unexported_for_dry_run=unexport_iscsi,
            dry_run=dry_run,
        )
        removed_vg = str(res.get("removed_vg") or "")
        if not dry_run and removed_vg == paths.vg:
            paths.master_lio_backup.unlink(missing_ok=True)
    except sm.StorageError as exc:
        raise _wrap_storage_error(exc) from exc
    except nc.SafetyAbortError as exc:
        raise ApiError("SAFETY_ABORT", str(exc)) from exc
    finally:
        if updater_lock is not None:
            updater_lock.release()
        if storage_lock is not None:
            storage_lock.release()

    if dry_run and unexport_iscsi:
        res["commands"] = [
            f"# Unexport any LIO/tgt iSCSI targets using {args.device}",
            *res["commands"],
        ]

    return {
        "ok": True,
        "removed_targets": deprov_targets,
        "removed_backstores": deprov_backstores,
        **res,
    }


def cmd_storage_delete_ptable(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    dry_run = bool(args.dry_run)
    detach_raid_member = bool(args.detach_raid_member)
    force_stop_array = bool(args.force_stop_array)
    unmount_non_system = bool(args.unmount_non_system)
    unexport_iscsi = bool(args.unexport_iscsi)
    disconnect_clients = bool(args.disconnect_clients)

    if not dry_run:
        require_privileged(f"delete partition table on {args.device}")

    storage_lock: nc.ExclusiveLock | None = None
    updater_lock: nc.ExclusiveLock | None = None
    deprov_targets: list[str] = []
    deprov_backstores: list[str] = []
    if not dry_run:
        storage_lock = _acquire_storage_lock_or_raise(paths)

    try:
        pre_res = sm.delete_disk_partition_table(
            args.device,
            detach_raid_member=detach_raid_member,
            force_stop_array=force_stop_array,
            unmount_non_system=unmount_non_system,
            assume_unexported_for_dry_run=unexport_iscsi,
            dry_run=True,
        )
        affected_vgs = list(pre_res.get("removed_vgs") or [])
        if not dry_run and (
            _device_touches_game_resources(paths, args.device)
            or any(_vg_touches_game_resources(paths, vgn) for vgn in affected_vgs)
        ):
            units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
            _check_busy_or_raise(paths, units)
            updater_lock = _acquire_exclusive_lock_or_raise(paths)
        if not dry_run and paths.vg in affected_vgs:
            _maintenance_guard(paths, f"delete partition table on {args.device} holding VG {paths.vg}")
            vm_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
            if not nc.is_vm_quiescent_state(vm_state):
                raise ApiError(
                    "VM_RUNNING",
                    f"Stop VM '{paths.vm_name}' (currently {vm_state}) before tearing down VG '{paths.vg}'.",
                )
        if not dry_run and unexport_iscsi and force_stop_array:
            for vgn in affected_vgs:
                dt, db = _unexport_vg_iscsi_targets(paths, vgn, disconnect_clients)
                deprov_targets.extend(dt)
                deprov_backstores.extend(db)

        res = sm.delete_disk_partition_table(
            args.device,
            detach_raid_member=detach_raid_member,
            force_stop_array=force_stop_array,
            unmount_non_system=unmount_non_system,
            assume_unexported_for_dry_run=unexport_iscsi,
            dry_run=dry_run,
        )
        if not dry_run and paths.vg in (res.get("removed_vgs") or []):
            paths.master_lio_backup.unlink(missing_ok=True)
    except sm.StorageError as exc:
        raise _wrap_storage_error(exc) from exc
    except nc.SafetyAbortError as exc:
        raise ApiError("SAFETY_ABORT", str(exc)) from exc
    finally:
        if updater_lock is not None:
            updater_lock.release()
        if storage_lock is not None:
            storage_lock.release()

    if dry_run and unexport_iscsi and pre_res.get("removed_vgs"):
        res["commands"] = [
            f"# Unexport any LIO/tgt iSCSI targets for VG(s): {', '.join(pre_res['removed_vgs'])}",
            *res["commands"],
        ]

    return {
        "ok": True,
        "removed_targets": deprov_targets,
        "removed_backstores": deprov_backstores,
        **res,
    }


def _collect_setup_mode_non_system_mounts(paths: ApiPaths) -> list[dict[str, str]]:
    """List non-OS host mountpoints holding disks/LVs/MD arrays, sorted deepest first."""
    proc_mounts = sm.parse_proc_mounts()
    norm_master_dir = os.path.normpath(str(paths.mount_dir))
    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    for m in proc_mounts:
        dev = str(m.get("device") or "").strip()
        mp = str(m.get("mountpoint") or "").strip()
        fs = str(m.get("fstype") or "").strip().lower()
        if not mp or not dev.startswith("/dev/") or fs in sm._PSEUDO_FS_TYPES:
            continue
        if sm._is_protected_mount(mp) or any(
            mp.startswith(p)
            for p in ("/dev/", "/proc/", "/sys/", "/run/", "/tmp/", "/home/", "/root/", "/opt/")
        ):
            continue
        norm_mp = os.path.normpath(mp)
        if norm_mp in seen:
            continue
        seen.add(norm_mp)
        entries.append(
            {
                "device": dev,
                "mountpoint": norm_mp,
                "fstype": fs,
                "is_incus_pool": "true" if sm._is_incus_pool_mount(norm_mp) else "false",
                "is_master_dir": "true" if norm_mp == norm_master_dir else "false",
            }
        )
    entries.sort(key=lambda item: len(item["mountpoint"]), reverse=True)
    return entries


def cmd_storage_setup_mode(paths: ApiPaths, args: argparse.Namespace) -> dict[str, Any]:
    action = (args.action or "").strip().lower()
    if action == "status":
        return {"ok": True, "setup_mode": _read_setup_mode_state(paths)}
    if action not in {"enter", "exit"}:
        raise ApiError("VALIDATION_ERROR", f"Unsupported setup mode action: {action!r}.", exit_code=2)

    dry_run = bool(args.dry_run)
    if not dry_run:
        require_privileged(f"{action} NAS Setup Mode")

    units = query_systemd_units(ALL_STATUS_UNITS, paths.systemd_dir)
    prev_state = _read_setup_mode_state(paths)

    if action == "exit":
        if not prev_state.get("active"):
            return {
                "ok": True,
                "action": "exit",
                "dry_run": dry_run,
                "commands": [],
                "setup_mode": prev_state,
                "message": "Setup Mode is not currently active.",
            }
        restore_arrays = bool(args.restore_arrays)
        saved_units = prev_state.get("saved_units") or {}
        if not isinstance(saved_units, Mapping):
            saved_units = {}

        commands: list[str] = []
        units_to_restore: list[tuple[str, bool, bool]] = []
        for unit_name, u_meta in saved_units.items():
            if not isinstance(u_meta, Mapping):
                continue
            was_enabled = bool(u_meta.get("was_enabled"))
            was_running = bool(u_meta.get("was_running"))
            if not was_enabled and not was_running:
                continue
            unit_info = units.get(unit_name) or {}
            if not unit_info.get("installed") and not (paths.systemd_dir / unit_name).is_file():
                continue
            if was_enabled:
                commands.append(sm.format_cmd(["systemctl", "enable", "--now", unit_name]))
            else:
                commands.append(sm.format_cmd(["systemctl", "start", unit_name]))
            units_to_restore.append((unit_name, was_enabled, was_running))

        if restore_arrays:
            if shutil.which("mdadm") or dry_run:
                commands.append(sm.format_cmd(["mdadm", "--assemble", "--scan"]))
            if shutil.which("vgchange") or dry_run:
                commands.append(sm.format_cmd(["vgchange", "-ay"]))
            commands.append(sm.format_cmd(["mount", "-a"]))

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "action": "exit",
                "restored_units": [u[0] for u in units_to_restore],
                "restore_arrays": restore_arrays,
                "commands": commands,
                "setup_mode": prev_state,
                "detail": f"Dry-run preview to exit Setup Mode and restore {len(units_to_restore)} schedule/watcher unit(s).",
            }

        restored: list[str] = []
        warnings: list[str] = []
        with _storage_mutation_locks(paths, require_updater_lock=True, units=units):
            if restore_arrays:
                if shutil.which("mdadm"):
                    r_md = nc.run_capture(["mdadm", "--assemble", "--scan"], timeout=60)
                    if r_md.returncode != 0 and (r_md.stderr or "").strip():
                        warnings.append(f"mdadm --assemble --scan: {r_md.stderr.strip()}")
                if shutil.which("vgchange"):
                    r_vg = nc.run_capture(["vgchange", "-ay"], timeout=60)
                    if r_vg.returncode != 0 and (r_vg.stderr or "").strip():
                        warnings.append(f"vgchange -ay: {r_vg.stderr.strip()}")
                r_mnt = nc.run_capture(["mount", "-a"], timeout=60)
                if r_mnt.returncode != 0 and (r_mnt.stderr or "").strip():
                    warnings.append(f"mount -a: {r_mnt.stderr.strip()}")

            for unit_name, was_enabled, _was_running in units_to_restore:
                cmd = (
                    ["systemctl", "enable", "--now", unit_name]
                    if was_enabled
                    else ["systemctl", "start", unit_name]
                )
                r_u = nc.run_capture(cmd, timeout=30)
                if r_u.returncode == 0:
                    restored.append(unit_name)
                else:
                    detail = (r_u.stderr or r_u.stdout or f"exit {r_u.returncode}").strip()
                    warnings.append(f"Could not restore {unit_name}: {detail}")

            paths.setup_mode_state_file.unlink(missing_ok=True)

        next_state = _read_setup_mode_state(paths)
        return {
            "ok": True,
            "dry_run": False,
            "action": "exit",
            "restored_units": restored,
            "warnings": warnings,
            "commands": commands,
            "setup_mode": next_state,
            "message": (
                f"Exited Setup Mode (restored {len(restored)} unit(s))"
                + (f" with {len(warnings)} warning(s)." if warnings else ".")
            ),
        }

    # action == "enter"
    if not dry_run:
        _check_busy_or_raise(paths, units)

    disconnect_clients = bool(args.disconnect_clients)
    stop_vm = bool(args.stop_vm)
    release_arrays = bool(args.release_arrays)

    managed_units = [*TARGET_TIMER_UNITS.values(), LEGACY_TIMER_UNIT, WATCHER_SERVICE_UNIT]
    timers_to_stop: list[str] = []
    watcher_to_stop = False
    units_to_stop: list[tuple[str, bool, bool]] = []  # (unit, is_enabled, is_running)
    prior_saved = prev_state.get("saved_units") if (prev_state.get("active") and isinstance(prev_state.get("saved_units"), Mapping)) else {}
    saved_units: dict[str, dict[str, bool]] = {
        k: dict(v) for k, v in prior_saved.items() if isinstance(v, Mapping)
    }
    for u_name in managed_units:
        u_info = units.get(u_name) or {}
        if not u_info.get("installed"):
            continue
        is_enabled = bool(u_info.get("enabled"))
        is_running = bool(u_info.get("running"))
        if u_name not in saved_units:
            saved_units[u_name] = {"was_enabled": is_enabled, "was_running": is_running}
        if is_enabled or is_running:
            units_to_stop.append((u_name, is_enabled, is_running))
            if u_name == WATCHER_SERVICE_UNIT:
                watcher_to_stop = True
            else:
                timers_to_stop.append(u_name)

    vm_state = nc.get_incus_vm_state(paths.vm_name, paths.run_as_user)
    vm_needs_stop = not nc.is_vm_quiescent_state(vm_state)
    if vm_needs_stop and not stop_vm:
        raise ApiError(
            "VM_RUNNING",
            f"Windows Updater VM '{paths.vm_name}' is currently {vm_state}.",
            "Enable 'Stop Windows Updater VM' or shut down the VM before entering Setup Mode.",
        )

    clones = _configured_clones(paths)
    maint_cfg = _maintenance_config(paths)
    maint_targets = mm.managed_targets(paths.vg, clones, paths.maintenance_state_dir)

    warnings: list[str] = []
    try:
        master_iscsi = _call_cs_with_backend(
            cs.get_master_iscsi_status,
            paths.vg,
            paths.master_lv,
            storage_backend=paths.storage_backend,
            backup_file=paths.master_lio_backup,
        )
    except Exception as exc:
        warnings.append(f"Could not inspect master iSCSI status: {exc}")
        master_iscsi = {"exposed": False, "active_sessions": [], "targets": []}

    try:
        clone_statuses = _call_cs_with_backend(
            cs.get_clone_serving_statuses,
            paths.vg,
            clones,
            storage_backend=paths.storage_backend,
        )
    except Exception as exc:
        warnings.append(f"Could not inspect clone iSCSI status: {exc}")
        clone_statuses = {}

    busy_clients: list[str] = []
    if master_iscsi.get("active_sessions"):
        busy_clients.append(paths.master_lv)
    clones_to_unexpose: list[str] = []
    for c in clones:
        st = clone_statuses.get(c)
        if st is None:
            continue
        if st.active_sessions or st.state == cs.CLONE_STATE_ACTIVE:
            busy_clients.append(c)
        if st.targets or st.backend in {"lio", "tgt"} or st.lv_open:
            clones_to_unexpose.append(c)

    if busy_clients and not disconnect_clients:
        raise ApiError(
            "CLIENTS_CONNECTED",
            f"Active iSCSI client session(s) detected on: {', '.join(busy_clients)}.",
            "Enable 'Force disconnect active iSCSI clients' or shut down client PCs first.",
        )

    master_needs_unexpose = bool(master_iscsi.get("exposed"))
    maint_mountpoints: set[str] = set()
    for mt in maint_targets:
        st_m = mm._load_state(mt, maint_cfg)
        mp_m = str((st_m or {}).get("mount_dir") or mm.target_mount_dir(mt, maint_cfg))
        if mp_m:
            maint_mountpoints.add(os.path.normpath(mp_m))
    non_sys_mounts = [
        m for m in _collect_setup_mode_non_system_mounts(paths)
        if os.path.normpath(str(m.get("mountpoint") or "")) not in maint_mountpoints
    ]

    inv_for_release: dict[str, Any] = {}
    vgs_to_deactivate: list[str] = []
    md_arrays_to_stop: list[str] = []
    if release_arrays:
        inv_for_release = sm.collect_storage_inventory(
            env_file=paths.env_file, watcher_config=paths.watcher_config
        )
        for vg in inv_for_release.get("vgs") or []:
            if not vg.get("protected") and vg.get("vg_active", True):
                vgs_to_deactivate.append(str(vg["vg_name"]))
        # Stop outer nested MD arrays before inner member arrays
        md_list = [m for m in (inv_for_release.get("md_arrays") or []) if not m.get("protected")]
        outer_first = [m["name"] for m in md_list if not m.get("is_nested_member")]
        inner_next = [m["name"] for m in md_list if m.get("is_nested_member")]
        md_arrays_to_stop = [*outer_first, *inner_next]

    commands: list[str] = []
    for u_name, is_enabled, _is_running in units_to_stop:
        if is_enabled:
            commands.append(sm.format_cmd(["systemctl", "disable", "--now", u_name]))
        else:
            commands.append(sm.format_cmd(["systemctl", "stop", u_name]))
    if vm_needs_stop and stop_vm:
        vm_cmd, _ = nc.build_user_command(["incus", "stop", paths.vm_name], run_as_user=paths.run_as_user)
        commands.append(sm.format_cmd(vm_cmd))
    for mt in maint_targets:
        commands.append(f"# Teardown maintenance mount {mt} without restoring iSCSI exports")
    if master_needs_unexpose:
        commands.append(f"# Unexpose master LIO iSCSI target for {paths.vg}/{paths.master_lv} (backup kept)")
    for c in clones_to_unexpose:
        commands.append(f"# Unexpose clone iSCSI target for {paths.vg}/{c}")
    for m_entry in non_sys_mounts:
        commands.append(sm.format_cmd(["umount", m_entry["mountpoint"]]))
    if release_arrays:
        for vgn in vgs_to_deactivate:
            commands.append(sm.format_cmd(["vgchange", "-an", vgn]))
        for mdn in md_arrays_to_stop:
            commands.append(sm.format_cmd(["mdadm", "--stop", mdn]))

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": "enter",
            "timers_to_stop": timers_to_stop,
            "watcher_to_stop": watcher_to_stop,
            "vm_to_stop": paths.vm_name if (vm_needs_stop and stop_vm) else None,
            "maintenance_to_unmount": list(maint_targets),
            "iscsi_to_unexpose": ([paths.master_lv] if master_needs_unexpose else []) + clones_to_unexpose,
            "mounts_to_unmount": [m["mountpoint"] for m in non_sys_mounts],
            "vgs_to_deactivate": vgs_to_deactivate,
            "md_arrays_to_stop": md_arrays_to_stop,
            "warnings": warnings,
            "commands": commands,
            "detail": (
                f"Dry-run preview for Setup Mode: stop {len(units_to_stop)} unit(s), "
                f"unexpose {len(clones_to_unexpose) + (1 if master_needs_unexpose else 0)} iSCSI target(s), "
                f"unmount {len(maint_targets) + len(non_sys_mounts)} filesystem(s)."
            ),
        }

    with _storage_mutation_locks(paths, require_updater_lock=True, units=units):
        logger = _NullLogger(paths.log_dir)
        stopped_units_actual: list[str] = list(prev_state.get("stopped_timers") or []) if prev_state.get("active") else []
        unmounted_paths: list[str] = list(prev_state.get("unmounted_paths") or []) if prev_state.get("active") else []
        unexposed_targets: list[str] = list(prev_state.get("unexposed_targets") or []) if prev_state.get("active") else []
        deactivated_vgs: list[str] = list(prev_state.get("deactivated_vgs") or []) if prev_state.get("active") else []
        stopped_mds: list[str] = list(prev_state.get("stopped_md_arrays") or []) if prev_state.get("active") else []

        state_written = False

        def _build_setup_state() -> dict[str, Any]:
            watcher_stopped_flag = bool(
                (saved_units.get(WATCHER_SERVICE_UNIT) or {}).get("was_running")
                or (saved_units.get(WATCHER_SERVICE_UNIT) or {}).get("was_enabled")
                or watcher_to_stop
            )
            return {
                "active": True,
                "entered_at_iso": datetime.now().astimezone().isoformat(timespec="seconds"),
                "saved_units": saved_units,
                "stopped_timers": stopped_units_actual,
                "stopped_watcher": watcher_stopped_flag,
                "unmounted_paths": unmounted_paths,
                "unexposed_targets": unexposed_targets,
                "deactivated_vgs": deactivated_vgs,
                "stopped_md_arrays": stopped_mds,
                "warnings": warnings,
            }

        try:
            # A. Stop & disable timers + watcher first so nothing re-triggers mid-teardown
            for u_name, is_enabled, _is_running in units_to_stop:
                u_cmd = ["systemctl", "disable", "--now", u_name] if is_enabled else ["systemctl", "stop", u_name]
                r_u = nc.run_capture(u_cmd, timeout=30)
                if r_u.returncode == 0:
                    if u_name != WATCHER_SERVICE_UNIT and u_name not in stopped_units_actual:
                        stopped_units_actual.append(u_name)
                else:
                    warnings.append(f"Failed to stop {u_name}: {(r_u.stderr or r_u.stdout).strip()}")

            # B. Stop Updater VM if requested and still running
            if vm_needs_stop and stop_vm:
                vm_cmd, vm_env = nc.build_user_command(["incus", "stop", paths.vm_name], run_as_user=paths.run_as_user)
                r_vm = nc.run_capture(vm_cmd, env=vm_env, timeout=120)
                if r_vm.returncode != 0:
                    vm_force_cmd, vm_env = nc.build_user_command(["incus", "stop", "--force", paths.vm_name], run_as_user=paths.run_as_user)
                    r_vm_f = nc.run_capture(vm_force_cmd, env=vm_env, timeout=60)
                    if r_vm_f.returncode != 0:
                        raise ApiError(
                            "VM_ERROR",
                            f"Unable to stop VM '{paths.vm_name}': {(r_vm_f.stderr or r_vm_f.stdout).strip()}",
                        )

            # C. Unmount managed maintenance mounts WITHOUT restoring iSCSI exports
            #    (Invoke _teardown_state directly since we already hold paths.lock_file.)
            for mt in maint_targets:
                try:
                    st = mm._load_state(mt, maint_cfg)
                    if st is not None:
                        mm._teardown_state(mt, maint_cfg, st, logger, restore_exports=False)
                        mp_str = str(st.get("mount_dir") or mm.target_mount_dir(mt, maint_cfg))
                        if mp_str not in unmounted_paths:
                            unmounted_paths.append(mp_str)
                except Exception as exc:
                    warnings.append(f"Maintenance unmount {mt} failed: {exc}")

            # D. Unexpose master (saving LIO backup) and clone iSCSI targets
            if master_needs_unexpose:
                serving_cfg = cs.ServingConfig(
                    vg=paths.vg,
                    master_lv=paths.master_lv,
                    clones=clones,
                    mount_dir=paths.mount_dir,
                    vm_name=paths.vm_name,
                    run_as_user=paths.run_as_user,
                    storage_backend=paths.storage_backend,
                )
                try:
                    u_res = cs.unexpose_master_lio(
                        serving_cfg, logger, backup_file=paths.master_lio_backup
                    )
                    if u_res.get("changed") and paths.master_lv not in unexposed_targets:
                        unexposed_targets.append(paths.master_lv)
                except Exception as exc:
                    warnings.append(f"Master LIO unexpose: {exc}")

            for c in clones_to_unexpose:
                try:
                    dep = cs.deprovision_clone_target(
                        paths.vg, c, logger, disconnect_clients=disconnect_clients
                    )
                    if (dep.get("removed_targets") or dep.get("removed_backstores")) and c not in unexposed_targets:
                        unexposed_targets.append(c)
                except Exception as exc:
                    warnings.append(f"Clone {c} unexpose: {exc}")

            # E. Unmount all remaining non-system host mounts (deepest first),
            #    re-reading /proc/mounts after Step C so already-unmounted
            #    maintenance mountpoints do not fail umount or mark VGs busy.
            remaining_non_sys_mounts = _collect_setup_mode_non_system_mounts(paths)
            busy_mount_devs: set[str] = set()
            for m_entry in remaining_non_sys_mounts:
                mp = m_entry["mountpoint"]
                r_um = nc.run_capture(["umount", mp], timeout=60)
                if r_um.returncode == 0:
                    if mp not in unmounted_paths:
                        unmounted_paths.append(mp)
                else:
                    detail = (r_um.stderr or r_um.stdout or f"exit {r_um.returncode}").strip()
                    if m_entry["is_incus_pool"] == "true":
                        warnings.append(
                            f"Mount {mp} (Incus storage pool) is still busy ({detail}); stop Incus pool consumers if you plan to wipe its array."
                        )
                    else:
                        warnings.append(f"Could not unmount {mp}: {detail}")
                    busy_mount_devs.add(m_entry["device"])

            # Detach any leftover kpartx DM mappings on master/clones
            for lv_name in (paths.master_lv, *clones):
                uag.detach_kpartx_maps(
                    nc.volume_dev_path(paths.vg, lv_name, backend=paths.storage_backend)
                )
            nc.udev_settle()

            # F. Optionally deactivate idle non-OS VGs and stop idle non-OS MD arrays
            if release_arrays:
                vg_by_name = {v["vg_name"]: v for v in (inv_for_release.get("vgs") or [])}
                lvs_all = list(inv_for_release.get("lvs") or [])
                for vgn in vgs_to_deactivate:
                    vg_still_busy = False
                    for lv in lvs_all:
                        if lv.get("vg_name") == vgn:
                            lv_ids = nc.clone_dev_identities(vgn, lv["lv_name"])
                            if any(nc.canonical_dev_identities(bd) & lv_ids for bd in busy_mount_devs):
                                vg_still_busy = True
                                break
                    if vg_still_busy:
                        warnings.append(f"Skipped deactivating VG {vgn} because a mount on it remained busy.")
                        continue
                    r_vg = nc.run_capture(["vgchange", "-an", vgn], timeout=60)
                    if r_vg.returncode == 0:
                        if vgn not in deactivated_vgs:
                            deactivated_vgs.append(vgn)
                    else:
                        warnings.append(f"vgchange -an {vgn}: {(r_vg.stderr or r_vg.stdout).strip()}")

                for mdn in md_arrays_to_stop:
                    r_md = nc.run_capture(["mdadm", "--stop", mdn], timeout=60)
                    if r_md.returncode == 0:
                        if mdn not in stopped_mds:
                            stopped_mds.append(mdn)
                    else:
                        warnings.append(f"mdadm --stop {mdn}: {(r_md.stderr or r_md.stdout).strip()}")
                nc.udev_settle()

            new_state = _build_setup_state()
            _write_setup_mode_state(paths, new_state)
            state_written = True
        except BaseException as exc:
            if not state_written:
                warnings.append(f"Setup Mode enter interrupted: {exc}")
                try:
                    _write_setup_mode_state(paths, _build_setup_state())
                    state_written = True
                except OSError:
                    pass
            raise
        finally:
            if not state_written:
                try:
                    _write_setup_mode_state(paths, _build_setup_state())
                except OSError:
                    pass
            logger.close()

    return {
        "ok": True,
        "dry_run": False,
        "action": "enter",
        "stopped_timers": stopped_units_actual,
        "stopped_watcher": bool(new_state["stopped_watcher"]),
        "unmounted_paths": unmounted_paths,
        "unexposed_targets": unexposed_targets,
        "deactivated_vgs": deactivated_vgs,
        "stopped_md_arrays": stopped_mds,
        "warnings": warnings,
        "commands": commands,
        "setup_mode": _read_setup_mode_state(paths),
        "message": (
            f"Setup Mode active: stopped {len(stopped_units_actual)} schedule timer(s), "
            f"unexposed {len(unexposed_targets)} target(s), unmounted {len(unmounted_paths)} path(s)"
            + (f" ({len(warnings)} warning(s))" if warnings else "")
            + "."
        ),
    }


# ---------------------------------------------------------------------------
# CLI Argument Parsing & Dispatch
# ---------------------------------------------------------------------------


class _CockpitArgumentParser(argparse.ArgumentParser):
    """ArgumentParser raising ApiError so `--cockpit` returns JSON even on parse errors."""

    def error(self, message: str) -> None:
        raise ApiError("VALIDATION_ERROR", message, exit_code=2)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = _CockpitArgumentParser(
        description="Structured JSON backend CLI for the NAS Game Updater Cockpit plugin."
    )
    parser.add_argument(
        "--cockpit",
        action="store_true",
        help="Always exit 0 after printing JSON for handled errors so Cockpit parses stdout cleanly",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("status", help="Return full system, clone, schedule, and watcher JSON status")

    p_val = subparsers.add_parser("validate-times", help="Validate and render schedule update times")
    p_val.add_argument("--times", required=True, help="Comma-separated update times (24h or AM/PM)")

    p_val_int = subparsers.add_parser(
        "validate-interval", help="Validate and render an interval schedule"
    )
    p_val_int.add_argument(
        "--minutes", required=True, help="Interval in minutes or hours (e.g. 10, 15m, 1h)"
    )

    p_sched = subparsers.add_parser("save-schedule", help="Update schedule config or manage timer unit")
    p_sched.add_argument(
        "--target",
        choices=SCHEDULE_TARGETS,
        default=None,
        help="Schedule target (vm, steam, hoyo, garena)",
    )
    p_sched.add_argument(
        "--mode",
        choices=("interval", "daily"),
        default=None,
        help="Schedule mode for garena target ('interval' or 'daily')",
    )
    p_sched.add_argument("--times", default=None, help="Comma-separated local update times (vm or garena daily)")
    p_sched.add_argument(
        "--interval",
        default=None,
        help="Check interval for steam, hoyo, or garena (garena accepts any integer 1..10080 minutes)",
    )
    p_sched.add_argument(
        "--auto-refresh-clones",
        default=None,
        help="Whether to refresh idle clones after updates (true/false)",
    )
    p_sched.add_argument(
        "--action",
        choices=("save", "install", "enable", "disable", "remove"),
        default="save",
        help="Schedule action (default: save)",
    )

    p_watch = subparsers.add_parser("save-watcher", help="Update watcher config or manage watcher service")
    p_watch.add_argument("--disconnect-delay", default=None, help="Seconds disconnected before refresh (>= 0)")
    p_watch.add_argument("--poll-interval", default=None, help="Seconds between iSCSI polls (> 0)")
    p_watch.add_argument("--lock-retry-interval", default=None, help="Seconds between lock retries (> 0)")
    p_watch.add_argument("--clones", default=None, help="Comma-separated LV clone names")
    p_watch.add_argument(
        "--action",
        choices=("save", "install", "start", "stop", "restart", "enable", "disable", "remove"),
        default="save",
        help="Watcher action (default: save)",
    )

    p_update = subparsers.add_parser("force-update", help="Launch an immediate asynchronous game update run")
    p_update.add_argument("--only", default=None, help="Comma-separated phases: hoyo,steam,garena,fco,clones")
    p_update.add_argument("--fco-backend", default=None, choices=("vm", "wine"), help="Override legacy FCO backend (vm or wine)")
    refresh_grp = p_update.add_mutually_exclusive_group()
    refresh_grp.add_argument(
        "--refresh-clones",
        dest="refresh_clones",
        action="store_const",
        const=True,
        default=None,
        help="Force post-update idle-clone refresh",
    )
    refresh_grp.add_argument(
        "--no-refresh-clones",
        dest="refresh_clones",
        action="store_const",
        const=False,
        help="Skip post-update idle-clone refresh",
    )
    p_update.add_argument("--dry-run", action="store_true", help="Run update orchestrator in --dry-run mode")
    p_update.add_argument("--no-fstrim", action="store_true", help="Skip fstrim before unmounting")
    p_update.add_argument(
        "--no-refresh-on-error",
        action="store_true",
        help="Skip clone refresh if an updater reports an error",
    )

    p_refresh = subparsers.add_parser("force-refresh", help="Launch an immediate asynchronous idle-clone refresh")
    p_refresh.add_argument("--clones", default=None, help="Comma-separated clone LV names (default: configured)")
    p_refresh.add_argument("--dry-run", action="store_true", help="Run refresh_clones.py in --dry-run mode")

    p_cc_state = subparsers.add_parser(
        "clone-changes", help="Read per-clone review protection, hold, and report summaries"
    )
    p_cc_state.add_argument("--clone", default=None, help="Optional single clone LV name")

    p_cc_report = subparsers.add_parser(
        "clone-changes-report", help="Read the full change report for one clone"
    )
    p_cc_report.add_argument("--clone", required=True)

    p_cc_protect = subparsers.add_parser(
        "set-clone-protection", help="Enable/disable the per-clone review hold switch"
    )
    p_cc_protect.add_argument("--clone", required=True)
    p_cc_protect.add_argument("--enabled", required=True, help="true or false")

    p_cc_auto = subparsers.add_parser(
        "set-clone-auto-merge",
        help="Enable/disable automatic whitelist merge after a client disconnects",
    )
    p_cc_auto.add_argument("--clone", required=True)
    p_cc_auto.add_argument("--enabled", required=True, help="true or false")

    p_cc_wl = subparsers.add_parser(
        "clone-whitelist", help="Read the editable auto-merge whitelist"
    )

    p_cc_wl_set = subparsers.add_parser(
        "set-clone-whitelist", help="Replace or reset the auto-merge whitelist"
    )
    p_cc_wl_set.add_argument(
        "--entry",
        action="append",
        default=[],
        dest="entry",
        help="Clone-relative file or folder to allow (repeatable)",
    )
    p_cc_wl_set.add_argument(
        "--reset",
        action="store_true",
        help="Reset the whitelist to the built-in defaults",
    )
    p_cc_wl_set.add_argument(
        "--smart-options-json",
        default=None,
        help="Optional JSON object overriding smart auto-merge policy flags/exclusions",
    )

    subparsers.add_parser(
        "clone-master-state",
        help="Read master generation and per-game scope merge watermarks",
    )

    subparsers.add_parser(
        "win-redirects",
        help="Read configured Windows mklink /J config & shader-cache redirects",
    )

    p_wr_set = subparsers.add_parser(
        "set-win-redirects",
        help="Replace or reset Windows config & shader-cache redirects",
    )
    p_wr_set.add_argument(
        "--entries-stdin",
        action="store_true",
        help="Read JSON array of redirect objects from stdin",
    )
    p_wr_set.add_argument(
        "--reset",
        action="store_true",
        help="Reset redirects to built-in defaults",
    )

    p_wr_scripts = subparsers.add_parser(
        "win-redirect-scripts",
        help="Generate Windows master mklink /J and client C:\\GameData bootstrap scripts",
    )
    p_wr_scripts.add_argument(
        "--drive",
        default="E:",
        help="Windows game drive letter (default: E:)",
    )

    p_cc_scan = subparsers.add_parser(
        "scan-clone-changes", help="Scan a clone read-only for changed game assets"
    )
    p_cc_scan.add_argument("--clone", required=True)
    p_cc_scan.add_argument("--roots", default=None, help="Comma-separated clone-relative scan roots")

    p_cc_cancel = subparsers.add_parser(
        "cancel-scan-clone-changes", help="Request that a running clone scan stop"
    )
    p_cc_cancel.add_argument("--clone", required=True)

    p_cc_merge = subparsers.add_parser(
        "merge-clone-changes", help="Safely merge selected scanned files into master"
    )
    p_cc_merge.add_argument("--clone", required=True)
    p_cc_merge.add_argument(
        "--path",
        action="append",
        default=[],
        dest="paths",
        help="Selected file or folder path (repeatable)",
    )
    p_cc_merge.add_argument(
        "--paths-stdin",
        action="store_true",
        help="Read selected file/folder paths from stdin (JSON array or newline-delimited)",
    )

    p_cc_discard = subparsers.add_parser(
        "discard-clone-changes", help="Clear the review hold and refresh the clone"
    )
    p_cc_discard.add_argument("--clone", required=True)

    subparsers.add_parser("list-logs", help="List available timestamped run logs")

    p_read = subparsers.add_parser("read-log", help="Read tail of a specific log file")
    p_read.add_argument("--name", required=True, help="Log filename inside log directory")
    p_read.add_argument("--tail", type=int, default=400, help="Number of trailing lines (default: 400)")

    p_journal = subparsers.add_parser("journal", help="Read systemd journal entries for an allowlisted unit")
    p_journal.add_argument("--unit", required=True, help="Systemd unit name")
    p_journal.add_argument("--lines", type=int, default=200, help="Number of trailing journal lines (default: 200)")

    p_search = subparsers.add_parser("search-steam", help="Search the Steam Store catalog by keyword")
    p_search.add_argument("--query", required=True, help="Game or DLC search string")

    p_browse = subparsers.add_parser(
        "browse-steam-f2p",
        help="Browse or search Free-to-Play and catalog Steam Store games",
    )
    p_browse.add_argument("--query", default="", help="Optional game title filter (blank = browse popular)")
    p_browse.add_argument("--free-only", default="true", help="Only return free games (true/false)")
    p_browse.add_argument(
        "--sort",
        default="popular",
        help="Sort order: popular, reviews, released, name",
    )
    p_browse.add_argument(
        "--tag",
        default="",
        help="Optional genre key (action, fps, rpg, strategy, multiplayer, coop, anime) or numeric tag ID",
    )
    p_browse.add_argument("--start", type=int, default=0, help="Pagination offset (>= 0)")
    p_browse.add_argument("--count", type=int, default=25, help="Results per page (1-50, default: 25)")

    p_dlcs = subparsers.add_parser(
        "steam-dlcs",
        help="Discover Free (or all) DLCs for a Steam AppID",
    )
    p_dlcs.add_argument("--appid", required=True, help="Single parent Steam AppID")
    p_dlcs.add_argument("--free-only", default="true", help="Only return confirmed free DLCs (true/false)")
    p_dlcs.add_argument(
        "--installed-dlcs",
        default="",
        help="Optional comma-separated DLC AppIDs already installed on master LV",
    )

    p_branches = subparsers.add_parser(
        "steam-branches",
        help="List available depot branches and build IDs for a Steam AppID",
    )
    p_branches.add_argument("--appid", required=True, help="Single Steam AppID")

    p_hoyo_cat = subparsers.add_parser("hoyo-catalog", help="Fetch the live HoYoPlay catalog")
    p_hoyo_cat.add_argument("--regions", default="OSREL", help="Comma-separated HoYo regions (default: OSREL)")

    p_agl_cat = subparsers.add_parser("agl-catalog", help="Fetch the Anime Games Launcher game catalog")
    p_agl_cat.add_argument("--refresh", action="store_true", help="Ignore cached catalog and fetch a fresh copy")

    subparsers.add_parser("agl-scan", help="Read-only scan of installed AGL games on master LV")

    p_scan = subparsers.add_parser("scan-games", help="Read-only scan of installed Steam & HoYo games on master LV")
    p_scan.add_argument("--regions", default="OSREL", help="Comma-separated HoYo regions (default: OSREL)")

    def _add_refresh_toggle(p: argparse.ArgumentParser) -> None:
        grp = p.add_mutually_exclusive_group()
        grp.add_argument(
            "--refresh-clones",
            dest="refresh_clones",
            action="store_const",
            const=True,
            default=None,
            help="Refresh idle PC clones after completion",
        )
        grp.add_argument(
            "--no-refresh-clones",
            dest="refresh_clones",
            action="store_const",
            const=False,
            help="Do not refresh PC clones after completion",
        )

    p_agl_inst = subparsers.add_parser("agl-install", help="Install/update an AGL game asynchronously")
    p_agl_inst.add_argument("--game", required=True, help="AGL game id (e.g. silver-palace)")
    p_agl_inst.add_argument("--edition", default="", help="Optional AGL game edition")
    p_agl_inst.add_argument("--name", default="", help="Optional display name for progress banner")
    _add_refresh_toggle(p_agl_inst)

    p_agl_uninst = subparsers.add_parser("agl-uninstall", help="Uninstall an AGL game asynchronously")
    p_agl_uninst.add_argument("--game", required=True, help="AGL game id")
    p_agl_uninst.add_argument("--name", default="", help="Optional display name for progress banner")
    _add_refresh_toggle(p_agl_uninst)

    p_inst_steam = subparsers.add_parser("install-steam", help="Install Steam AppID(s) asynchronously")
    p_inst_steam.add_argument("--appid", required=True, help="Steam AppID or comma-separated AppIDs")
    p_inst_steam.add_argument("--branch", default="public", help="Steam branch (default: public)")
    p_inst_steam.add_argument(
        "--language",
        default="",
        help="Optional Steam depot language (e.g. english, japanese, tchinese)",
    )
    p_inst_steam.add_argument(
        "--beta-password",
        default="",
        help="Optional beta access password for password-protected branches",
    )
    p_inst_steam.add_argument(
        "--beta-password-stdin",
        action="store_true",
        help="Read optional beta access password from stdin instead of argv",
    )
    p_inst_steam.add_argument("--name", default="", help="Optional display name for progress banner")
    p_inst_steam.add_argument("--validate", action="store_true", help="Verify existing files during install")
    _add_refresh_toggle(p_inst_steam)

    p_uninst_steam = subparsers.add_parser("uninstall-steam", help="Uninstall Steam AppID(s) asynchronously")
    p_uninst_steam.add_argument("--appid", required=True, help="Steam AppID or comma-separated AppIDs to uninstall")
    p_uninst_steam.add_argument("--name", default="", help="Optional display name for progress banner")
    _add_refresh_toggle(p_uninst_steam)

    p_inst_hoyo = subparsers.add_parser("install-hoyo", help="Install HoYoPlay game(s) or voice packs asynchronously")
    p_inst_hoyo.add_argument("--biz", required=True, help="HoYoPlay biz/short ID or comma-separated list")
    p_inst_hoyo.add_argument("--audio", default="ja-jp", help="Comma-separated voice packs (default: ja-jp)")
    p_inst_hoyo.add_argument("--regions", default="OSREL", help="Comma-separated HoYo regions (default: OSREL)")
    p_inst_hoyo.add_argument("--name", default="", help="Optional display name for progress banner")
    _add_refresh_toggle(p_inst_hoyo)

    p_uninst_hoyo = subparsers.add_parser("uninstall-hoyo", help="Uninstall HoYoPlay game(s) asynchronously")
    p_uninst_hoyo.add_argument("--biz", required=True, help="HoYoPlay biz/short ID or comma-separated list")
    p_uninst_hoyo.add_argument("--regions", default="OSREL", help="Comma-separated HoYo regions (default: OSREL)")
    p_uninst_hoyo.add_argument("--name", default="", help="Optional display name for progress banner")
    _add_refresh_toggle(p_uninst_hoyo)

    subparsers.add_parser(
        "garena-status",
        help="Fetch live Garena FC Online build version merged with cached NAS state (no mount needed)",
    )
    p_gar_path = subparsers.add_parser(
        "garena-set-path",
        help="Save relative Garena FC Online install folder (NAS_GARENA_SUBDIR) to .env",
    )
    p_gar_path.add_argument("--subdir", required=True, help="Relative folder on master drive (e.g. 32837)")

    p_gar_scan = subparsers.add_parser(
        "garena-scan",
        help="Read-only scan of NAS master volume for existing FC Online installs and exact update diff",
    )
    p_gar_scan.add_argument("--subdir", default=None, help="Optional relative folder to check on master drive")
    p_gar_scan.add_argument("--save-path", action="store_true", help="Also save --subdir to .env")

    p_gar_act = subparsers.add_parser(
        "garena-action",
        help="Asynchronously install, update, verify (SHA-1), or repair FC Online via GPipe",
    )
    p_gar_act.add_argument(
        "--action",
        required=True,
        choices=("install", "update", "verify", "repair"),
        help="Operation to run on FC Online",
    )
    p_gar_act.add_argument("--subdir", default=None, help="Relative folder on master drive (default: NAS_GARENA_SUBDIR or 32837)")
    p_gar_act.add_argument("--save-path", action="store_true", help="Also save --subdir to .env")
    _add_refresh_toggle(p_gar_act)

    p_batch = subparsers.add_parser("batch-games", help="Run batch Steam and/or HoYoPlay install/uninstall in one mount session")
    p_batch.add_argument("--install-steam", default="", help="Comma-separated Steam AppIDs to install")
    p_batch.add_argument("--uninstall-steam", default="", help="Comma-separated Steam AppIDs to uninstall")
    p_batch.add_argument("--install-hoyo", default="", help="Comma-separated HoYoPlay IDs to install")
    p_batch.add_argument("--uninstall-hoyo", default="", help="Comma-separated HoYoPlay IDs to uninstall")
    p_batch.add_argument("--branch", default="public", help="Steam branch for installs (default: public)")
    p_batch.add_argument("--language", default="", help="Optional Steam depot language")
    p_batch.add_argument("--beta-password", default="", help="Optional Steam beta password")
    p_batch.add_argument("--beta-password-stdin", action="store_true", help="Read beta password from stdin")
    p_batch.add_argument("--validate", action="store_true", help="Verify Steam files during install")
    p_batch.add_argument("--audio", default="ja-jp", help="Comma-separated HoYo voice packs (default: ja-jp)")
    p_batch.add_argument("--regions", default="OSREL", help="Comma-separated HoYo regions (default: OSREL)")
    p_batch.add_argument("--name", default="", help="Optional display label for progress banner")
    _add_refresh_toggle(p_batch)

    p_qadd = subparsers.add_parser(
        "queue-add",
        help="Add a game install/uninstall/batch operation to the queue and start immediately if idle",
    )
    p_qadd.add_argument(
        "--kind",
        required=True,
        choices=("install-steam", "uninstall-steam", "install-hoyo", "uninstall-hoyo", "batch-manage"),
        help="Queued operation type",
    )
    p_qadd.add_argument("--appid", default="", help="Steam AppID or comma-separated AppIDs")
    p_qadd.add_argument("--biz", default="", help="HoYoPlay biz/short ID or comma-separated list")
    p_qadd.add_argument("--install-steam", default="", help="Comma-separated Steam AppIDs to install (batch-manage)")
    p_qadd.add_argument("--uninstall-steam", default="", help="Comma-separated Steam AppIDs to uninstall (batch-manage)")
    p_qadd.add_argument("--install-hoyo", default="", help="Comma-separated HoYoPlay IDs to install (batch-manage)")
    p_qadd.add_argument("--uninstall-hoyo", default="", help="Comma-separated HoYoPlay IDs to uninstall (batch-manage)")
    p_qadd.add_argument("--branch", default="public", help="Steam branch (default: public)")
    p_qadd.add_argument("--language", default="", help="Optional Steam depot language")
    p_qadd.add_argument("--beta-password", default="", help="Optional Steam beta password")
    p_qadd.add_argument("--beta-password-stdin", action="store_true", help="Read beta password from stdin")
    p_qadd.add_argument("--validate", action="store_true", help="Verify Steam files during install")
    p_qadd.add_argument("--audio", default="ja-jp", help="Comma-separated HoYo voice packs (default: ja-jp)")
    p_qadd.add_argument("--regions", default="OSREL", help="Comma-separated HoYo regions (default: OSREL)")
    p_qadd.add_argument("--name", default="", help="Optional display label for progress banner and queue")
    _add_refresh_toggle(p_qadd)

    p_qrm = subparsers.add_parser("queue-remove", help="Remove a pending or finished item from the install queue")
    p_qrm.add_argument("--id", required=True, help="Queue item ID")

    p_qclr = subparsers.add_parser("queue-clear", help="Clear finished, pending, or all non-running queue items")
    p_qclr.add_argument(
        "--scope",
        default="finished",
        choices=("finished", "pending", "all"),
        help="Which items to remove (default: finished)",
    )

    subparsers.add_parser("queue-start", help="Start draining pending items in the install queue if idle")

    p_cancel = subparsers.add_parser(
        "cancel-job",
        help="Safely cancel the currently running updater/manager unit and unmount",
    )
    p_cancel.add_argument("--unit", default="", help="Optional expected systemd unit name")

    p_master_exp = subparsers.add_parser(
        "set-master-expose",
        help="Expose or unexpose lv_game_master via LIO iSCSI (preserving metadata backup)",
    )
    p_master_exp.add_argument(
        "--expose",
        required=True,
        help="true to expose saved LIO target for lv_game_master, false to unexpose",
    )

    p_maint = subparsers.add_parser(
        "maintenance-mount",
        help="Mount or unmount the master/clone on the host for maintenance",
    )
    p_maint.add_argument(
        "--target",
        required=True,
        help="master (or lv_game_master) or a clone LV name",
    )
    p_maint.add_argument(
        "--enabled",
        required=True,
        help="true to mount, false to unmount and restore exports",
    )
    p_maint.add_argument(
        "--force",
        action="store_true",
        help="When unmounting (--enabled false), kill processes holding the mount point busy before retrying",
    )

    p_vm_pwr = subparsers.add_parser(
        "vm-power",
        help="Start, gracefully stop, or force-stop the Windows Updater VM (tiny10)",
    )
    p_vm_pwr.add_argument(
        "--action",
        required=True,
        choices=("start", "stop", "force-stop"),
        help="VM power action: start, stop, or force-stop",
    )

    p_vm_log = subparsers.add_parser(
        "read-vm-log",
        help="Read Windows VM COM1 serial log, Wine live log, or archived fco/*.log / wine/*.log file",
    )
    p_vm_log.add_argument(
        "--source",
        default="serial",
        choices=("serial", "wine", "file"),
        help="Log source: serial (/tmp/fco_vm_status.log), wine (fco_wine_status.log), or file (fco/*.log / wine/*.log)",
    )
    p_vm_log.add_argument(
        "--name",
        default=None,
        help="Filename inside wine/ or fco/ directory when --source file is selected",
    )
    p_vm_log.add_argument(
        "--tail",
        type=int,
        default=300,
        help="Number of trailing lines (default: 300)",
    )

    p_fco_be = subparsers.add_parser(
        "fco-set-backend",
        help="Switch FC Online backend between 'vm' (tiny10) and 'wine' (headless Wine/Proton)",
    )
    p_fco_be.add_argument("--backend", required=True, choices=list(nc.SUPPORTED_FCO_BACKENDS))
    p_fco_be.add_argument("--runtime", choices=("auto", "umu", "wine"), default=None)
    p_fco_be.add_argument("--prefix", default=None)
    p_fco_be.add_argument("--proton-dir", default=None)
    p_fco_be.add_argument("--region", default=None)
    p_fco_be.add_argument("--record-video", default=None)
    p_fco_be.add_argument("--vnc-port", type=int, default=None)
    p_fco_be.add_argument("--novnc-port", type=int, default=None)

    p_fco_setup = subparsers.add_parser(
        "fco-wine-setup",
        help="Launch interactive Garena Wine setup desktop (VNC + noVNC) on mounted lv_game_master",
    )
    p_fco_setup.add_argument("--installer", default="")
    p_fco_setup.add_argument("--vnc-port", type=int, default=None)
    p_fco_setup.add_argument("--novnc-port", type=int, default=None)
    p_fco_setup.add_argument("--record-setup", action="store_true")

    subparsers.add_parser(
        "fco-wine-import",
        help="Import E:\\_garena_pdata metadata & registry into the Wine prefix",
    )

    subparsers.add_parser(
        "fco-wine-live-frame",
        help="Read the latest live JPEG screenshot frame from an active FCO Wine session",
    )

    p_fco_rec = subparsers.add_parser(
        "fco-wine-read-recording",
        help="Read a chunk of a recorded FC Online Wine .mp4 video",
    )
    p_fco_rec.add_argument("--name", required=True)
    p_fco_rec.add_argument("--offset", type=int, default=0)
    p_fco_rec.add_argument("--length", type=int, default=2 * 1024 * 1024)

    p_fco_rec_del = subparsers.add_parser(
        "fco-wine-delete-recording",
        help="Delete a recorded FC Online Wine .mp4 video",
    )
    p_fco_rec_del.add_argument("--name", required=True)

    # Storage, LVM RAID, LVM Cache, Mount Points, Clone Lifecycle & IQN subcommands
    p_storage_status = subparsers.add_parser(
        "storage-status",
        help="Return physical disk, partition, LVM RAID/Cache, and mount-point inventory",
    )
    p_storage_status.add_argument(
        "--include-health",
        action="store_true",
        help="Also include RAID and cached SMART disk health using the same inventory snapshot",
    )
    p_storage_status.add_argument(
        "--force-smart",
        action="store_true",
        help="With --include-health, bypass the SMART cache and probe disks now",
    )
    p_storage_status.add_argument(
        "--health-ttl-sec",
        type=int,
        default=None,
        help="With --include-health, override the SMART cache TTL in seconds",
    )

    p_save_paths = subparsers.add_parser(
        "save-storage-paths",
        help="Save NAS mount points and LVM volume settings into .env",
    )
    p_save_paths.add_argument("--vg", default=None)
    p_save_paths.add_argument("--storage-backend", choices=list(nc.SUPPORTED_STORAGE_BACKENDS), default=None)
    p_save_paths.add_argument("--zfs-pool", default=None)
    p_save_paths.add_argument("--zfs-parent-dataset", default=None)
    p_save_paths.add_argument("--zfs-max-pool-pct", default=None)
    p_save_paths.add_argument("--zfs-snap-keep", default=None)
    p_save_paths.add_argument("--zfs-arc-daytime-mb", default=None)
    p_save_paths.add_argument("--zfs-arc-vm-mb", default=None)
    p_save_paths.add_argument("--master-lv", default=None)
    p_save_paths.add_argument("--thinpool-lv", default=None)
    p_save_paths.add_argument("--mount-dir", default=None)
    p_save_paths.add_argument("--steam-download-staging", default=None)
    p_save_paths.add_argument("--maintenance-mount-root", default=None)
    p_save_paths.add_argument("--hoyo-subdir", default=None)
    p_save_paths.add_argument("--steam-subdir", default=None)
    p_save_paths.add_argument("--vm-name", default=None)

    p_part_fmt = subparsers.add_parser(
        "storage-partition-format",
        help="Create GPT/MBR partition table and/or format a disk, partition, or LV (NTFS/ext4/LVM)",
    )
    p_part_fmt.add_argument("--device", required=True, help="Block device or LV path (/dev/...)")
    p_part_fmt.add_argument(
        "--scheme",
        default="gpt-ntfs",
        choices=(
            "gpt-ntfs",
            "gpt-ext4",
            "gpt-lvm",
            "gpt-empty",
            "mbr-ntfs",
            "mbr-ext4",
            "raw-ntfs",
            "raw-ext4",
        ),
    )
    p_part_fmt.add_argument("--label", default="", help="Optional filesystem volume label")
    p_part_fmt.add_argument("--ntfs-cluster-size", default="", help="Optional NTFS cluster size (e.g. 64K / 65536)")
    p_part_fmt.add_argument(
        "--init-game-dirs",
        action="store_true",
        help="Create initial SteamLibrary/ and hoyo/ folders after NTFS format",
    )
    p_part_fmt.add_argument("--dry-run", action="store_true")

    p_vg = subparsers.add_parser(
        "storage-vg",
        help="Create or extend an LVM Volume Group",
    )
    p_vg.add_argument("--action", default="create", choices=("create", "extend"))
    p_vg.add_argument("--vg", required=True, help="Volume Group name")
    p_vg.add_argument("--devices", required=True, help="Comma-separated block device paths")
    p_vg.add_argument("--wipe-signatures", action="store_true")
    p_vg.add_argument("--dry-run", action="store_true")

    p_vg_rm = subparsers.add_parser(
        "storage-vg-remove",
        help="Tear down and delete an LVM Volume Group and optionally wipe its member PVs",
    )
    p_vg_rm.add_argument("--vg", required=True, help="Volume Group name to delete")
    p_vg_rm.add_argument("--force-remove-lvs", action="store_true")
    p_vg_rm.add_argument("--unmount-non-system", action="store_true")
    p_vg_rm.add_argument("--unexport-iscsi", action="store_true")
    p_vg_rm.add_argument("--disconnect-clients", action="store_true")
    p_vg_rm.add_argument("--keep-pvs", action="store_true")
    p_vg_rm.add_argument("--dry-run", action="store_true")

    p_pv_rm = subparsers.add_parser(
        "storage-pv-remove",
        help="Detach an empty PV from its VG and wipe its PV label",
    )
    p_pv_rm.add_argument("--device", required=True, help="PV device path (/dev/...)")
    p_pv_rm.add_argument("--keep-signatures", action="store_true")
    p_pv_rm.add_argument("--dry-run", action="store_true")

    p_lv_create = subparsers.add_parser(
        "storage-lv-create",
        help="Create an LVM Thin Pool (linear or RAID), Thin LV, or Standard/RAID Thick LV",
    )
    p_lv_create.add_argument("--vg", required=True)
    p_lv_create.add_argument("--lv", required=True)
    p_lv_create.add_argument("--kind", required=True, choices=("thinpool", "thin", "thick"))
    p_lv_create.add_argument("--size", required=True, help="Size e.g. 500G, 2T, or 100%%FREE")
    p_lv_create.add_argument("--raid-type", default="linear")
    p_lv_create.add_argument("--thinpool", default="", help="Parent thin pool LV name when --kind thin")
    p_lv_create.add_argument("--meta-size", default="1G", help="Metadata LV size when --kind thinpool")
    p_lv_create.add_argument("--stripes", type=int, default=None)
    p_lv_create.add_argument("--stripe-size-kb", type=int, default=None)
    p_lv_create.add_argument("--mirrors", type=int, default=None)
    p_lv_create.add_argument("--pvs", default="", help="Optional comma-separated PVs in VG")
    p_lv_create.add_argument(
        "--filesystem",
        default="none",
        choices=("none", "gpt-ntfs", "mbr-ntfs", "gpt-ext4", "ext4", "ntfs"),
    )
    p_lv_create.add_argument("--fs-label", default="")
    p_lv_create.add_argument("--init-game-dirs", action="store_true")
    p_lv_create.add_argument("--dry-run", action="store_true")

    p_lv_rm = subparsers.add_parser(
        "storage-lv-remove",
        help="Safely remove an LVM Logical Volume (with optional iSCSI unexport and cache detach)",
    )
    p_lv_rm.add_argument("--vg", required=True)
    p_lv_rm.add_argument("--lv", required=True)
    p_lv_rm.add_argument("--force-configured", action="store_true")
    p_lv_rm.add_argument("--unexport-iscsi", action="store_true")
    p_lv_rm.add_argument("--disconnect-clients", action="store_true")
    p_lv_rm.add_argument("--dry-run", action="store_true")

    p_raid_setup = subparsers.add_parser(
        "storage-raid-setup",
        help="Guided one-shot provisioning for VG + LVM RAID + Thin Pool/LV + Partition/Format",
    )
    p_raid_setup.add_argument("--vg", required=True)
    p_raid_setup.add_argument("--use-existing-vg", action="store_true")
    p_raid_setup.add_argument("--devices", default="", help="Comma-separated block devices or PVs")
    p_raid_setup.add_argument("--wipe-signatures", action="store_true")
    p_raid_setup.add_argument("--raid-type", default="raid5")
    p_raid_setup.add_argument("--stripe-size-kb", type=int, default=None)
    p_raid_setup.add_argument("--mirrors", type=int, default=None)
    p_raid_setup.add_argument("--plan-json", default="", help="Optional JSON object for cache_config and staging_config")
    p_raid_setup.add_argument("--layout", default="thinpool_master", choices=("thinpool_master", "direct_lv"))
    p_raid_setup.add_argument("--pool-name", default="thinpool_game")
    p_raid_setup.add_argument("--pool-size", default="90%FREE")
    p_raid_setup.add_argument("--meta-size", default="1G")
    p_raid_setup.add_argument("--lv-name", default="lv_game_master")
    p_raid_setup.add_argument("--lv-size", default="2T")
    p_raid_setup.add_argument(
        "--filesystem",
        default="gpt-ntfs",
        choices=("none", "gpt-ntfs", "mbr-ntfs", "gpt-ext4", "raw-ntfs", "raw-ext4"),
    )
    p_raid_setup.add_argument("--fs-label", default="Games")
    p_raid_setup.add_argument("--init-game-dirs", action="store_true")
    p_raid_setup.add_argument("--update-env-paths", action="store_true")
    p_raid_setup.add_argument("--dry-run", action="store_true")

    p_cache_add = subparsers.add_parser(
        "storage-cache-attach",
        help="Attach an SSD/NVMe LVM cache to a thin pool or thick/RAID LV",
    )
    p_cache_add.add_argument("--vg", required=True)
    p_cache_add.add_argument("--target-lv", required=True)
    p_cache_add.add_argument("--fast-device", required=True)
    p_cache_add.add_argument("--cache-size", default="100%PVS")
    p_cache_add.add_argument("--cache-lv", default="")
    p_cache_add.add_argument("--cache-type", default="cache", choices=("cache", "writecache"))
    p_cache_add.add_argument("--cache-mode", default="writethrough", choices=("writethrough", "writeback"))
    p_cache_add.add_argument("--chunk-size", default="auto")
    p_cache_add.add_argument("--migration-threshold", default="")
    p_cache_add.add_argument("--no-auto-extend-vg", action="store_true")
    p_cache_add.add_argument("--wipe-signatures", action="store_true")
    p_cache_add.add_argument("--dry-run", action="store_true")

    p_cache_tune = subparsers.add_parser(
        "storage-cache-tune",
        help="Tune live dm-cache mode (writethrough/writeback/passthrough) and migration_threshold",
    )
    p_cache_tune.add_argument("--vg", required=True)
    p_cache_tune.add_argument("--target-lv", required=True)
    p_cache_tune.add_argument(
        "--cache-mode",
        default="",
        choices=("", "writethrough", "writeback", "passthrough"),
    )
    p_cache_tune.add_argument("--migration-threshold", default="")
    p_cache_tune.add_argument("--dry-run", action="store_true")

    p_cache_rm = subparsers.add_parser(
        "storage-cache-detach",
        help="Flush dirty blocks and detach an LVM cache from an LV or thin pool",
    )
    p_cache_rm.add_argument("--vg", required=True)
    p_cache_rm.add_argument("--target-lv", required=True)
    p_cache_rm.add_argument("--dry-run", action="store_true")

    p_mnt = subparsers.add_parser(
        "storage-mount",
        help="Mount a persistent host filesystem (e.g. ext4 staging LV) and optionally save to /etc/fstab",
    )
    p_mnt.add_argument("--device", required=True)
    p_mnt.add_argument("--mount-point", required=True)
    p_mnt.add_argument("--fstype", default="auto")
    p_mnt.add_argument("--persist-fstab", action="store_true")
    p_mnt.add_argument("--set-steam-staging", action="store_true")
    p_mnt.add_argument("--dry-run", action="store_true")

    p_disk_plan = subparsers.add_parser(
        "storage-disk-plan",
        help="Partition a blank/unused whole physical disk into multiple partitions",
    )
    p_disk_plan.add_argument("--device", required=True)
    p_disk_plan.add_argument("--table-type", default="gpt", choices=("gpt", "mbr", "dos"))
    p_disk_plan.add_argument("--plan-json", required=True)
    p_disk_plan.add_argument("--dry-run", action="store_true")

    p_part_add = subparsers.add_parser(
        "storage-part-add",
        help="Create a new partition inside unallocated free space (safe for OS SSD free space)",
    )
    p_part_add.add_argument("--device", required=True)
    p_part_add.add_argument("--role", default="lvm", choices=("lvm", "ext4", "ntfs", "empty"))
    p_part_add.add_argument("--size", default="")
    p_part_add.add_argument("--fs-label", default="")
    p_part_add.add_argument("--part-label", default="")
    p_part_add.add_argument("--dry-run", action="store_true")

    p_part_del = subparsers.add_parser(
        "storage-part-delete",
        help="Safely delete an unused partition",
    )
    p_part_del.add_argument("--device", required=True)
    p_part_del.add_argument("--keep-signatures", action="store_true")
    p_part_del.add_argument("--dry-run", action="store_true")

    p_unmnt = subparsers.add_parser(
        "storage-unmount",
        help="Safely unmount a host data filesystem and optionally remove it from /etc/fstab",
    )
    p_unmnt.add_argument("--target", required=True)
    p_unmnt.add_argument("--remove-fstab", action="store_true")
    p_unmnt.add_argument("--dry-run", action="store_true")

    p_staging = subparsers.add_parser(
        "storage-setup-staging",
        help="Provision and/or bind an ext4 Steam download staging mount (STEAM_DOWNLOAD_STAGING)",
    )
    p_staging.add_argument(
        "--source-kind",
        default="vg_lv",
        choices=("vg_lv", "partition", "existing_mount", "zfs_dataset"),
    )
    p_staging.add_argument("--vg", default="")
    p_staging.add_argument("--lv", default="lv_steam_staging")
    p_staging.add_argument("--size", default="120G")
    p_staging.add_argument("--raid-type", default="linear")
    p_staging.add_argument("--pvs", default="")
    p_staging.add_argument("--device", default="")
    p_staging.add_argument("--zfs-dataset", default="")
    p_staging.add_argument("--zfs-quota", default="")
    p_staging.add_argument("--no-format", action="store_true")
    p_staging.add_argument("--fs-label", default="SteamStage")
    p_staging.add_argument("--mount-point", default="/mnt/steam-staging")
    p_staging.add_argument("--existing-path", default="")
    p_staging.add_argument("--persist-fstab", action="store_true")
    p_staging.add_argument("--dry-run", action="store_true")

    p_add_clone = subparsers.add_parser(
        "add-clone",
        help="Create a new thin snapshot clone, expose it via LIO iSCSI, and register it",
    )
    p_add_clone.add_argument("--clone", required=True, help="New clone LV name (e.g. lv_game_pc4)")
    p_add_clone.add_argument("--iqn", default="", help="iSCSI target IQN (auto-suggested if omitted)")
    p_add_clone.add_argument("--backstore", default="", help="LIO backstore name (auto-suggested if omitted)")
    p_add_clone.add_argument("--portal-ip", default="0.0.0.0")
    p_add_clone.add_argument("--portal-port", type=int, default=3260)
    p_add_clone.add_argument("--acl-mode", default="demo", choices=("demo", "static"))
    p_add_clone.add_argument("--initiators", default="", help="Comma-separated initiator IQNs when --acl-mode static")
    p_add_clone.add_argument("--no-create-lv", action="store_true")
    p_add_clone.add_argument("--no-serve-iscsi", action="store_true")
    p_add_clone.add_argument(
        "--replace-clones",
        action="store_true",
        help="Replace configured NAS_CLONES/WATCH_CLONES list with this clone (used by initial guided setup)",
    )
    p_add_clone.add_argument("--snapshot", default="", help="Optional ZFS source snapshot name")
    p_add_clone.add_argument("--volmode", default="dev", help="ZFS clone volmode (default: dev)")
    p_add_clone.add_argument("--sync", default="disabled", help="ZFS clone sync mode (default: disabled)")

    p_rm_clone = subparsers.add_parser(
        "remove-clone",
        help="Unexport and remove a served thin clone",
    )
    p_rm_clone.add_argument("--clone", required=True, help="Clone LV name to remove")
    p_rm_clone.add_argument("--keep-lv", action="store_true", help="Keep thin snapshot LV instead of deleting it")
    p_rm_clone.add_argument("--keep-state", action="store_true", help="Keep per-clone change-review state files")
    p_rm_clone.add_argument("--disconnect-clients", action="store_true", help="Disconnect active client session first")

    p_set_iqn = subparsers.add_parser(
        "set-target-iqn",
        help="Change the serving iSCSI target IQN for a clone or master volume",
    )
    p_set_iqn.add_argument("--target", required=True, help="'master' or clone LV name")
    p_set_iqn.add_argument("--iqn", required=True, help="New RFC 3720 iSCSI target IQN")
    p_set_iqn.add_argument("--old-iqn", default="", help="Optional current IQN when target has multiple exports")
    p_set_iqn.add_argument("--disconnect-clients", action="store_true")

    p_prov_master = subparsers.add_parser(
        "provision-master-iscsi",
        help="Create LIO iSCSI backstore & target for the master LV and save backup metadata",
    )
    p_prov_master.add_argument("--iqn", default="")
    p_prov_master.add_argument("--backstore", default="")
    p_prov_master.add_argument("--portal-ip", default="0.0.0.0")
    p_prov_master.add_argument("--portal-port", type=int, default=3260)
    p_prov_master.add_argument("--acl-mode", default="demo", choices=("demo", "static"))
    p_prov_master.add_argument("--initiators", default="")
    p_prov_master.add_argument("--expose-now", action="store_true")

    p_master_init = subparsers.add_parser(
        "set-master-initiator",
        help="Update allowed iSCSI initiator IQN(s) and ACL mode for the master volume",
    )
    p_master_init.add_argument("--acl-mode", default="static", choices=("demo", "static"))
    p_master_init.add_argument("--initiators", default="", help="Comma-separated allowed client initiator IQNs")
    p_master_init.add_argument("--target-iqn", default="", help="Optional target IQN if master has multiple targets")
    p_master_init.add_argument("--disconnect-clients", action="store_true")

    p_clone_init = subparsers.add_parser(
        "set-clone-initiator",
        help="Update allowed iSCSI initiator IQN(s) and ACL mode for a served PC clone",
    )
    p_clone_init.add_argument("--clone", required=True, help="Clone LV name (e.g. lv_game_pc1)")
    p_clone_init.add_argument("--acl-mode", default="static", choices=("demo", "static"))
    p_clone_init.add_argument("--initiators", default="", help="Comma-separated allowed client initiator IQNs")
    p_clone_init.add_argument("--target-iqn", default="", help="Optional target IQN if the clone has multiple targets")
    p_clone_init.add_argument("--disconnect-clients", action="store_true")

    p_boot_auto = subparsers.add_parser(
        "set-clone-boot-autostart",
        help="Enable or disable automatic LIO iSCSI clone serving on every NAS reboot (LVM & OpenZFS)",
    )
    p_boot_auto.add_argument("--enabled", required=True, help="true or false")
    p_boot_auto.add_argument("--dry-run", action="store_true")

    p_md_create = subparsers.add_parser(
        "storage-md-create",
        help="Create an mdadm RAID array (from disks, partitions, or existing MD arrays for nested RAID)",
    )
    p_md_create.add_argument("--name", required=True, help="Array name or device (e.g. md0 or /dev/md/games)")
    p_md_create.add_argument("--devices", required=True, help="Comma-separated member devices or MD arrays")
    p_md_create.add_argument(
        "--raid-level",
        default="raid5",
        choices=("raid0", "raid1", "raid5", "raid6", "raid10"),
    )
    p_md_create.add_argument("--spares", default="", help="Optional comma-separated spare devices")
    p_md_create.add_argument("--chunk-kb", type=int, default=None)
    p_md_create.add_argument("--metadata", default="1.2")
    p_md_create.add_argument("--wipe-signatures", action="store_true")
    p_md_create.add_argument("--no-persist-conf", action="store_true")
    p_md_create.add_argument(
        "--lvm-layout",
        default="none",
        choices=("none", "pv_only", "vg_only", "thinpool_master", "direct_lv"),
    )
    p_md_create.add_argument("--vg", default="")
    p_md_create.add_argument("--pool-name", default="thinpool_game")
    p_md_create.add_argument("--pool-size", default="90%FREE")
    p_md_create.add_argument("--meta-size", default="1G")
    p_md_create.add_argument("--lv-name", default="lv_game_master")
    p_md_create.add_argument("--lv-size", default="2T")
    p_md_create.add_argument(
        "--filesystem",
        default="gpt-ntfs",
        choices=("none", "gpt-ntfs", "mbr-ntfs", "gpt-ext4", "raw-ntfs", "raw-ext4"),
    )
    p_md_create.add_argument("--fs-label", default="Games")
    p_md_create.add_argument("--init-game-dirs", action="store_true")
    p_md_create.add_argument("--update-env-paths", action="store_true")
    p_md_create.add_argument("--dry-run", action="store_true")

    p_md_manage = subparsers.add_parser(
        "storage-md-manage",
        help="Manage an existing mdadm array (add member/spare, fail, remove, grow, or scrub)",
    )
    p_md_manage.add_argument("--device", required=True)
    p_md_manage.add_argument(
        "--action",
        required=True,
        choices=("add_device", "fail_member", "remove_member", "grow", "scrub"),
    )
    p_md_manage.add_argument("--member", default="")
    p_md_manage.add_argument("--raid-devices", type=int, default=None)
    p_md_manage.add_argument("--wipe-signatures", action="store_true")
    p_md_manage.add_argument("--dry-run", action="store_true")

    p_md_delete = subparsers.add_parser(
        "storage-md-delete",
        help="Safely stop and delete an mdadm RAID array and optionally its upper VG",
    )
    p_md_delete.add_argument("--device", required=True)
    p_md_delete.add_argument("--unmount-non-system", action="store_true")
    p_md_delete.add_argument("--remove-upper-vg", action="store_true")
    p_md_delete.add_argument("--force-remove-lvs", action="store_true")
    p_md_delete.add_argument("--unexport-iscsi", action="store_true")
    p_md_delete.add_argument("--disconnect-clients", action="store_true")
    p_md_delete.add_argument("--keep-superblocks", action="store_true")
    p_md_delete.add_argument("--keep-mdadm-conf", action="store_true")
    p_md_delete.add_argument("--dry-run", action="store_true")

    p_del_pt = subparsers.add_parser(
        "storage-delete-ptable",
        help="Wipe partition table and RAID/LVM signatures on a whole physical disk",
    )
    p_del_pt.add_argument("--device", required=True)
    p_del_pt.add_argument("--detach-raid-member", action="store_true")
    p_del_pt.add_argument("--force-stop-array", action="store_true")
    p_del_pt.add_argument("--unmount-non-system", action="store_true")
    p_del_pt.add_argument("--unexport-iscsi", action="store_true")
    p_del_pt.add_argument("--disconnect-clients", action="store_true")
    p_del_pt.add_argument("--dry-run", action="store_true")

    p_setup_mode = subparsers.add_parser(
        "storage-setup-mode",
        help="Enter or exit NAS Setup Mode (stop schedules/watcher, unexpose iSCSI, unmount data disks)",
    )
    p_setup_mode.add_argument("--action", required=True, choices=("enter", "exit", "status"))
    p_setup_mode.add_argument("--disconnect-clients", action="store_true")
    p_setup_mode.add_argument("--stop-vm", action="store_true")
    p_setup_mode.add_argument("--release-arrays", action="store_true")

    p_health = subparsers.add_parser(
        "storage-health",
        help="Query RAID health (MD + LVM) and 30-min/boot-cached SMART disk health",
    )
    p_health.add_argument("--force", action="store_true", help="Force fresh SMART poll bypassing 30-min cache")
    p_health.add_argument("--ttl-sec", type=int, default=sm.DEFAULT_SMART_CACHE_TTL_SEC)

    p_io = subparsers.add_parser(
        "storage-disk-activity",
        help="Sample or stream real-time read/write throughput and IOPS for LVM VG backing disks",
    )
    p_io.add_argument("--vg", default="", help="Optional VG name filter (empty = all VGs)")
    p_io.add_argument("--interval", type=float, default=1.0, help="Sampling interval in seconds (0.25..10)")
    p_io.add_argument("--stream", action="store_true", help="Stream NDJSON lines continuously")
    p_io.add_argument("--count", type=int, default=0, help="Number of samples in stream mode (0 = unlimited)")

    p_clone_io = subparsers.add_parser(
        "clone-activity",
        help="Sample or stream per-clone read/write throughput, IOPS, average latency, shared cache hit/miss, and suggestions",
    )
    p_clone_io.add_argument("--clone", default="", help="Optional comma-separated clone names (default: all configured clones)")
    p_clone_io.add_argument("--interval", type=float, default=1.0, help="Sampling interval in seconds (0.25..10)")
    p_clone_io.add_argument("--cache-interval", type=float, default=None, help="Shared cache counter sampling interval (default: 1s ZFS, 5s LVM)")
    p_clone_io.add_argument("--stream", action="store_true", help="Stream NDJSON lines continuously")
    p_clone_io.add_argument("--count", type=int, default=0, help="Number of samples in stream mode (0 = unlimited)")
    p_setup_mode.add_argument("--restore-arrays", action="store_true")
    p_setup_mode.add_argument("--dry-run", action="store_true")

    # OpenZFS Storage Management endpoints
    p_zp_create = subparsers.add_parser("storage-zfs-pool-create", help="Create a new OpenZFS pool")
    p_zp_create.add_argument("--pool", required=True)
    p_zp_create.add_argument("--devices", default="")
    p_zp_create.add_argument("--raid-type", default="raidz1")
    p_zp_create.add_argument("--custom-vdevs-json", default="")
    p_zp_create.add_argument("--ashift", type=int, default=12)
    p_zp_create.add_argument("--autotrim", default="on")
    p_zp_create.add_argument("--compression", default="lz4")
    p_zp_create.add_argument("--atime", default="off")
    p_zp_create.add_argument("--cache-devices", default="")
    p_zp_create.add_argument("--log-devices", default="")
    p_zp_create.add_argument("--log-mirror", action="store_true")
    p_zp_create.add_argument("--special-devices", default="")
    p_zp_create.add_argument("--special-mirror", action="store_true", default=True)
    p_zp_create.add_argument("--spare-devices", default="")
    p_zp_create.add_argument("--force", action="store_true")
    p_zp_create.add_argument("--wipe-signatures", action="store_true")
    p_zp_create.add_argument("--dry-run", action="store_true")

    p_zp_mgr = subparsers.add_parser("storage-zfs-pool-manage", help="Manage an existing OpenZFS pool")
    p_zp_mgr.add_argument("--pool", required=True)
    p_zp_mgr.add_argument(
        "--action",
        required=True,
        choices=(
            "scrub",
            "scrub_stop",
            "trim",
            "clear",
            "flush_l2arc",
            "add_vdev",
            "remove_vdev",
            "replace_device",
            "offline_device",
            "online_device",
            "set_property",
        ),
    )
    p_zp_mgr.add_argument("--vdev-role", default="cache")
    p_zp_mgr.add_argument("--vdev-raid-type", default="stripe")
    p_zp_mgr.add_argument("--devices", default="")
    p_zp_mgr.add_argument("--old-device", default="")
    p_zp_mgr.add_argument("--new-device", default="")
    p_zp_mgr.add_argument("--prop-name", default="")
    p_zp_mgr.add_argument("--prop-value", default="")
    p_zp_mgr.add_argument("--force", action="store_true")
    p_zp_mgr.add_argument("--expand", action="store_true")
    p_zp_mgr.add_argument("--wipe-signatures", action="store_true")
    p_zp_mgr.add_argument("--dry-run", action="store_true")

    p_zp_del = subparsers.add_parser("storage-zfs-pool-destroy", help="Destroy an OpenZFS pool safely")
    p_zp_del.add_argument("--pool", required=True)
    p_zp_del.add_argument("--force", action="store_true")
    p_zp_del.add_argument("--clear-labels", action="store_true")
    p_zp_del.add_argument("--unexport-iscsi", action="store_true")
    p_zp_del.add_argument("--disconnect-clients", action="store_true")
    p_zp_del.add_argument("--dry-run", action="store_true")

    p_zv_create = subparsers.add_parser("storage-zfs-zvol-create", help="Create a ZFS ZVOL and optionally format it")
    p_zv_create.add_argument("--dataset", required=True)
    p_zv_create.add_argument("--size", required=True)
    p_zv_create.add_argument("--thick", action="store_true")
    p_zv_create.add_argument("--volblocksize", default="64k")
    p_zv_create.add_argument("--compression", default="lz4")
    p_zv_create.add_argument("--volmode", default="full")
    p_zv_create.add_argument("--sync", default="standard")
    p_zv_create.add_argument("--primarycache", default="all")
    p_zv_create.add_argument("--secondarycache", default="all")
    p_zv_create.add_argument("--logbias", default="latency")
    p_zv_create.add_argument("--filesystem", default="none")
    p_zv_create.add_argument("--fs-label", default="")
    p_zv_create.add_argument("--ntfs-cluster-size", default="")
    p_zv_create.add_argument("--init-game-dirs", action="store_true")
    p_zv_create.add_argument("--dry-run", action="store_true")

    p_zds_create = subparsers.add_parser("storage-zfs-dataset-create", help="Create a native ZFS filesystem dataset")
    p_zds_create.add_argument("--dataset", required=True)
    p_zds_create.add_argument("--mountpoint", default="")
    p_zds_create.add_argument("--compression", default="lz4")
    p_zds_create.add_argument("--atime", default="off")
    p_zds_create.add_argument("--sync", default="standard")
    p_zds_create.add_argument("--recordsize", default="128k")
    p_zds_create.add_argument("--casesensitivity", default="sensitive")
    p_zds_create.add_argument("--primarycache", default="all")
    p_zds_create.add_argument("--secondarycache", default="all")
    p_zds_create.add_argument("--logbias", default="latency")
    p_zds_create.add_argument("--quota", default="")
    p_zds_create.add_argument("--set-steam-staging", action="store_true")
    p_zds_create.add_argument("--dry-run", action="store_true")

    p_zprops = subparsers.add_parser("storage-zfs-set-props", help="Live-update ZFS dataset/ZVOL properties")
    p_zprops.add_argument("--dataset", required=True)
    p_zprops.add_argument("--props-json", required=True)
    p_zprops.add_argument("--dry-run", action="store_true")

    p_zds_del = subparsers.add_parser("storage-zfs-dataset-destroy", help="Destroy a ZFS dataset or ZVOL")
    p_zds_del.add_argument("--dataset", required=True)
    p_zds_del.add_argument("--recursive", action="store_true")
    p_zds_del.add_argument("--force-configured", action="store_true")
    p_zds_del.add_argument("--unexport-iscsi", action="store_true")
    p_zds_del.add_argument("--disconnect-clients", action="store_true")
    p_zds_del.add_argument("--dry-run", action="store_true")

    p_zsnap_add = subparsers.add_parser("storage-zfs-snapshot-create", help="Create a ZFS snapshot")
    p_zsnap_add.add_argument("--dataset", required=True)
    p_zsnap_add.add_argument("--snapshot", required=True)
    p_zsnap_add.add_argument("--dry-run", action="store_true")

    p_zsnap_rb = subparsers.add_parser("storage-zfs-snapshot-rollback", help="Roll back a ZFS dataset/ZVOL to a snapshot")
    p_zsnap_rb.add_argument("--dataset", required=True)
    p_zsnap_rb.add_argument("--snapshot", required=True)
    p_zsnap_rb.add_argument("--destroy-later-snaps", action="store_true")
    p_zsnap_rb.add_argument("--dry-run", action="store_true")

    p_zsnap_del = subparsers.add_parser("storage-zfs-snapshot-destroy", help="Destroy a ZFS snapshot")
    p_zsnap_del.add_argument("--full-name", required=True)
    p_zsnap_del.add_argument("--defer", action="store_true")
    p_zsnap_del.add_argument("--dry-run", action="store_true")

    p_zsnap_gc = subparsers.add_parser("storage-zfs-snapshot-gc", help="Garbage-collect unreferenced automated ZFS snapshots")
    p_zsnap_gc.add_argument("--dataset", default="")
    p_zsnap_gc.add_argument("--keep-recent", type=int, default=None)
    p_zsnap_gc.add_argument("--dry-run", action="store_true")

    p_zclone = subparsers.add_parser("storage-zfs-clone-create", help="Create a ZFS ZVOL clone and optionally serve via LIO iSCSI")
    p_zclone.add_argument("--master-dataset", required=True)
    p_zclone.add_argument("--clone-dataset", required=True)
    p_zclone.add_argument("--snapshot", default="")
    p_zclone.add_argument("--volmode", default="dev")
    p_zclone.add_argument("--sync", default="disabled")
    p_zclone.add_argument("--compression", default="")
    p_zclone.add_argument("--primarycache", default="")
    p_zclone.add_argument("--secondarycache", default="")
    p_zclone.add_argument("--serve-iscsi", action="store_true")
    p_zclone.add_argument("--iqn", default="")
    p_zclone.add_argument("--backstore", default="")
    p_zclone.add_argument("--portal-ip", default="0.0.0.0")
    p_zclone.add_argument("--portal-port", type=int, default=3260)
    p_zclone.add_argument("--acl-mode", default="demo", choices=("demo", "static"))
    p_zclone.add_argument("--initiators", default="")
    p_zclone.add_argument("--register-clone", action="store_true")
    p_zclone.add_argument("--dry-run", action="store_true")

    p_ztune = subparsers.add_parser("storage-zfs-tuning", help="Tune live & persistent ZFS ARC/L2ARC parameters and dynamic VM ARC shrink")
    p_ztune.add_argument("--action", default="apply", choices=("apply", "shrink-now", "restore-now"))
    p_ztune.add_argument("--params-json", default="")
    p_ztune.add_argument("--persist-modprobe", action="store_true")
    p_ztune.add_argument("--daytime-mb", type=int, default=None)
    p_ztune.add_argument("--vm-mb", type=int, default=None)
    p_ztune.add_argument("--dry-run", action="store_true")

    p_zstack = subparsers.add_parser("storage-zfs-setup-stack", help="Guided one-shot OpenZFS Gaming NAS stack wizard")
    p_zstack.add_argument("--plan-json", required=True)
    p_zstack.add_argument("--dry-run", action="store_true")

    # AI Mode & Decision Log endpoints
    p_legacy_vm = subparsers.add_parser("set-legacy-vm-update", help="Enable or disable legacy Windows VM updating UI and schedule visibility")
    p_legacy_vm.add_argument("--enabled", required=True, help="true or false")

    p_ai_status = subparsers.add_parser("ai-status", help="Read AI Mode config, grounding status, and decisions")
    p_ai_status.add_argument("--limit", type=int, default=200)

    p_ai_cfg = subparsers.add_parser("ai-set-config", help="Update AI Mode (off/advisory/on) and model/grounding settings")
    p_ai_cfg.add_argument("--config-stdin", action="store_true")
    p_ai_cfg.add_argument("--mode", choices=aia.VALID_AI_MODES, default=None)
    p_ai_cfg.add_argument("--model", default=None)

    p_ai_dec = subparsers.add_parser("ai-decisions", help="Query AI decision log with optional filters")
    p_ai_dec.add_argument("--mode", choices=aia.VALID_AI_MODES, default=None)
    p_ai_dec.add_argument("--status", default=None)
    p_ai_dec.add_argument("--category", default=None)
    p_ai_dec.add_argument("--limit", type=int, default=200)

    p_ai_act = subparsers.add_parser("ai-decision-action", help="Approve, dismiss, re-evaluate, or revert a logged AI decision")
    p_ai_act.add_argument("--id", required=True)
    p_ai_act.add_argument(
        "--action",
        required=True,
        choices=("approve", "dismiss", "reevaluate", "revert", "local_folder", "merge"),
    )
    p_ai_act.add_argument("--force-files", action="store_true")

    subparsers.add_parser("ai-clear-decisions", help="Clear all entries in the AI decision log")

    p_ai_models = subparsers.add_parser("ai-models", help="List available models from Ollama / OpenAI-compatible server")
    p_ai_models.add_argument("--provider", choices=aia.VALID_AI_PROVIDERS, default=None)
    p_ai_models.add_argument("--llm-url", default=None)

    p_ai_pull = subparsers.add_parser("ai-pull-model", help="Pull/download an Ollama model using 'ollama pull'")
    p_ai_pull.add_argument("--model", required=True)
    p_ai_pull.add_argument("--provider", choices=aia.VALID_AI_PROVIDERS, default=None)
    p_ai_pull.add_argument("--llm-url", default=None)
    p_ai_pull.add_argument("--stream", action="store_true")

    p_ai_test = subparsers.add_parser("ai-test", help="Test LLM, SearXNG, and Ludusavi connectivity")
    p_ai_test.add_argument("--config-stdin", action="store_true")

    p_ai_warmup = subparsers.add_parser(
        "ai-warmup",
        help="Pre-load the configured LLM into RAM and prime its system-prompt KV cache",
    )
    p_ai_warmup.add_argument("--config-stdin", action="store_true")

    p_ai_pending = subparsers.add_parser(
        "ai-process-pending",
        help="Process deferred pending_llm decisions in one warm batch and unload afterwards",
    )
    p_ai_pending.add_argument("--include-errors", action="store_true")
    p_ai_pending.add_argument("--no-unload", action="store_true")

    p_ai_sched = subparsers.add_parser(
        "ai-schedule",
        help="Configure or install/enable/disable the nightly AI systemd timer",
    )
    p_ai_sched.add_argument(
        "--action",
        choices=("save", "install", "enable", "disable", "remove"),
        default="save",
    )
    p_ai_sched.add_argument("--times", default=None)

    p_ai_ludu = subparsers.add_parser("ai-sync-ludusavi", help="Download and index the Ludusavi PCGamingWiki manifest")
    p_ai_ludu.add_argument("--url", default=None)

    p_ai_triage = subparsers.add_parser("ai-triage-scan", help="Run AI triage on a saved clone scan report")
    p_ai_triage.add_argument("--clone", required=True)

    p_ai_games = subparsers.add_parser("ai-analyze-games", help="Scan master volume read-only for new games and run AI analysis")
    p_ai_games.add_argument("--force-all", action="store_true")

    subparsers.add_parser("ai-client-paths", help="Read plain-text client_local_paths.txt list")
    p_ai_cpaths = subparsers.add_parser("ai-save-client-paths", help="Validate and save client_local_paths.txt")
    p_ai_cpaths.add_argument("--text-stdin", action="store_true")

    return parser


def dispatch(args: argparse.Namespace, paths: ApiPaths) -> dict[str, Any]:
    cmd = args.command
    if cmd == "status":
        return cmd_status(paths)
    if cmd == "validate-times":
        return cmd_validate_times(args.times)
    if cmd == "validate-interval":
        return cmd_validate_interval(args.minutes)
    if cmd == "save-schedule":
        return cmd_save_schedule(paths, args)
    if cmd == "save-watcher":
        return cmd_save_watcher(paths, args)
    if cmd == "force-update":
        return cmd_force_update(paths, args)
    if cmd == "force-refresh":
        return cmd_force_refresh(paths, args)
    if cmd == "clone-changes":
        return cmd_clone_changes_state(paths, args)
    if cmd == "clone-changes-report":
        return cmd_clone_changes_report(paths, args)
    if cmd == "set-clone-protection":
        return cmd_set_clone_protection(paths, args)
    if cmd == "set-clone-auto-merge":
        return cmd_set_clone_auto_merge(paths, args)
    if cmd == "clone-whitelist":
        return cmd_clone_whitelist(paths, args)
    if cmd == "set-clone-whitelist":
        return cmd_set_clone_whitelist(paths, args)
    if cmd == "clone-master-state":
        return cmd_clone_master_state(paths, args)
    if cmd == "win-redirects":
        return cmd_win_redirects(paths, args)
    if cmd == "set-win-redirects":
        return cmd_set_win_redirects(paths, args)
    if cmd == "win-redirect-scripts":
        return cmd_win_redirect_scripts(paths, args)
    if cmd == "scan-clone-changes":
        return cmd_scan_clone_changes(paths, args)
    if cmd == "cancel-scan-clone-changes":
        return cmd_cancel_scan_clone_changes(paths, args)
    if cmd == "merge-clone-changes":
        return cmd_merge_clone_changes(paths, args)
    if cmd == "discard-clone-changes":
        return cmd_discard_clone_changes(paths, args)
    if cmd == "list-logs":
        return cmd_list_logs(paths)
    if cmd == "read-log":
        return cmd_read_log(paths, args.name, args.tail)
    if cmd == "journal":
        return cmd_journal(args.unit, args.lines)
    if cmd == "search-steam":
        return cmd_search_steam(args.query)
    if cmd == "browse-steam-f2p":
        return cmd_browse_steam_f2p(args)
    if cmd == "steam-dlcs":
        return cmd_steam_dlcs(args)
    if cmd == "steam-branches":
        return cmd_steam_branches(args)
    if cmd == "hoyo-catalog":
        return cmd_hoyo_catalog(args.regions)
    if cmd == "agl-catalog":
        return cmd_agl_catalog(paths, force_refresh=bool(getattr(args, "refresh", False)))
    if cmd == "agl-scan":
        return cmd_agl_scan(paths)
    if cmd == "agl-install":
        return cmd_install_agl(paths, args)
    if cmd == "agl-uninstall":
        return cmd_uninstall_agl(paths, args)
    if cmd == "scan-games":
        return cmd_scan_games(paths, args.regions)
    if cmd == "install-steam":
        return cmd_install_steam(paths, args)
    if cmd == "uninstall-steam":
        return cmd_uninstall_steam(paths, args)
    if cmd == "install-hoyo":
        return cmd_install_hoyo(paths, args)
    if cmd == "uninstall-hoyo":
        return cmd_uninstall_hoyo(paths, args)
    if cmd == "garena-status":
        return cmd_garena_status(paths)
    if cmd == "garena-set-path":
        return cmd_garena_set_path(paths, args)
    if cmd == "garena-scan":
        return cmd_garena_scan(paths, args)
    if cmd == "garena-action":
        return cmd_garena_action(paths, args)
    if cmd == "batch-games":
        return cmd_batch_games(paths, args)
    if cmd == "queue-add":
        return cmd_queue_add(paths, args)
    if cmd == "queue-remove":
        return cmd_queue_remove(paths, args)
    if cmd == "queue-clear":
        return cmd_queue_clear(paths, args)
    if cmd == "queue-start":
        return cmd_queue_start(paths, args)
    if cmd == "cancel-job":
        return cmd_cancel_job(paths, args)
    if cmd == "set-master-expose":
        return cmd_set_master_expose(paths, args.expose)
    if cmd == "maintenance-mount":
        return cmd_maintenance_mount(paths, args)
    if cmd == "vm-power":
        return cmd_vm_power(paths, args.action)
    if cmd == "read-vm-log":
        return cmd_read_vm_log(paths, args.source, args.name, args.tail)
    if cmd == "fco-set-backend":
        return cmd_fco_set_backend(paths, args)
    if cmd == "set-legacy-vm-update":
        return cmd_set_legacy_vm_update(paths, args.enabled)
    if cmd == "fco-wine-setup":
        return _launch_fco_wine_host_session(
            paths,
            mode="setup",
            installer=args.installer,
            vnc_port=args.vnc_port,
            novnc_port=args.novnc_port,
            record_setup=bool(args.record_setup),
        )
    if cmd == "fco-wine-import":
        return _launch_fco_wine_host_session(paths, mode="import")
    if cmd == "fco-wine-live-frame":
        return cmd_fco_wine_live_frame(paths)
    if cmd == "fco-wine-read-recording":
        return cmd_fco_wine_read_recording(paths, args.name, args.offset, args.length)
    if cmd == "fco-wine-delete-recording":
        return cmd_fco_wine_delete_recording(paths, args.name)
    if cmd == "storage-status":
        return cmd_storage_status(
            paths,
            include_health=bool(getattr(args, "include_health", False)),
            force_smart=bool(getattr(args, "force_smart", False)),
            health_ttl_sec=getattr(args, "health_ttl_sec", None),
        )
    if cmd == "save-storage-paths":
        return cmd_save_storage_paths(paths, args)
    if cmd == "storage-partition-format":
        return cmd_storage_partition_format(paths, args)
    if cmd == "storage-vg":
        return cmd_storage_vg(paths, args)
    if cmd == "storage-vg-remove":
        return cmd_storage_vg_remove(paths, args)
    if cmd == "storage-pv-remove":
        return cmd_storage_pv_remove(paths, args)
    if cmd == "storage-lv-create":
        return cmd_storage_lv_create(paths, args)
    if cmd == "storage-lv-remove":
        return cmd_storage_lv_remove(paths, args)
    if cmd == "storage-raid-setup":
        return cmd_storage_raid_setup(paths, args)
    if cmd == "storage-cache-attach":
        return cmd_storage_cache_attach(paths, args)
    if cmd == "storage-cache-tune":
        return cmd_storage_cache_tune(paths, args)
    if cmd == "storage-cache-detach":
        return cmd_storage_cache_detach(paths, args)
    if cmd == "storage-mount":
        return cmd_storage_mount(paths, args)
    if cmd == "storage-disk-plan":
        return cmd_storage_disk_plan(paths, args)
    if cmd == "storage-part-add":
        return cmd_storage_part_add(paths, args)
    if cmd == "storage-part-delete":
        return cmd_storage_part_delete(paths, args)
    if cmd == "storage-unmount":
        return cmd_storage_unmount(paths, args)
    if cmd == "storage-setup-staging":
        return cmd_storage_setup_staging(paths, args)
    if cmd == "add-clone":
        return cmd_add_clone(paths, args)
    if cmd == "remove-clone":
        return cmd_remove_clone(paths, args)
    if cmd == "set-target-iqn":
        return cmd_set_target_iqn(paths, args)
    if cmd == "provision-master-iscsi":
        return cmd_provision_master_iscsi(paths, args)
    if cmd == "set-master-initiator":
        return cmd_set_master_initiator(paths, args)
    if cmd == "set-clone-initiator":
        return cmd_set_clone_initiator(paths, args)
    if cmd == "set-clone-boot-autostart":
        return cmd_set_clone_boot_autostart(paths, args)
    if cmd == "storage-md-create":
        return cmd_storage_md_create(paths, args)
    if cmd == "storage-md-manage":
        return cmd_storage_md_manage(paths, args)
    if cmd == "storage-md-delete":
        return cmd_storage_md_delete(paths, args)
    if cmd == "storage-delete-ptable":
        return cmd_storage_delete_ptable(paths, args)
    if cmd == "storage-setup-mode":
        return cmd_storage_setup_mode(paths, args)
    if cmd == "storage-health":
        return cmd_storage_health(paths, args)
    if cmd == "storage-disk-activity":
        return cmd_storage_disk_activity(paths, args)
    if cmd == "clone-activity":
        return cmd_clone_activity(paths, args)
    if cmd == "storage-zfs-pool-create":
        return cmd_storage_zfs_pool_create(paths, args)
    if cmd == "storage-zfs-pool-manage":
        return cmd_storage_zfs_pool_manage(paths, args)
    if cmd == "storage-zfs-pool-destroy":
        return cmd_storage_zfs_pool_destroy(paths, args)
    if cmd == "storage-zfs-zvol-create":
        return cmd_storage_zfs_zvol_create(paths, args)
    if cmd == "storage-zfs-dataset-create":
        return cmd_storage_zfs_dataset_create(paths, args)
    if cmd == "storage-zfs-set-props":
        return cmd_storage_zfs_set_props(paths, args)
    if cmd == "storage-zfs-dataset-destroy":
        return cmd_storage_zfs_dataset_destroy(paths, args)
    if cmd == "storage-zfs-snapshot-create":
        return cmd_storage_zfs_snapshot_create(paths, args)
    if cmd == "storage-zfs-snapshot-rollback":
        return cmd_storage_zfs_snapshot_rollback(paths, args)
    if cmd == "storage-zfs-snapshot-destroy":
        return cmd_storage_zfs_snapshot_destroy(paths, args)
    if cmd == "storage-zfs-snapshot-gc":
        return cmd_storage_zfs_snapshot_gc(paths, args)
    if cmd == "storage-zfs-clone-create":
        return cmd_storage_zfs_clone_create(paths, args)
    if cmd == "storage-zfs-tuning":
        return cmd_storage_zfs_tuning(paths, args)
    if cmd == "storage-zfs-setup-stack":
        return cmd_storage_zfs_setup_stack(paths, args)
    if cmd == "ai-status":
        return cmd_ai_status(paths, args)
    if cmd == "ai-set-config":
        return cmd_ai_set_config(paths, args)
    if cmd == "ai-decisions":
        return cmd_ai_decisions(paths, args)
    if cmd == "ai-decision-action":
        return cmd_ai_decision_action(paths, args)
    if cmd == "ai-clear-decisions":
        return cmd_ai_clear_decisions(paths, args)
    if cmd == "ai-models":
        return cmd_ai_models(paths, args)
    if cmd == "ai-pull-model":
        return cmd_ai_pull_model(paths, args)
    if cmd == "ai-test":
        return cmd_ai_test(paths, args)
    if cmd == "ai-warmup":
        return cmd_ai_warmup(paths, args)
    if cmd == "ai-process-pending":
        return cmd_ai_process_pending(paths, args)
    if cmd == "ai-schedule":
        return cmd_ai_schedule(paths, args)
    if cmd == "ai-sync-ludusavi":
        return cmd_ai_sync_ludusavi(paths, args)
    if cmd == "ai-triage-scan":
        return cmd_ai_triage_scan(paths, args)
    if cmd == "ai-analyze-games":
        return cmd_ai_analyze_games(paths, args)
    if cmd == "ai-client-paths":
        return cmd_ai_client_paths(paths, args)
    if cmd == "ai-save-client-paths":
        return cmd_ai_save_client_paths(paths, args)
    raise ApiError("UNKNOWN_COMMAND", f"Unsupported command: {cmd}", exit_code=2)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    cockpit_mode = "--cockpit" in raw_argv
    parser = build_arg_parser()

    try:
        args = parser.parse_args(raw_argv)
        cockpit_mode = bool(args.cockpit)
        paths = ApiPaths.from_env()
        payload = dispatch(args, paths)
        if payload is not None:
            print(json.dumps(payload, separators=(",", ":")))
        return 0
    except ApiError as exc:
        print(json.dumps(exc.to_payload(), separators=(",", ":")))
        return 0 if cockpit_mode else exc.exit_code
    except Exception as exc:  # pragma: no cover - defensive fallback
        payload = ApiError("INTERNAL_ERROR", str(exc)).to_payload()
        print(json.dumps(payload, separators=(",", ":")))
        return 0 if cockpit_mode else 1


if __name__ == "__main__":
    sys.exit(main())
