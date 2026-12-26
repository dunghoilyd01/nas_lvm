#!/usr/bin/env python3
"""
AI Mode Advisor & Autonomous Decision Engine (`ai_advisor.py`)
==============================================================
Optional, Python-stdlib-only AI decision engine for `nas_updater` with a 3-state
mode switch:

  - ``off``      : Completely disabled (zero network calls, zero model loads).
  - ``advisory`` : Detects new games, grounds unknown folders with the
                   Ludusavi Manifest + SearXNG, runs Stage 1 deterministic
                   fast-path rules plus the configured LLM (starter:
                   ``qwen3.5:2b``, dynamically changeable), and logs every
                   decision to ``ai_decisions.json`` (Cockpit "AI Decisions"
                   tab) with ZERO changes to disk/configs.
  - ``on``       : Same pipeline, plus automatically applies high-confidence,
                   policy-verified decisions to ``clone_whitelist.json``,
                   ``win_redirects.json``, and eligible non-executable clone
                   merge files on ``lv_game_master``. Always fails closed on
                   executables, unsafe paths, low confidence, or offline APIs.

Design constraints for a 4-core / 8 GB RAM NAS:
  - Zero external Python dependencies (uses ``urllib.request`` only).
  - Keeps ``qwen3.5:2b`` warm in RAM (``keep_alive="-1"``) so its system prompt
    KV cache stays hot across disconnects (~2.1 GB RAM, fitting alongside a
    2.6 GB ``tiny10`` VM), caps context (``num_ctx=2048``) and CPU threads
    (``num_thread=3``), and optionally skips inference while ``tiny10`` is
    running so CPU/RAM stay protected.
  - Stage 1 deterministic rules + Ludusavi exact install-dir matching resolve
    obvious shader caches, configs, telemetry/logs, and blocked binaries in
    < 1 ms without touching SearXNG or Ollama.
  - Knowledge grounding caches both ``ludusavi-manifest`` (plus an in-memory
    index cache) and SearXNG responses on disk under ``<state_dir>/ai_cache/``.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

# Avoid writing root-owned __pycache__/*.pyc inside the user's repo when invoked via sudo/systemd
if os.geteuid() == 0:
    sys.dont_write_bytecode = True

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import nas_common as nc

VALID_AI_MODES: tuple[str, ...] = ("off", "advisory", "on")
VALID_AI_PROVIDERS: tuple[str, ...] = ("ollama", "openai_compatible")
VALID_CATEGORIES: tuple[str, ...] = (
    "shared_game_asset",
    "shader_cache",
    "user_config",
    "ephemeral_junk",
    "suspicious_review",
)
VALID_ACTIONS: tuple[str, ...] = (
    "merge_and_whitelist",
    "merge_once",
    "add_win_redirect",
    "ignore",
    "manual_review",
)
VALID_DECISION_STATUSES: tuple[str, ...] = (
    "advisory_logged",
    "applied",
    "applied_ignored",
    "skipped_low_confidence",
    "blocked_by_policy",
    "approved_by_user",
    "dismissed",
    "error",
)

DEFAULT_STATE_DIR = Path("/var/lib/nas-game-updater")
AI_CONFIG_FILENAME = "ai_config.json"
AI_DECISIONS_FILENAME = "ai_decisions.json"
AI_KNOWN_GAMES_FILENAME = "ai_known_games.json"
AI_CACHE_DIRNAME = "ai_cache"
LUDUSAVI_RAW_FILENAME = "ludusavi_manifest.yaml"
LUDUSAVI_INDEX_FILENAME = "ludusavi_index.json"
SEARCH_CACHE_FILENAME = "search_cache.json"
FOLDER_DECISION_CACHE_FILENAME = "folder_decisions.json"

DEFAULT_AI_MODEL = "qwen3.5:2b"
DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_SEARXNG_URL = "http://127.0.0.1:8080"
DEFAULT_LUDUSAVI_URL = (
    "https://raw.githubusercontent.com/mtkennerly/ludusavi-manifest/master/data/manifest.yaml"
)
DEFAULT_KEEP_ALIVE = "-1"
DEFAULT_NUM_CTX = 2048
DEFAULT_NUM_THREAD = 3
DEFAULT_NUM_BATCH = 128
DEFAULT_NUM_PREDICT = 256
DEFAULT_LLM_TIMEOUT_SEC = 180.0
DEFAULT_SEARXNG_TIMEOUT_SEC = 10.0
DEFAULT_SEARXNG_MAX_RESULTS = 5
DEFAULT_MIN_CONFIDENCE = 0.85
DEFAULT_CACHE_TTL_HOURS = 168.0  # 7 days
MAX_DECISIONS_LOG = 500
MAX_FOLDER_CACHE_ENTRIES = 1000
MAX_HTTP_JSON_BYTES = 4 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
AI_TRIAGE_LOCK_FILENAME = ".ai_triage.lock"
_PROMPT_CACHE_VERSION = "v2"
_VM_STATE_CACHE_TTL_SEC = 15.0

# Stage 1 deterministic fast-path rule tables
_FAST_SHARED_ASSET_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".pak",
        ".block",
        ".pck",
        ".blk",
        ".bytes",
        ".ucas",
        ".utoc",
        ".vpk",
        ".bundle",
        ".wem",
        ".bnk",
        ".awb",
        ".acb",
        ".usm",
        ".bk2",
    }
)
_FAST_SHADER_DIR_NAMES: frozenset[str] = frozenset(
    {
        "pso",
        "pso_cache",
        "psocache",
        "shadercache",
        "shader_cache",
        "shadercaches",
        "d3dscache",
        "gpucache",
        "pipelinecache",
        "dxvk-cache",
        "vkd3d-cache",
        "nvidiacache",
        "amdxc",
    }
)
_FAST_SHADER_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".upipelinecache",
        ".ushaderprecache",
        ".dxvk-cache",
        ".vkd3d-cache",
        ".shadercache",
        ".pso",
    }
)
_FAST_JUNK_DIR_NAMES: frozenset[str] = frozenset(
    {
        "telemetry",
        "apm",
        "analytics",
        "logs",
        "log",
        "crashdumps",
        "crashes",
        "crashreport",
        "crashreports",
        "crashhandler",
        "webcache",
        "webcaches",
        "code cache",
        "cefcache",
        "hoyopass",
        "temp",
        "tmp",
        "downloading",
    }
)
_FAST_JUNK_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".log",
        ".dmp",
        ".mdmp",
        ".tmp",
        ".part",
    }
)
_FAST_JUNK_FILENAME_PREFIXES: tuple[str, ...] = (
    "telemetry.",
    "gamelogplugin.",
    "kibanaservice",
    "loguploadservice",
    "crashreport",
    "apm_",
)
_FAST_CONFIG_DIR_NAMES: frozenset[str] = frozenset(
    {
        "config",
        "configs",
        "usersettings",
        "savegames",
        "savedgames",
    }
)
_FAST_CONFIG_PLATFORM_SUBDIRS: frozenset[str] = frozenset(
    {
        "windows",
        "windowsnoeditor",
        "windowsclient",
        "win64",
        "pc",
    }
)
_FAST_CONFIG_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".ini",
        ".cfg",
        ".conf",
        ".json",
        ".xml",
        ".yaml",
        ".yml",
        ".sav",
        ".save",
        ".dat",
        ".toml",
        ".txt",
    }
)
_FAST_CONFIG_MAX_BYTES = 50 * 1024 * 1024

# Process-local caches to avoid re-parsing the ~16 MB Ludusavi JSON per folder
_LUDUSAVI_MEM_LOCK = threading.Lock()
_LUDUSAVI_INDEX_CACHE: dict[str, tuple[int, int, Mapping[str, Any]]] = {}
_LUDUSAVI_LOOKUP_CACHE: dict[tuple[str, int, int, str, str], dict[str, Any]] = {}
_SEARCH_CACHE_THREAD_LOCK = threading.Lock()

_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$")
_KEEP_ALIVE_RE = re.compile(r"^(?:-1|0|\d+(?:ms|s|m|h))$")
_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_SPINNER_RE = re.compile(r"[\u2800-\u28ff]+")
DEFAULT_OLLAMA_PULL_TIMEOUT_SEC = 1800.0

# Standard PCGamingWiki / Ludusavi placeholders
_INSTALL_DIR_PLACEHOLDERS = ("<base>/", "<game>/", "<root>/")
_CLIENT_LOCAL_PLACEHOLDERS = (
    "<winappdata>",
    "<winlocalappdata>",
    "<winlocalappdatalow>",
    "<windocuments>",
    "<winpublic>",
    "<winprogramdata>",
    "<windir>",
    "<home>",
    "<xdgconfig>",
    "<xdgdata>",
    "<storeuserid>",
    "<osusername>",
)

# Shallow-scan hints for proactive new-game folder analysis
_PROACTIVE_SHADER_DIR_HINTS: frozenset[str] = frozenset(
    {
        "shadercache",
        "shaders",
        "d3dscache",
        "pso",
        "pipelinecache",
        "gpucache",
        "dxvk-cache",
        "vkd3d-cache",
    }
)
_PROACTIVE_CONFIG_DIR_HINTS: frozenset[str] = frozenset(
    {
        "config",
        "configs",
        "settings",
        "usersettings",
        "profiles",
        "saved",
    }
)
_PROACTIVE_RESOURCE_DIR_HINTS: frozenset[str] = frozenset(
    {
        "resources",
        "persistent",
        "paks",
        "audio",
        "voice",
        "voicepacks",
        "lang",
        "dlc",
        "patches",
        "hotfix",
        "updates",
        "download",
        "assets",
    }
)
_SKIP_STANDALONE_TOP_DIRS: frozenset[str] = frozenset(
    {
        "windows",
        "program files",
        "program files (x86)",
        "programdata",
        "$recycle.bin",
        "system volume information",
        "boot",
        "efi",
        "recovery",
        "$winreagent",
        "$windows.~bt",
        "$windows.~ws",
        "perflogs",
        "users",
        "documents and settings",
        "steamlibrary",
        "hoyo",
        ".nas_winlinks",
        ".nas_winlinks_client",
        ".nas_defaults",
        ".nas_redirects.json",
        "_garena_pdata",
        "lost+found",
    }
)


class AiAdvisorError(RuntimeError):
    """Raised on validation or operational errors inside the AI advisor."""


# ---------------------------------------------------------------------------
# Path, Lock & Atomic JSON Helpers
# ---------------------------------------------------------------------------


def state_dir(explicit: Path | str | None = None) -> Path:
    if explicit:
        return Path(explicit)
    raw = os.environ.get("NAS_CLONE_STATE_DIR", "").strip()
    if raw:
        return Path(raw)
    return DEFAULT_STATE_DIR


def config_path(base: Path | str | None = None) -> Path:
    return state_dir(base) / AI_CONFIG_FILENAME


def decisions_path(base: Path | str | None = None) -> Path:
    return state_dir(base) / AI_DECISIONS_FILENAME


def known_games_path(base: Path | str | None = None) -> Path:
    return state_dir(base) / AI_KNOWN_GAMES_FILENAME


def cache_dir(base: Path | str | None = None) -> Path:
    return state_dir(base) / AI_CACHE_DIRNAME


def _now() -> float:
    return time.time()


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(float(epoch)).astimezone().isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return None


def _state_lock_fd(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / ".ai_state.lock"
    fp = open(lock_path, "a+", encoding="utf-8")
    fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
    return fp


def _release_lock(fp) -> None:
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
    finally:
        fp.close()


def _read_json(path: Path) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fp:
            return json.load(fp)
    except (OSError, json.JSONDecodeError):
        return None


def _atomic_write_json(path: Path, payload: Any, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, indent=2, sort_keys=True)
            fp.write("\n")
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _sanitize_text(raw: Any, max_len: int = 400) -> str:
    txt = _CONTROL_CHARS_RE.sub(" ", str(raw or "")).strip()
    txt = re.sub(r"\s+", " ", txt)
    if len(txt) > max_len:
        return txt[: max_len - 1].rstrip() + "…"
    return txt


def _slugify(text: str, max_len: int = 32) -> str:
    slug = _SLUG_RE.sub("-", str(text or "").strip().lower()).strip("-")
    if not slug:
        slug = "item"
    return slug[:max_len].strip("-") or "item"


def validate_http_url(raw: str, *, allow_empty: bool = False, label: str = "URL") -> str:
    cleaned = str(raw or "").strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise AiAdvisorError(f"{label} cannot be empty.")
    parsed = urlparse.urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https"):
        raise AiAdvisorError(f"{label} must use http:// or https:// (got {cleaned!r}).")
    if not parsed.hostname:
        raise AiAdvisorError(f"{label} must include a valid hostname (got {cleaned!r}).")
    if parsed.username or parsed.password:
        raise AiAdvisorError(f"{label} must not embed credentials.")
    return cleaned.rstrip("/")


def normalize_mode(raw: Any) -> str:
    val = str(raw or "off").strip().lower()
    if val not in VALID_AI_MODES:
        raise AiAdvisorError(
            f"Invalid AI mode {raw!r}. Must be one of: {', '.join(VALID_AI_MODES)}."
        )
    return val


def normalize_provider(raw: Any) -> str:
    val = str(raw or "ollama").strip().lower()
    if val not in VALID_AI_PROVIDERS:
        raise AiAdvisorError(
            f"Invalid AI provider {raw!r}. Must be one of: {', '.join(VALID_AI_PROVIDERS)}."
        )
    return val


def normalize_model(raw: Any) -> str:
    val = str(raw or DEFAULT_AI_MODEL).strip()
    if not val or not _MODEL_NAME_RE.fullmatch(val):
        raise AiAdvisorError(
            f"Invalid model name {raw!r}. Use letters, digits, '.', '_', ':', '/', '+', '-'."
        )
    return val


def default_config(*, env_file: Path | None = None) -> dict[str, Any]:
    """Return built-in AI Mode defaults (honoring optional NAS_AI_* env overrides)."""

    def _env(key: str, fallback: str) -> str:
        val = nc.resolve_env_value(key, "", env_file=env_file)
        return val if val else fallback

    raw_mode = _env("NAS_AI_MODE", "off").lower()
    mode = raw_mode if raw_mode in VALID_AI_MODES else "off"
    raw_provider = _env("NAS_AI_PROVIDER", "ollama").lower()
    provider = raw_provider if raw_provider in VALID_AI_PROVIDERS else "ollama"
    raw_model = _env("NAS_AI_MODEL", DEFAULT_AI_MODEL)
    model = raw_model if _MODEL_NAME_RE.fullmatch(raw_model) else DEFAULT_AI_MODEL

    return {
        "version": 1,
        "mode": mode,
        "provider": provider,
        "model": model,
        "llm_url": _env("NAS_AI_LLM_URL", _env("NAS_AI_OLLAMA_URL", DEFAULT_OLLAMA_URL)).rstrip("/"),
        "api_key_env": _env("NAS_AI_API_KEY_ENV", ""),
        "keep_alive": _env("NAS_AI_KEEP_ALIVE", DEFAULT_KEEP_ALIVE),
        "num_ctx": DEFAULT_NUM_CTX,
        "num_thread": DEFAULT_NUM_THREAD,
        "num_batch": DEFAULT_NUM_BATCH,
        "num_predict": DEFAULT_NUM_PREDICT,
        "disable_thinking": True,
        "enable_fast_rules": True,
        "llm_timeout_sec": DEFAULT_LLM_TIMEOUT_SEC,
        "skip_when_vm_running": True,
        "min_confidence": DEFAULT_MIN_CONFIDENCE,
        "ludusavi_enabled": True,
        "ludusavi_url": _env("NAS_AI_LUDUSAVI_URL", DEFAULT_LUDUSAVI_URL),
        "ludusavi_cache_ttl_hours": DEFAULT_CACHE_TTL_HOURS,
        "searxng_enabled": True,
        "searxng_url": _env("NAS_AI_SEARXNG_URL", DEFAULT_SEARXNG_URL).rstrip("/"),
        "searxng_timeout_sec": DEFAULT_SEARXNG_TIMEOUT_SEC,
        "searxng_max_results": DEFAULT_SEARXNG_MAX_RESULTS,
        "search_cache_ttl_hours": DEFAULT_CACHE_TTL_HOURS,
        "enable_new_game_detection": True,
        "enable_local_folder_redirects": True,
        "enable_resource_merge": True,
        "updated_at": None,
        "updated_at_iso": None,
        "source": "default",
    }


def _coerce_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on", "y"):
        return True
    if s in ("0", "false", "no", "off", "n"):
        return False
    return default


def _coerce_int(val: Any, default: int, *, low: int, high: int, label: str) -> int:
    if val is None or val == "":
        return default
    try:
        num = int(val)
    except (TypeError, ValueError) as exc:
        raise AiAdvisorError(f"{label} must be an integer.") from exc
    if num < low or num > high:
        raise AiAdvisorError(f"{label} must be between {low} and {high}.")
    return num


def _coerce_float(val: Any, default: float, *, low: float, high: float, label: str) -> float:
    if val is None or val == "":
        return default
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise AiAdvisorError(f"{label} must be a number.") from exc
    if num < low or num > high:
        raise AiAdvisorError(f"{label} must be between {low} and {high}.")
    return num


def normalize_config(
    raw: Mapping[str, Any] | None,
    *,
    base_defaults: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    defaults = dict(base_defaults or default_config())
    if not isinstance(raw, Mapping):
        return defaults
    merged = dict(defaults)
    for k, v in raw.items():
        if v is not None:
            merged[k] = v

    mode = normalize_mode(merged.get("mode", "off"))
    provider = normalize_provider(merged.get("provider", "ollama"))
    model = normalize_model(merged.get("model", DEFAULT_AI_MODEL))
    llm_url = validate_http_url(str(merged.get("llm_url") or DEFAULT_OLLAMA_URL), label="LLM URL")

    api_key_env = str(merged.get("api_key_env") or "").strip()
    if api_key_env and not _ENV_VAR_RE.fullmatch(api_key_env):
        raise AiAdvisorError(
            f"Invalid api_key_env {api_key_env!r}. Must be an environment variable name."
        )

    keep_alive = str(merged.get("keep_alive") or DEFAULT_KEEP_ALIVE).strip()
    if not _KEEP_ALIVE_RE.fullmatch(keep_alive):
        raise AiAdvisorError(
            f"Invalid keep_alive {keep_alive!r}. Examples: '0', '60s', '2m', '5m', '-1'."
        )

    num_ctx = _coerce_int(merged.get("num_ctx"), DEFAULT_NUM_CTX, low=512, high=65536, label="num_ctx")
    num_thread = _coerce_int(
        merged.get("num_thread"), DEFAULT_NUM_THREAD, low=1, high=64, label="num_thread"
    )
    num_batch = _coerce_int(
        merged.get("num_batch"), DEFAULT_NUM_BATCH, low=16, high=2048, label="num_batch"
    )
    num_predict = _coerce_int(
        merged.get("num_predict"), DEFAULT_NUM_PREDICT, low=64, high=2048, label="num_predict"
    )
    llm_timeout_sec = _coerce_float(
        merged.get("llm_timeout_sec"), DEFAULT_LLM_TIMEOUT_SEC, low=5.0, high=600.0, label="llm_timeout_sec"
    )
    min_confidence = _coerce_float(
        merged.get("min_confidence"), DEFAULT_MIN_CONFIDENCE, low=0.50, high=0.99, label="min_confidence"
    )

    ludusavi_enabled = _coerce_bool(merged.get("ludusavi_enabled"), True)
    ludusavi_url = validate_http_url(
        str(merged.get("ludusavi_url") or DEFAULT_LUDUSAVI_URL),
        allow_empty=not ludusavi_enabled,
        label="Ludusavi manifest URL",
    )
    ludusavi_ttl = _coerce_float(
        merged.get("ludusavi_cache_ttl_hours"),
        DEFAULT_CACHE_TTL_HOURS,
        low=1.0,
        high=8760.0,
        label="ludusavi_cache_ttl_hours",
    )

    searxng_enabled = _coerce_bool(merged.get("searxng_enabled"), True)
    searxng_url = validate_http_url(
        str(merged.get("searxng_url") or DEFAULT_SEARXNG_URL),
        allow_empty=not searxng_enabled,
        label="SearXNG URL",
    )
    searxng_timeout = _coerce_float(
        merged.get("searxng_timeout_sec"),
        DEFAULT_SEARXNG_TIMEOUT_SEC,
        low=1.0,
        high=120.0,
        label="searxng_timeout_sec",
    )
    searxng_max_results = _coerce_int(
        merged.get("searxng_max_results"),
        DEFAULT_SEARXNG_MAX_RESULTS,
        low=1,
        high=15,
        label="searxng_max_results",
    )
    search_ttl = _coerce_float(
        merged.get("search_cache_ttl_hours"),
        DEFAULT_CACHE_TTL_HOURS,
        low=1.0,
        high=8760.0,
        label="search_cache_ttl_hours",
    )

    updated_at = merged.get("updated_at")
    return {
        "version": 1,
        "mode": mode,
        "provider": provider,
        "model": model,
        "llm_url": llm_url,
        "api_key_env": api_key_env,
        "keep_alive": keep_alive,
        "num_ctx": num_ctx,
        "num_thread": num_thread,
        "num_batch": num_batch,
        "num_predict": num_predict,
        "disable_thinking": _coerce_bool(merged.get("disable_thinking"), True),
        "enable_fast_rules": _coerce_bool(merged.get("enable_fast_rules"), True),
        "llm_timeout_sec": llm_timeout_sec,
        "skip_when_vm_running": _coerce_bool(merged.get("skip_when_vm_running"), True),
        "min_confidence": round(min_confidence, 4),
        "ludusavi_enabled": ludusavi_enabled,
        "ludusavi_url": ludusavi_url,
        "ludusavi_cache_ttl_hours": ludusavi_ttl,
        "searxng_enabled": searxng_enabled,
        "searxng_url": searxng_url,
        "searxng_timeout_sec": searxng_timeout,
        "searxng_max_results": searxng_max_results,
        "search_cache_ttl_hours": search_ttl,
        "enable_new_game_detection": _coerce_bool(merged.get("enable_new_game_detection"), True),
        "enable_local_folder_redirects": _coerce_bool(
            merged.get("enable_local_folder_redirects"), True
        ),
        "enable_resource_merge": _coerce_bool(merged.get("enable_resource_merge"), True),
        "updated_at": updated_at if isinstance(updated_at, (int, float)) else None,
        "updated_at_iso": _iso(updated_at) if isinstance(updated_at, (int, float)) else None,
        "source": str(merged.get("source") or "default"),
    }


def get_config(base: Path | str | None = None, *, env_file: Path | None = None) -> dict[str, Any]:
    root = state_dir(base)
    defaults = default_config(env_file=env_file)
    raw = _read_json(config_path(root))
    if not isinstance(raw, Mapping):
        return defaults
    try:
        cfg = normalize_config(raw, base_defaults=defaults)
        cfg["source"] = "custom"
        return cfg
    except AiAdvisorError:
        return defaults


def set_config(
    updates: Mapping[str, Any],
    base: Path | str | None = None,
    *,
    env_file: Path | None = None,
) -> dict[str, Any]:
    root = state_dir(base)
    current = get_config(root, env_file=env_file)
    merged = dict(current)
    merged.update(updates)
    merged["updated_at"] = _now()
    merged["source"] = "custom"
    normalized = normalize_config(merged, base_defaults=current)
    fp = _state_lock_fd(root)
    try:
        _atomic_write_json(config_path(root), normalized)
    finally:
        _release_lock(fp)
    return normalized


def get_ai_mode(base: Path | str | None = None) -> str:
    return str(get_config(base).get("mode") or "off")


def is_ai_active(base: Path | str | None = None) -> bool:
    return get_ai_mode(base) in ("advisory", "on")


# ---------------------------------------------------------------------------
# Decision Log Storage (`ai_decisions.json`)
# ---------------------------------------------------------------------------


def get_decisions(
    base: Path | str | None = None,
    *,
    mode: str | None = None,
    status: str | None = None,
    category: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    raw = _read_json(decisions_path(base))
    items = list(raw.get("decisions") or []) if isinstance(raw, Mapping) else []
    out: list[dict[str, Any]] = []
    for entry in items:
        if not isinstance(entry, Mapping):
            continue
        if mode and str(entry.get("mode") or "").lower() != mode.lower():
            continue
        if status and str(entry.get("status") or "").lower() != status.lower():
            continue
        if category and str(entry.get("category") or "").lower() != category.lower():
            continue
        out.append(dict(entry))
        if limit > 0 and len(out) >= limit:
            break
    return out


def decision_stats(base: Path | str | None = None) -> dict[str, int]:
    items = get_decisions(base, limit=0)
    stats = {
        "total": len(items),
        "advisory_logged": 0,
        "applied": 0,
        "applied_ignored": 0,
        "skipped_low_confidence": 0,
        "blocked_by_policy": 0,
        "approved_by_user": 0,
        "dismissed": 0,
        "error": 0,
    }
    for entry in items:
        st = str(entry.get("status") or "")
        if st in stats:
            stats[st] += 1
    return stats


def record_decision(
    entry: Mapping[str, Any],
    base: Path | str | None = None,
) -> dict[str, Any]:
    root = state_dir(base)
    now = _now()
    rec = dict(entry)
    if "id" not in rec or not rec["id"]:
        target_str = str(rec.get("target_path") or "")
        digest = hashlib.sha1(f"{now}:{target_str}".encode("utf-8")).hexdigest()[:8]
        rec["id"] = f"aid-{int(now * 1000)}-{digest}"
    rec.setdefault("timestamp", now)
    rec["timestamp_iso"] = _iso(rec["timestamp"])
    rec["mode"] = str(rec.get("mode") or "advisory").lower()
    rec["status"] = str(rec.get("status") or "advisory_logged")
    rec["applied"] = bool(rec.get("applied", False))
    rec["reason"] = _sanitize_text(rec.get("reason") or "", max_len=600)

    fp = _state_lock_fd(root)
    try:
        raw = _read_json(decisions_path(root))
        existing = list(raw.get("decisions") or []) if isinstance(raw, Mapping) else []
        existing.insert(0, rec)
        if len(existing) > MAX_DECISIONS_LOG:
            existing = existing[:MAX_DECISIONS_LOG]
        _atomic_write_json(
            decisions_path(root),
            {"version": 1, "updated_at": now, "decisions": existing},
        )
    finally:
        _release_lock(fp)
    return rec


def update_decision_status(
    decision_id: str,
    *,
    status: str,
    applied: bool | None = None,
    applied_summary: str | None = None,
    base: Path | str | None = None,
) -> dict[str, Any]:
    root = state_dir(base)
    if status not in VALID_DECISION_STATUSES:
        raise AiAdvisorError(f"Invalid decision status: {status!r}")
    fp = _state_lock_fd(root)
    try:
        raw = _read_json(decisions_path(root))
        items = list(raw.get("decisions") or []) if isinstance(raw, Mapping) else []
        target: dict[str, Any] | None = None
        for item in items:
            if isinstance(item, dict) and str(item.get("id")) == str(decision_id):
                item["status"] = status
                if applied is not None:
                    item["applied"] = bool(applied)
                if applied_summary is not None:
                    item["applied_summary"] = _sanitize_text(applied_summary, max_len=400)
                item["acted_at"] = _now()
                item["acted_at_iso"] = _iso(item["acted_at"])
                target = dict(item)
                break
        if target is None:
            raise AiAdvisorError(f"AI decision {decision_id!r} not found.")
        _atomic_write_json(
            decisions_path(root),
            {"version": 1, "updated_at": _now(), "decisions": items},
        )
        return target
    finally:
        _release_lock(fp)


def clear_folder_decision_cache(base: Path | str | None = None) -> int:
    root = state_dir(base)
    cache_file = cache_dir(root) / FOLDER_DECISION_CACHE_FILENAME
    fp = _state_lock_fd(root)
    try:
        raw = _read_json(cache_file)
        prev = len(raw.get("entries") or {}) if isinstance(raw, Mapping) else 0
        if cache_file.exists():
            _atomic_write_json(cache_file, {"version": 1, "entries": {}})
        return prev
    finally:
        _release_lock(fp)


def clear_decisions(base: Path | str | None = None) -> int:
    root = state_dir(base)
    cache_file = cache_dir(root) / FOLDER_DECISION_CACHE_FILENAME
    fp = _state_lock_fd(root)
    try:
        raw = _read_json(decisions_path(root))
        prev = len(raw.get("decisions") or []) if isinstance(raw, Mapping) else 0
        _atomic_write_json(
            decisions_path(root),
            {"version": 1, "updated_at": _now(), "decisions": []},
        )
        if cache_file.exists():
            _atomic_write_json(cache_file, {"version": 1, "entries": {}})
        return prev
    finally:
        _release_lock(fp)


# ---------------------------------------------------------------------------
# Known Games Registry (`ai_known_games.json`)
# ---------------------------------------------------------------------------


def get_known_games(base: Path | str | None = None) -> dict[str, dict[str, Any]]:
    raw = _read_json(known_games_path(base))
    if not isinstance(raw, Mapping):
        return {}
    games = raw.get("games")
    if not isinstance(games, Mapping):
        return {}
    return {str(k): dict(v) for k, v in games.items() if isinstance(v, Mapping)}


def _save_known_games(games: Mapping[str, Mapping[str, Any]], base: Path | str | None = None) -> None:
    root = state_dir(base)
    fp = _state_lock_fd(root)
    try:
        _atomic_write_json(
            known_games_path(root),
            {
                "version": 1,
                "updated_at": _now(),
                "games": {str(k): dict(v) for k, v in games.items()},
            },
        )
    finally:
        _release_lock(fp)


def get_awaiting_first_play_roots(base: Path | str | None = None) -> list[dict[str, Any]]:
    """Return newly detected games waiting for their first client play session scan."""
    games = get_known_games(base)
    out: list[dict[str, Any]] = []
    for scope_id, meta in games.items():
        if str(meta.get("status") or "") == "awaiting_first_play" and meta.get("install_rel_path"):
            out.append({"scope_id": scope_id, **meta})
    return out


def mark_games_first_play_reviewed(
    scope_ids: Sequence[str],
    base: Path | str | None = None,
) -> None:
    if not scope_ids:
        return
    root = state_dir(base)
    fp = _state_lock_fd(root)
    try:
        raw = _read_json(known_games_path(root))
        games = dict(raw.get("games") or {}) if isinstance(raw, Mapping) else {}
        now = _now()
        changed = False
        for sid in scope_ids:
            if sid in games and isinstance(games[sid], dict):
                games[sid]["status"] = "reviewed"
                games[sid]["first_play_scanned_at"] = now
                games[sid]["first_play_scanned_at_iso"] = _iso(now)
                changed = True
        if changed:
            _atomic_write_json(
                known_games_path(root),
                {"version": 1, "updated_at": now, "games": games},
            )
    finally:
        _release_lock(fp)


def should_run_disconnect_triage(base: Path | str | None = None) -> bool:
    """True when `watch_clones.py` should invoke AI clone triage even if auto-merge is OFF."""
    cfg = get_config(base)
    mode = cfg.get("mode", "off")
    if mode == "off":
        return False
    if mode == "on" and (
        cfg.get("enable_resource_merge", True) or cfg.get("enable_local_folder_redirects", True)
    ):
        return True
    if cfg.get("enable_new_game_detection", True) and get_awaiting_first_play_roots(base):
        return True
    return False


# ---------------------------------------------------------------------------
# HTTP Helper (Stdlib Only)
# ---------------------------------------------------------------------------


def _http_request_bytes(
    url: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 15.0,
    max_bytes: int = MAX_HTTP_JSON_BYTES,
) -> tuple[int, bytes]:
    req_headers = {"User-Agent": "nas-game-updater-ai/1.0"}
    if headers:
        req_headers.update(headers)
    req = urlrequest.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise AiAdvisorError(f"HTTP response from {url} exceeded {max_bytes} bytes.")
                chunks.append(chunk)
            return status, b"".join(chunks)
    except urlerror.HTTPError as exc:
        detail = ""
        try:
            err_body = exc.read(512).decode("utf-8", errors="replace").strip()
            if err_body:
                detail = f": {_sanitize_text(err_body, max_len=240)}"
        except Exception:
            pass
        raise AiAdvisorError(f"HTTP {exc.code} {exc.reason}{detail}") from exc


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: Any | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 15.0,
) -> Any:
    req_headers = {"Accept": "application/json"}
    body: bytes | None = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    _status, raw = _http_request_bytes(
        url,
        method=method,
        body=body,
        headers=req_headers,
        timeout=timeout,
    )
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise AiAdvisorError(f"Invalid JSON response from {url}: {exc}") from exc


# ---------------------------------------------------------------------------
# Knowledge Grounding Layer 0: Ludusavi Manifest (PCGamingWiki)
# ---------------------------------------------------------------------------


def _unquote_yaml_scalar(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        # Handle basic YAML double-quoted escapes
        inner = (
            inner.replace("\\\\", "\\")
            .replace('\\"', '"')
            .replace("\\/", "/")
            .replace("\\n", "\n")
            .replace("\\t", "\t")
        )
        return inner
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def _split_yaml_key(stripped: str) -> tuple[str, str] | None:
    """Split a single YAML mapping line ``key: value`` respecting quotes."""
    if not stripped or stripped.startswith("#") or stripped.startswith("- "):
        return None
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(stripped):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            continue
        if ch == ":" and not in_single and not in_double:
            if idx + 1 == len(stripped) or stripped[idx + 1] in (" ", "\t"):
                key = _unquote_yaml_scalar(stripped[:idx])
                val = stripped[idx + 1 :].strip()
                return (key, val)
    return None


def _normalize_game_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(name or "").casefold()).strip()


def _classify_ludusavi_path(raw_path: str) -> tuple[str, str]:
    """Classify a Ludusavi file pattern as ``install_dir`` vs ``client_local``."""
    norm = str(raw_path or "").strip().replace("\\", "/")
    folded = norm.casefold()
    for ph in _INSTALL_DIR_PLACEHOLDERS:
        if folded.startswith(ph):
            rel = norm[len(ph) :].lstrip("/")
            return ("install_dir", rel)
    for ph in _CLIENT_LOCAL_PLACEHOLDERS:
        if folded.startswith(ph):
            return ("client_local", norm)
    if re.match(r"^[A-Za-z]:/", norm) or norm.startswith("/"):
        return ("client_local", norm)
    return ("install_dir", norm.lstrip("/"))


def parse_ludusavi_manifest_text(raw_text: str) -> dict[str, Any]:
    """
    Parse ``mtkennerly/ludusavi-manifest`` YAML (or JSON) with Python stdlib only.

    Produces a compact lookup index keyed by normalized game name and Steam AppID
    containing install-dir paths (relevant for NAS redirects/merges) and
    client-local paths (already on each client PC's C: drive).
    """
    stripped_start = raw_text.lstrip()
    by_name: dict[str, dict[str, Any]] = {}
    by_steam: dict[str, str] = {}

    if stripped_start.startswith("{"):
        parsed = json.loads(raw_text)
        if not isinstance(parsed, Mapping):
            raise AiAdvisorError("Ludusavi JSON manifest must be an object.")
        for game_name, body in parsed.items():
            if not isinstance(body, Mapping):
                continue
            key = _normalize_game_key(str(game_name))
            if not key:
                continue
            steam_block = body.get("steam")
            steam_id = ""
            if isinstance(steam_block, Mapping) and steam_block.get("id") is not None:
                steam_id = str(steam_block["id"]).strip()
            install_entries: list[dict[str, Any]] = []
            client_entries: list[dict[str, Any]] = []
            files_block = body.get("files")
            if isinstance(files_block, Mapping):
                for raw_p, meta in files_block.items():
                    tags: list[str] = []
                    if isinstance(meta, Mapping) and isinstance(meta.get("tags"), list):
                        tags = [str(t).strip().lower() for t in meta["tags"] if str(t).strip()]
                    kind, cleaned = _classify_ludusavi_path(str(raw_p))
                    item = {"path": cleaned, "tags": tags}
                    if kind == "install_dir":
                        install_entries.append(item)
                    else:
                        client_entries.append(item)
            rec = {
                "name": str(game_name),
                "steam_id": steam_id,
                "install_dir_paths": install_entries[:40],
                "client_local_paths": client_entries[:25],
            }
            by_name[key] = rec
            if steam_id.isdigit():
                by_steam[steam_id] = key
        return {
            "version": 1,
            "game_count": len(by_name),
            "steam_index_count": len(by_steam),
            "by_name": by_name,
            "by_steam": by_steam,
        }

    # Streaming stdlib parser for Ludusavi's canonical 2-space indented YAML schema:
    #   Game Name:
    #     files:
    #       "<base>/Saved/Config":
    #         tags:
    #           - config
    #     steam:
    #       id: 12345
    cur_game: str | None = None
    cur_steam_id = ""
    cur_install: list[dict[str, Any]] = []
    cur_client: list[dict[str, Any]] = []
    cur_section: str = ""
    cur_file_entry: dict[str, Any] | None = None
    in_tags = False

    def _flush_game() -> None:
        nonlocal cur_game, cur_steam_id, cur_install, cur_client
        if cur_game is None:
            return
        key = _normalize_game_key(cur_game)
        if key and (cur_install or cur_client or cur_steam_id):
            by_name[key] = {
                "name": cur_game,
                "steam_id": cur_steam_id,
                "install_dir_paths": cur_install[:40],
                "client_local_paths": cur_client[:25],
            }
            if cur_steam_id.isdigit():
                by_steam[cur_steam_id] = key
        cur_game = None
        cur_steam_id = ""
        cur_install = []
        cur_client = []

    for line in raw_text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()

        if indent == 0:
            if stripped == "---":
                continue
            kv = _split_yaml_key(stripped)
            if kv is None:
                continue
            _flush_game()
            cur_game = kv[0]
            cur_section = ""
            cur_file_entry = None
            in_tags = False
            continue

        if cur_game is None:
            continue

        if indent == 2:
            kv = _split_yaml_key(stripped)
            cur_file_entry = None
            in_tags = False
            cur_section = kv[0] if kv else ""
            continue

        if cur_section == "steam" and indent == 4:
            kv = _split_yaml_key(stripped)
            if kv and kv[0] == "id":
                cur_steam_id = _unquote_yaml_scalar(kv[1])
            continue

        if cur_section == "files":
            if indent == 4:
                kv = _split_yaml_key(stripped)
                in_tags = False
                if kv:
                    kind, cleaned = _classify_ludusavi_path(kv[0])
                    entry = {"path": cleaned, "tags": []}
                    if kind == "install_dir":
                        cur_install.append(entry)
                    else:
                        cur_client.append(entry)
                    cur_file_entry = entry
                else:
                    cur_file_entry = None
            elif indent == 6 and cur_file_entry is not None:
                kv = _split_yaml_key(stripped)
                if kv and kv[0] == "tags":
                    val = kv[1].strip()
                    if val.startswith("[") and val.endswith("]"):
                        tags = [
                            _unquote_yaml_scalar(t).lower()
                            for t in val[1:-1].split(",")
                            if t.strip()
                        ]
                        cur_file_entry["tags"].extend(tags)
                        in_tags = False
                    else:
                        in_tags = True
                else:
                    in_tags = False
            elif indent >= 8 and in_tags and cur_file_entry is not None and stripped.startswith("- "):
                tag = _unquote_yaml_scalar(stripped[2:]).lower()
                if tag:
                    cur_file_entry["tags"].append(tag)

    _flush_game()
    return {
        "version": 1,
        "game_count": len(by_name),
        "steam_index_count": len(by_steam),
        "by_name": by_name,
        "by_steam": by_steam,
    }


def ludusavi_cache_status(base: Path | str | None = None) -> dict[str, Any]:
    idx_path = cache_dir(base) / LUDUSAVI_INDEX_FILENAME
    raw = _read_json(idx_path)
    if not isinstance(raw, Mapping):
        return {
            "cached": False,
            "path": str(idx_path),
            "synced_at": None,
            "synced_at_iso": None,
            "game_count": 0,
            "steam_index_count": 0,
        }
    synced_at = raw.get("synced_at")
    return {
        "cached": True,
        "path": str(idx_path),
        "synced_at": synced_at,
        "synced_at_iso": _iso(synced_at) if isinstance(synced_at, (int, float)) else None,
        "game_count": int(raw.get("game_count") or 0),
        "steam_index_count": int(raw.get("steam_index_count") or 0),
        "source_url": str(raw.get("source_url") or ""),
    }


def sync_ludusavi_manifest(
    cfg: Mapping[str, Any] | None = None,
    base: Path | str | None = None,
    *,
    fetch_fn: Callable[[str, float], bytes] | None = None,
) -> dict[str, Any]:
    root = state_dir(base)
    active_cfg = dict(cfg or get_config(root))
    url = validate_http_url(
        str(active_cfg.get("ludusavi_url") or DEFAULT_LUDUSAVI_URL),
        label="Ludusavi manifest URL",
    )
    if fetch_fn is not None:
        raw_bytes = fetch_fn(url, 30.0)
    else:
        _status, raw_bytes = _http_request_bytes(
            url,
            timeout=30.0,
            max_bytes=MAX_MANIFEST_BYTES,
        )
    text = raw_bytes.decode("utf-8", errors="replace")
    parsed = parse_ludusavi_manifest_text(text)
    now = _now()
    parsed["synced_at"] = now
    parsed["synced_at_iso"] = _iso(now)
    parsed["source_url"] = url

    cdir = cache_dir(root)
    cdir.mkdir(parents=True, exist_ok=True)
    idx_path = cdir / LUDUSAVI_INDEX_FILENAME
    _atomic_write_json(idx_path, parsed)
    _invalidate_ludusavi_mem_cache(idx_path)
    return {
        "ok": True,
        "synced_at": now,
        "synced_at_iso": parsed["synced_at_iso"],
        "game_count": parsed["game_count"],
        "steam_index_count": parsed["steam_index_count"],
        "source_url": url,
    }


def _invalidate_ludusavi_mem_cache(idx_path: Path | None = None) -> None:
    with _LUDUSAVI_MEM_LOCK:
        if idx_path is None:
            _LUDUSAVI_INDEX_CACHE.clear()
            _LUDUSAVI_LOOKUP_CACHE.clear()
            return
        key = str(idx_path)
        _LUDUSAVI_INDEX_CACHE.pop(key, None)
        for lk in [k for k in _LUDUSAVI_LOOKUP_CACHE if k[0] == key]:
            _LUDUSAVI_LOOKUP_CACHE.pop(lk, None)


def _load_ludusavi_index_cached(
    idx_path: Path,
) -> tuple[Mapping[str, Any] | None, tuple[str, int, int] | None]:
    try:
        st = idx_path.stat()
    except OSError:
        return (None, None)
    key = str(idx_path)
    mtime_ns = int(st.st_mtime_ns)
    size = int(st.st_size)
    sig = (key, mtime_ns, size)
    with _LUDUSAVI_MEM_LOCK:
        cached = _LUDUSAVI_INDEX_CACHE.get(key)
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            return (cached[2], sig)

    parsed = _read_json(idx_path)
    if not isinstance(parsed, Mapping):
        return (None, None)

    with _LUDUSAVI_MEM_LOCK:
        if len(_LUDUSAVI_INDEX_CACHE) >= 2 and key not in _LUDUSAVI_INDEX_CACHE:
            _LUDUSAVI_INDEX_CACHE.clear()
            _LUDUSAVI_LOOKUP_CACHE.clear()
        else:
            for lk in [k for k in _LUDUSAVI_LOOKUP_CACHE if k[0] == key]:
                _LUDUSAVI_LOOKUP_CACHE.pop(lk, None)
        _LUDUSAVI_INDEX_CACHE[key] = (mtime_ns, size, parsed)
    return (parsed, sig)


def _clone_ludusavi_result(res: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(res)
    out["install_dir_paths"] = list(res.get("install_dir_paths") or [])
    out["client_local_paths"] = list(res.get("client_local_paths") or [])
    return out


def lookup_ludusavi(
    game_name: str,
    *,
    appid: str = "",
    cfg: Mapping[str, Any] | None = None,
    base: Path | str | None = None,
    auto_sync: bool = False,
) -> dict[str, Any]:
    root = state_dir(base)
    active_cfg = dict(cfg or get_config(root))
    if not active_cfg.get("ludusavi_enabled", True):
        return {"matched": False, "source": "disabled", "install_dir_paths": [], "client_local_paths": []}

    idx_path = cache_dir(root) / LUDUSAVI_INDEX_FILENAME
    index, file_sig = _load_ludusavi_index_cached(idx_path)
    ttl_sec = float(active_cfg.get("ludusavi_cache_ttl_hours") or DEFAULT_CACHE_TTL_HOURS) * 3600.0
    is_stale = (
        not isinstance(index, Mapping)
        or not isinstance(index.get("synced_at"), (int, float))
        or (_now() - float(index["synced_at"])) > ttl_sec
    )
    if is_stale and auto_sync:
        try:
            sync_ludusavi_manifest(active_cfg, root)
            index, file_sig = _load_ludusavi_index_cached(idx_path)
        except Exception:
            pass

    if not isinstance(index, Mapping) or file_sig is None:
        return {"matched": False, "source": "not_cached", "install_dir_paths": [], "client_local_paths": []}

    clean_appid = str(appid or "").strip()
    norm = _normalize_game_key(game_name)
    lookup_key = (file_sig[0], file_sig[1], file_sig[2], clean_appid, norm)
    with _LUDUSAVI_MEM_LOCK:
        hit_cached = _LUDUSAVI_LOOKUP_CACHE.get(lookup_key)
        if hit_cached is not None:
            return _clone_ludusavi_result(hit_cached)

    by_steam = index.get("by_steam") or {}
    by_name = index.get("by_name") or {}
    rec: Mapping[str, Any] | None = None
    match_via = ""

    if clean_appid and clean_appid in by_steam:
        name_key = by_steam[clean_appid]
        if name_key in by_name:
            rec = by_name[name_key]
            match_via = f"steam_appid:{clean_appid}"

    if rec is None:
        if norm and norm in by_name:
            rec = by_name[norm]
            match_via = "exact_name"
        elif norm and len(norm) >= 4:
            # Conservative prefix/substring fallback for Steam folder aliases (e.g. "Wuthering Waves")
            for cand_key, cand_rec in by_name.items():
                if cand_key == norm or (
                    len(cand_key) >= 4 and (cand_key in norm or norm in cand_key)
                ):
                    rec = cand_rec
                    match_via = "fuzzy_name"
                    break

    if not isinstance(rec, Mapping):
        result: dict[str, Any] = {
            "matched": False,
            "source": "ludusavi_miss",
            "install_dir_paths": [],
            "client_local_paths": [],
        }
    else:
        result = {
            "matched": True,
            "source": f"ludusavi:{match_via}",
            "game_name": str(rec.get("name") or game_name),
            "steam_id": str(rec.get("steam_id") or ""),
            "install_dir_paths": list(rec.get("install_dir_paths") or []),
            "client_local_paths": list(rec.get("client_local_paths") or []),
        }

    with _LUDUSAVI_MEM_LOCK:
        if len(_LUDUSAVI_LOOKUP_CACHE) >= 512:
            _LUDUSAVI_LOOKUP_CACHE.clear()
        _LUDUSAVI_LOOKUP_CACHE[lookup_key] = _clone_ludusavi_result(result)
    return result


# ---------------------------------------------------------------------------
# Knowledge Grounding Layer 1: Self-Hosted SearXNG JSON API + Disk Cache
# ---------------------------------------------------------------------------


def build_game_search_query(game_name: str, folder_hint: str = "") -> str:
    clean_game = _sanitize_text(game_name, max_len=80).replace('"', "")
    clean_hint = _sanitize_text(folder_hint, max_len=60).replace('"', "")
    if clean_hint:
        return (
            f'"{clean_game}" "{clean_hint}" '
            '(shader cache OR config OR save OR voice pack OR resources) '
            '(site:pcgamingwiki.com OR site:steamcommunity.com OR site:reddit.com)'
        )
    return (
        f'"{clean_game}" '
        '("shader cache" OR "config file" OR "saved" OR "voice pack" OR "resources") '
        '(site:pcgamingwiki.com OR site:steamcommunity.com OR site:reddit.com)'
    )


def query_searxng(
    query: str,
    cfg: Mapping[str, Any] | None = None,
    base: Path | str | None = None,
    *,
    force_refresh: bool = False,
    http_json_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    root = state_dir(base)
    active_cfg = dict(cfg or get_config(root))
    if not active_cfg.get("searxng_enabled", True):
        return {"ok": False, "cached": False, "query": query, "results": [], "error": "SearXNG disabled"}
    searx_url = str(active_cfg.get("searxng_url") or "").strip().rstrip("/")
    if not searx_url:
        return {"ok": False, "cached": False, "query": query, "results": [], "error": "SearXNG URL not set"}

    cache_file = cache_dir(root) / SEARCH_CACHE_FILENAME
    ttl_sec = float(active_cfg.get("search_cache_ttl_hours") or DEFAULT_CACHE_TTL_HOURS) * 3600.0
    cache_key = hashlib.sha256(query.casefold().encode("utf-8")).hexdigest()[:24]

    cache_data = _read_json(cache_file)
    entries = dict(cache_data.get("entries") or {}) if isinstance(cache_data, Mapping) else {}
    if not force_refresh and cache_key in entries and isinstance(entries[cache_key], Mapping):
        cached = entries[cache_key]
        ts = cached.get("fetched_at")
        if isinstance(ts, (int, float)) and (_now() - float(ts)) <= ttl_sec:
            return {
                "ok": True,
                "cached": True,
                "query": query,
                "results": list(cached.get("results") or []),
                "error": None,
            }

    params = urlparse.urlencode({"q": query, "format": "json", "language": "en"})
    endpoint = f"{searx_url}/search?{params}"
    timeout = float(active_cfg.get("searxng_timeout_sec") or DEFAULT_SEARXNG_TIMEOUT_SEC)
    max_results = int(active_cfg.get("searxng_max_results") or DEFAULT_SEARXNG_MAX_RESULTS)

    caller = http_json_fn or _http_json
    try:
        payload = caller(endpoint, method="GET", timeout=timeout)
    except Exception as exc:
        return {"ok": False, "cached": False, "query": query, "results": [], "error": str(exc)}

    raw_results = payload.get("results") if isinstance(payload, Mapping) else None
    hits: list[dict[str, str]] = []
    if isinstance(raw_results, list):
        for item in raw_results[:max_results]:
            if not isinstance(item, Mapping):
                continue
            title = _sanitize_text(item.get("title") or "", max_len=140)
            url_str = _sanitize_text(item.get("url") or "", max_len=240)
            snippet = _sanitize_text(item.get("content") or item.get("snippet") or "", max_len=360)
            if title or snippet:
                hits.append({"title": title, "url": url_str, "snippet": snippet})

    now = _now()
    try:
        with _SEARCH_CACHE_THREAD_LOCK:
            fp = _state_lock_fd(root)
            try:
                latest_data = _read_json(cache_file)
                latest_entries = (
                    dict(latest_data.get("entries") or {})
                    if isinstance(latest_data, Mapping)
                    else {}
                )
                latest_entries[cache_key] = {"query": query, "fetched_at": now, "results": hits}
                # Keep cache bounded to 400 recent queries
                if len(latest_entries) > 400:
                    oldest_keys = sorted(
                        latest_entries.keys(),
                        key=lambda k: float(latest_entries[k].get("fetched_at") or 0.0),
                    )
                    for old_k in oldest_keys[: len(latest_entries) - 400]:
                        latest_entries.pop(old_k, None)
                cache_dir(root).mkdir(parents=True, exist_ok=True)
                _atomic_write_json(cache_file, {"version": 1, "entries": latest_entries})
            finally:
                _release_lock(fp)
    except OSError:
        pass

    return {"ok": True, "cached": False, "query": query, "results": hits, "error": None}


# ---------------------------------------------------------------------------
# Dynamic LLM Client (Ollama / OpenAI-Compatible)
# ---------------------------------------------------------------------------

# Emit `reason` first so small non-thinking models (think=false) summarize the
# folder evidence before committing to `category` and `action`.
DECISION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "reason": {
            "type": "string",
        },
        "category": {
            "type": "string",
            "enum": list(VALID_CATEGORIES),
        },
        "action": {
            "type": "string",
            "enum": list(VALID_ACTIONS),
        },
        "redirect_kind": {
            "type": "string",
            "enum": ["none", "shader_cache", "config"],
        },
        "confidence": {
            "type": "number",
        },
    },
    "required": ["reason", "category", "action", "redirect_kind", "confidence"],
}


def _resolve_api_key(cfg: Mapping[str, Any]) -> str:
    env_name = str(cfg.get("api_key_env") or "").strip()
    if not env_name:
        return ""
    return os.environ.get(env_name, "").strip()


def _llm_base_url(raw_url: Any, provider: str) -> str:
    base = str(raw_url or DEFAULT_OLLAMA_URL).strip().rstrip("/")
    if provider == "ollama":
        for suffix in ("/api/chat", "/api/tags", "/api", "/v1"):
            if base.lower().endswith(suffix):
                base = base[: -len(suffix)].rstrip("/")
                break
    else:
        for suffix in ("/v1/chat/completions", "/v1/models", "/v1"):
            if base.lower().endswith(suffix):
                base = base[: -len(suffix)].rstrip("/")
                break
    return base


def list_available_models(
    cfg: Mapping[str, Any] | None = None,
    base: Path | str | None = None,
    *,
    http_json_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    active_cfg = dict(cfg or get_config(base))
    provider = active_cfg.get("provider", "ollama")
    llm_url = _llm_base_url(active_cfg.get("llm_url"), provider)
    caller = http_json_fn or _http_json
    headers: dict[str, str] = {}
    api_key = _resolve_api_key(active_cfg)
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        if provider == "ollama":
            data = caller(f"{llm_url}/api/tags", method="GET", headers=headers, timeout=10.0)
            models: list[dict[str, Any]] = []
            for item in (data.get("models") or []) if isinstance(data, Mapping) else []:
                if not isinstance(item, Mapping):
                    continue
                name = str(item.get("name") or item.get("model") or "").strip()
                if name:
                    models.append(
                        {
                            "name": name,
                            "size_bytes": item.get("size"),
                            "modified_at": item.get("modified_at"),
                        }
                    )
            return {"ok": True, "provider": provider, "models": models, "error": None}
        data = caller(f"{llm_url}/v1/models", method="GET", headers=headers, timeout=10.0)
        models = []
        seen_names: set[str] = set()
        if isinstance(data, Mapping):
            raw_list = list(data.get("data") or []) + list(data.get("models") or [])
        elif isinstance(data, list):
            raw_list = list(data)
        else:
            raw_list = []
        for item in raw_list:
            if not isinstance(item, Mapping):
                continue
            name = str(item.get("id") or item.get("name") or item.get("model") or "").strip()
            if name and name not in seen_names:
                seen_names.add(name)
                models.append({"name": name, "size_bytes": item.get("size"), "modified_at": None})
        return {"ok": True, "provider": provider, "models": models, "error": None}
    except Exception as exc:
        return {"ok": False, "provider": provider, "models": [], "error": str(exc)}


def _find_ollama_binary(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit
    found = shutil.which("ollama")
    if found:
        return found
    for cand in ("/usr/local/bin/ollama", "/usr/bin/ollama", "/snap/bin/ollama"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _clean_ollama_pull_line(raw: str) -> str:
    txt = _ANSI_ESCAPE_RE.sub("", str(raw or ""))
    txt = _SPINNER_RE.sub(" ", txt)
    txt = _CONTROL_CHARS_RE.sub(" ", txt)
    txt = re.sub(r"\s+", " ", txt).strip()
    if len(txt) > 220:
        return txt[:219].rstrip() + "…"
    return txt


def pull_ollama_model(
    model: str,
    cfg: Mapping[str, Any] | None = None,
    base: Path | str | None = None,
    *,
    progress_cb: Callable[[str], None] | None = None,
    timeout_sec: float = DEFAULT_OLLAMA_PULL_TIMEOUT_SEC,
    ollama_bin: str | None = None,
    popen_fn: Callable[..., Any] | None = None,
    http_json_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """
    Download a model onto the NAS using ``ollama pull <model>``.

    Validates the model name strictly (no shell execution), sets ``OLLAMA_HOST``
    from the configured ``llm_url``, streams cleaned progress updates via
    ``progress_cb``, and returns the refreshed installed model list on success.
    """
    root = state_dir(base)
    active_cfg = dict(cfg or get_config(root))
    provider = normalize_provider(active_cfg.get("provider", "ollama"))
    if provider != "ollama":
        raise AiAdvisorError(
            "Pulling models with 'ollama pull' is only supported when LLM Provider is set to Ollama."
        )

    model_name = normalize_model(model)
    raw_url = validate_http_url(
        str(active_cfg.get("llm_url") or DEFAULT_OLLAMA_URL),
        label="LLM URL",
    )
    ollama_host = _llm_base_url(raw_url, "ollama")

    binary = _find_ollama_binary(ollama_bin)
    if not binary:
        raise AiAdvisorError(
            "The 'ollama' CLI binary was not found on this host. Install Ollama first."
        )

    env = dict(os.environ)
    env["OLLAMA_HOST"] = ollama_host
    env["NO_COLOR"] = "1"
    env["TERM"] = "dumb"

    spawner = popen_fn or subprocess.Popen
    try:
        proc = spawner(
            [binary, "pull", model_name],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
        )
    except OSError as exc:
        raise AiAdvisorError(f"Failed to start 'ollama pull {model_name}': {exc}") from exc

    deadline = time.monotonic() + max(10.0, float(timeout_sec or DEFAULT_OLLAMA_PULL_TIMEOUT_SEC))
    tail_lines: list[str] = []
    last_emitted = ""
    last_emit_ts = 0.0
    pending = ""

    def _handle_segment(seg: str) -> None:
        nonlocal last_emitted, last_emit_ts
        cleaned = _clean_ollama_pull_line(seg)
        if not cleaned or cleaned == last_emitted:
            return
        if not tail_lines or tail_lines[-1] != cleaned:
            tail_lines.append(cleaned)
            if len(tail_lines) > 40:
                del tail_lines[:-40]
        now_t = time.monotonic()
        is_pct_bar = "%" in cleaned
        if progress_cb is not None and (not is_pct_bar or (now_t - last_emit_ts) >= 0.25):
            last_emitted = cleaned
            last_emit_ts = now_t
            progress_cb(cleaned)

    stream = getattr(proc, "stdout", None)
    fd: int | None = None
    if stream is not None and hasattr(stream, "fileno"):
        try:
            fd = int(stream.fileno())
        except (OSError, ValueError, TypeError):
            fd = None

    timed_out = False
    try:
        while stream is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            if fd is not None:
                ready, _, _ = select.select([fd], [], [], min(1.0, remaining))
                if not ready:
                    if proc.poll() is not None:
                        break
                    continue
                chunk_bytes = os.read(fd, 4096)
            else:
                chunk_bytes = stream.read(4096)
            if not chunk_bytes:
                break
            text = (
                chunk_bytes.decode("utf-8", errors="replace")
                if isinstance(chunk_bytes, (bytes, bytearray))
                else str(chunk_bytes)
            )
            pending += text
            if "\r" in pending or "\n" in pending:
                parts = re.split(r"[\r\n]+", pending)
                pending = parts.pop()
                for part in parts:
                    _handle_segment(part)

        if pending:
            _handle_segment(pending)

        if timed_out:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            raise AiAdvisorError(
                f"'ollama pull {model_name}' timed out after {int(timeout_sec)}s."
            )

        remaining = max(1.0, deadline - time.monotonic())
        rc = proc.wait(timeout=remaining)
    except AiAdvisorError:
        raise
    except Exception as exc:
        try:
            proc.kill()
        except OSError:
            pass
        raise AiAdvisorError(f"Error while running 'ollama pull {model_name}': {exc}") from exc
    finally:
        if hasattr(proc, "poll") and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass
        if stream is not None and hasattr(stream, "close"):
            try:
                stream.close()
            except OSError:
                pass

    if rc != 0:
        detail = tail_lines[-1] if tail_lines else f"exit status {rc}"
        raise AiAdvisorError(f"'ollama pull {model_name}' failed (exit {rc}): {detail}")

    listed = list_available_models(active_cfg, root, http_json_fn=http_json_fn)
    return {
        "ok": True,
        "model": model_name,
        "command": f"ollama pull {model_name}",
        "ollama_host": ollama_host,
        "models": listed.get("models") or [],
        "models_connected": bool(listed.get("ok")),
        "output_tail": tail_lines[-10:],
    }


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = str(raw_text or "").strip()
    if not text:
        raise AiAdvisorError("LLM returned empty response.")
    # Strip <think>...</think> blocks if a reasoning model emits them despite think=false
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError as exc:
            raise AiAdvisorError(f"Could not parse JSON from LLM output: {exc}") from exc
    raise AiAdvisorError(f"LLM output did not contain a JSON object: {text[:160]!r}")


def _validate_llm_verdict(raw: Mapping[str, Any]) -> dict[str, Any]:
    cat = str(raw.get("category") or "suspicious_review").strip().lower()
    if cat not in VALID_CATEGORIES:
        cat = "suspicious_review"
    action = str(raw.get("action") or "manual_review").strip().lower()
    if action not in VALID_ACTIONS:
        action = "manual_review"
    try:
        conf = float(raw.get("confidence", 0.0))
    except (TypeError, ValueError):
        conf = 0.0
    conf = max(0.0, min(1.0, round(conf, 4)))
    redirect_kind = str(raw.get("redirect_kind") or "none").strip().lower()
    if redirect_kind not in ("none", "shader_cache", "config"):
        redirect_kind = "shader_cache" if cat == "shader_cache" else ("config" if cat == "user_config" else "none")
    if action == "add_win_redirect" and redirect_kind == "none":
        redirect_kind = "shader_cache" if cat == "shader_cache" else "config"
    reason = _sanitize_text(raw.get("reason") or "No rationale returned.", max_len=400)
    return {
        "category": cat,
        "action": action,
        "confidence": conf,
        "redirect_kind": redirect_kind,
        "reason": reason,
    }


def _ollama_keep_alive_value(raw: Any) -> int | str:
    """
    Convert normalized ``keep_alive`` config string into the JSON value Ollama's
    API expects: integer ``-1`` or ``0`` (Ollama rejects string ``"-1"``/``"0"``
    with ``time: missing unit in duration``), or a Go duration string (``"2m"``).
    """
    s = str(raw if raw is not None else DEFAULT_KEEP_ALIVE).strip()
    if s in ("-1", "0"):
        return int(s)
    return s


def query_llm_decision(
    system_prompt: str,
    user_prompt: str,
    cfg: Mapping[str, Any],
    *,
    http_json_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Query the configured dynamic LLM (Ollama or OpenAI-compatible) for a strict JSON decision."""
    provider = str(cfg.get("provider") or "ollama")
    model = str(cfg.get("model") or DEFAULT_AI_MODEL)
    llm_url = _llm_base_url(cfg.get("llm_url"), provider)
    timeout = float(cfg.get("llm_timeout_sec") or DEFAULT_LLM_TIMEOUT_SEC)
    caller = http_json_fn or _http_json
    headers: dict[str, str] = {}
    api_key = _resolve_api_key(cfg)
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    if provider == "ollama":
        body: dict[str, Any] = {
            "model": model,
            "stream": False,
            "keep_alive": _ollama_keep_alive_value(cfg.get("keep_alive")),
            "format": DECISION_JSON_SCHEMA,
            "options": {
                "temperature": 0,
                "num_ctx": int(cfg.get("num_ctx") or DEFAULT_NUM_CTX),
                "num_thread": int(cfg.get("num_thread") or DEFAULT_NUM_THREAD),
                "num_batch": int(cfg.get("num_batch") or DEFAULT_NUM_BATCH),
                "num_predict": int(cfg.get("num_predict") or DEFAULT_NUM_PREDICT),
            },
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        if bool(cfg.get("disable_thinking", True)):
            body["think"] = False
        try:
            resp = caller(f"{llm_url}/api/chat", method="POST", payload=body, headers=headers, timeout=timeout)
        except AiAdvisorError as exc:
            if "think" in body and "400" in str(exc) and "think" in str(exc).lower():
                retry_body = dict(body)
                retry_body.pop("think", None)
                resp = caller(
                    f"{llm_url}/api/chat",
                    method="POST",
                    payload=retry_body,
                    headers=headers,
                    timeout=timeout,
                )
            else:
                raise
        content = ""
        if isinstance(resp, Mapping):
            msg = resp.get("message")
            if isinstance(msg, Mapping):
                content = str(msg.get("content") or "")
            elif isinstance(resp.get("response"), str):
                content = str(resp["response"])
        return _validate_llm_verdict(_extract_json_object(content))

    # OpenAI-compatible (/v1/chat/completions)
    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": int(cfg.get("num_predict") or DEFAULT_NUM_PREDICT),
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    resp = caller(
        f"{llm_url}/v1/chat/completions",
        method="POST",
        payload=body,
        headers=headers,
        timeout=timeout,
    )
    content = ""
    if isinstance(resp, Mapping):
        choices = resp.get("choices")
        if isinstance(choices, list) and choices:
            first = choices[0]
            if isinstance(first, Mapping) and isinstance(first.get("message"), Mapping):
                content = str(first["message"].get("content") or "")
    return _validate_llm_verdict(_extract_json_object(content))


def warmup_llm(
    cfg: Mapping[str, Any] | None = None,
    base: Path | str | None = None,
    *,
    vm_name: str = nc.DEFAULT_VM_NAME,
    run_as_user: str | None = None,
    http_json_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """
    Pre-load the configured LLM into RAM and prime its system-prompt KV cache.

    With ``keep_alive="-1"`` on Ollama, this pins the model weights and the
    evaluated ``_SYSTEM_PROMPT`` KV prefix in memory so the first clone triage
    runs at warm latency (~30 s) instead of paying cold load + prompt eval (~100 s).
    """
    root = state_dir(base)
    active_cfg = dict(cfg or get_config(root))
    provider = str(active_cfg.get("provider") or "ollama")
    model = str(active_cfg.get("model") or DEFAULT_AI_MODEL)
    keep_alive = str(active_cfg.get("keep_alive") or DEFAULT_KEEP_ALIVE)
    llm_url = _llm_base_url(active_cfg.get("llm_url"), provider)
    timeout = float(active_cfg.get("llm_timeout_sec") or DEFAULT_LLM_TIMEOUT_SEC)

    vm_guard = _check_vm_blocks_ai(
        active_cfg, vm_name, run_as_user or nc.resolve_default_run_as()
    )
    if vm_guard:
        return {
            "ok": False,
            "skipped": True,
            "provider": provider,
            "model": model,
            "keep_alive": keep_alive,
            "elapsed_sec": 0.0,
            "error": vm_guard,
            "message": vm_guard,
        }

    caller = http_json_fn or _http_json
    headers: dict[str, str] = {}
    api_key = _resolve_api_key(active_cfg)
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    t0 = time.monotonic()
    if provider == "ollama":
        body: dict[str, Any] = {
            "model": model,
            "stream": False,
            "keep_alive": _ollama_keep_alive_value(keep_alive),
            "options": {
                "temperature": 0,
                "num_ctx": int(active_cfg.get("num_ctx") or DEFAULT_NUM_CTX),
                "num_thread": int(active_cfg.get("num_thread") or DEFAULT_NUM_THREAD),
                "num_batch": int(active_cfg.get("num_batch") or DEFAULT_NUM_BATCH),
                "num_predict": 1,
            },
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": "ping"},
            ],
        }
        if bool(active_cfg.get("disable_thinking", True)):
            body["think"] = False
        try:
            resp = caller(
                f"{llm_url}/api/chat",
                method="POST",
                payload=body,
                headers=headers,
                timeout=timeout,
            )
        except AiAdvisorError as exc:
            if "think" in body and "400" in str(exc) and "think" in str(exc).lower():
                retry_body = dict(body)
                retry_body.pop("think", None)
                resp = caller(
                    f"{llm_url}/api/chat",
                    method="POST",
                    payload=retry_body,
                    headers=headers,
                    timeout=timeout,
                )
            else:
                raise
        elapsed_sec = round(time.monotonic() - t0, 2)
        prompt_eval_count = (
            int(resp.get("prompt_eval_count") or 0) if isinstance(resp, Mapping) else 0
        )
        load_duration_ms = (
            round(float(resp.get("load_duration") or 0) / 1e6, 1)
            if isinstance(resp, Mapping)
            else 0.0
        )
        return {
            "ok": True,
            "skipped": False,
            "provider": provider,
            "model": model,
            "keep_alive": keep_alive,
            "elapsed_sec": elapsed_sec,
            "prompt_eval_count": prompt_eval_count,
            "load_duration_ms": load_duration_ms,
            "error": None,
            "message": (
                f"Warmed up '{model}' in {elapsed_sec:.1f}s "
                f"(keep_alive={keep_alive}, system prompt KV cached: {prompt_eval_count} tok)."
            ),
        }

    # OpenAI-compatible warm-up ping
    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": 1,
        "messages": [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": "ping"},
        ],
    }
    caller(
        f"{llm_url}/v1/chat/completions",
        method="POST",
        payload=body,
        headers=headers,
        timeout=timeout,
    )
    elapsed_sec = round(time.monotonic() - t0, 2)
    return {
        "ok": True,
        "skipped": False,
        "provider": provider,
        "model": model,
        "keep_alive": "",
        "elapsed_sec": elapsed_sec,
        "prompt_eval_count": 0,
        "load_duration_ms": 0.0,
        "error": None,
        "message": f"Warmed up '{model}' ({provider}) in {elapsed_sec:.1f}s.",
    }


def test_connections(
    cfg: Mapping[str, Any] | None = None,
    base: Path | str | None = None,
    *,
    http_json_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    root = state_dir(base)
    active_cfg = dict(cfg or get_config(root))
    models_res = list_available_models(active_cfg, root, http_json_fn=http_json_fn)
    installed_names = [m["name"] for m in models_res.get("models") or []]
    target_model = str(active_cfg.get("model") or DEFAULT_AI_MODEL)
    model_found = target_model in installed_names or any(
        name.split(":", 1)[0] == target_model for name in installed_names
    )

    searx_status: dict[str, Any] = {"enabled": bool(active_cfg.get("searxng_enabled", True)), "ok": False, "error": None}
    if searx_status["enabled"]:
        res = query_searxng(
            "PCGamingWiki",
            active_cfg,
            root,
            force_refresh=True,
            http_json_fn=http_json_fn,
        )
        searx_status["ok"] = bool(res.get("ok"))
        searx_status["result_count"] = len(res.get("results") or [])
        searx_status["error"] = res.get("error")

    ludu = ludusavi_cache_status(root)
    ludu["enabled"] = bool(active_cfg.get("ludusavi_enabled", True))
    return {
        "ok": True,
        "llm": {
            "ok": bool(models_res.get("ok")),
            "provider": active_cfg.get("provider"),
            "url": active_cfg.get("llm_url"),
            "target_model": target_model,
            "model_found": model_found,
            "installed_models": installed_names[:30],
            "error": models_res.get("error"),
        },
        "searxng": searx_status,
        "ludusavi": ludu,
    }


# ---------------------------------------------------------------------------
# Prompt Builder & Classification
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = (
    "Classify a changed folder on a shared read-only NTFS NAS game volume used by multiple PCs "
    "(different GPUs). First briefly state in `reason` (<=20 words) what the files are and which "
    "category matches, then set category, action, redirect_kind, and confidence.\n"
    "Categories & actions:\n"
    "1. shader_cache -> action='add_win_redirect', redirect_kind='shader_cache': GPU-specific "
    "compiled shaders (PSO, D3DSCache, ShaderCache, .upipelinecache, .ushaderprecache, .dxvk-cache, GPUCache).\n"
    "2. user_config -> action='add_win_redirect', redirect_kind='config': per-PC graphics/keybind "
    "configs or local saves INSIDE the install folder (prefer folder over single file; ignore %APPDATA%/Documents).\n"
    "3. ephemeral_junk -> action='ignore', redirect_kind='none': logs, telemetry/analytics/APM DBs "
    "(telemetry.db, KibanaService, LogUploadService, GameLogPlugin), crash dumps, temp/download caches, "
    "CEF/webcaches, per-user auth/session caches (HoYoPass).\n"
    "4. shared_game_asset -> action='merge_and_whitelist' or 'merge_once', redirect_kind='none': "
    "shared game patches/hotfixes, voice/lang packs, DLC, .pak/.block/.bytes/.pck/.blk assets safe for all PCs.\n"
    "5. suspicious_review -> action='manual_review', redirect_kind='none': unexpected executables/scripts "
    "or unclear purpose (confidence < 0.70).\n"
    "Return strict JSON only."
)


def _build_folder_prompt(
    *,
    game_name: str,
    game_scope: str,
    appid: str,
    target_path: str,
    file_count: int,
    total_bytes: int,
    extensions: Sequence[str],
    sample_files: Sequence[str],
    ludusavi: Mapping[str, Any],
    searxng_hits: Sequence[Mapping[str, Any]],
) -> str:
    ludu_install = [
        f"{p.get('path')} ({','.join(p.get('tags') or []) or 'none'})"
        for p in (ludusavi.get("install_dir_paths") or [])[:8]
    ]
    ludu_client = [
        f"{p.get('path')} ({','.join(p.get('tags') or []) or 'none'})"
        for p in (ludusavi.get("client_local_paths") or [])[:4]
    ]
    search_lines = [
        f"{_sanitize_text(h.get('title', ''), max_len=80)}: {_sanitize_text(h.get('snippet', ''), max_len=160)}"
        for h in list(searxng_hits)[:3]
    ]
    samples = [_sanitize_text(name, max_len=60) for name in list(sample_files)[:6]]
    payload: dict[str, Any] = {
        "game": game_name,
        "scope": game_scope,
        "folder_path_on_master": target_path,
        "files": file_count,
        "bytes": total_bytes,
    }
    if appid:
        payload["appid"] = appid
    exts = list(extensions)[:10]
    if exts:
        payload["ext"] = exts
    if samples:
        payload["samples"] = samples
    if ludu_install:
        payload["ludusavi_install"] = ludu_install
    if ludu_client:
        payload["ludusavi_client_local"] = ludu_client
    if search_lines:
        payload["web_hits"] = search_lines
    return "Classify folder JSON:\n" + json.dumps(payload, separators=(",", ":"))


def _folder_cache_key(
    *,
    provider: str,
    model: str,
    game_scope: str,
    target_path: str,
    extensions: Sequence[str],
    has_blocked_binaries: bool,
) -> str:
    norm_exts = sorted({str(e or "").strip().lower() for e in extensions if str(e or "").strip()})
    raw = json.dumps(
        {
            "v": _PROMPT_CACHE_VERSION,
            "provider": str(provider or "").lower(),
            "model": str(model or ""),
            "scope": str(game_scope or "").casefold(),
            "path": str(target_path or "").casefold(),
            "exts": norm_exts,
            "bin": bool(has_blocked_binaries),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _lookup_folder_decision_cache(
    cache_key: str,
    ttl_sec: float,
    root: Path,
) -> dict[str, Any] | None:
    cache_file = cache_dir(root) / FOLDER_DECISION_CACHE_FILENAME
    data = _read_json(cache_file)
    entries = data.get("entries") if isinstance(data, Mapping) else None
    if not isinstance(entries, Mapping):
        return None
    item = entries.get(cache_key)
    if not isinstance(item, Mapping):
        return None
    ts = item.get("cached_at")
    if not isinstance(ts, (int, float)) or (_now() - float(ts)) > ttl_sec:
        return None
    verdict = item.get("verdict")
    if not isinstance(verdict, Mapping):
        return None
    grounding = dict(item.get("grounding") or {})
    grounding["llm_cached"] = True
    return {
        "verdict": _validate_llm_verdict(verdict),
        "grounding": grounding,
        "error": None,
    }


def _store_folder_decision_cache(
    cache_key: str,
    *,
    target_path: str,
    model: str,
    verdict: Mapping[str, Any],
    grounding: Mapping[str, Any],
    root: Path,
) -> None:
    cache_file = cache_dir(root) / FOLDER_DECISION_CACHE_FILENAME
    fp = _state_lock_fd(root)
    try:
        data = _read_json(cache_file)
        entries = dict(data.get("entries") or {}) if isinstance(data, Mapping) else {}
        stored_grounding = dict(grounding)
        stored_grounding.pop("llm_cached", None)
        entries[cache_key] = {
            "cached_at": _now(),
            "target_path": target_path,
            "model": model,
            "verdict": dict(verdict),
            "grounding": stored_grounding,
        }
        if len(entries) > MAX_FOLDER_CACHE_ENTRIES:
            oldest = sorted(
                entries.keys(),
                key=lambda k: float(entries[k].get("cached_at") or 0.0),
            )
            for old_k in oldest[: len(entries) - MAX_FOLDER_CACHE_ENTRIES]:
                entries.pop(old_k, None)
        cache_dir(root).mkdir(parents=True, exist_ok=True)
        _atomic_write_json(cache_file, {"version": 1, "entries": entries})
    except OSError:
        pass
    finally:
        _release_lock(fp)


def _check_vm_blocks_ai(
    cfg: Mapping[str, Any],
    vm_name: str,
    run_as_user: str,
    *,
    vm_state_cache: dict[str, Any] | None = None,
) -> str | None:
    if not cfg.get("skip_when_vm_running", True):
        return None
    if cfg.get("provider") != "ollama":
        return None
    llm_url = str(cfg.get("llm_url") or "")
    parsed = urlparse.urlsplit(llm_url)
    host = (parsed.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        return None

    cache_key = (vm_name, run_as_user)
    now = time.monotonic()
    vm_state: str | None = None
    if (
        isinstance(vm_state_cache, dict)
        and vm_state_cache.get("key") == cache_key
        and (now - float(vm_state_cache.get("checked_at") or 0.0)) <= _VM_STATE_CACHE_TTL_SEC
    ):
        vm_state = str(vm_state_cache.get("state") or "")
    else:
        try:
            vm_state = nc.get_incus_vm_state(vm_name, run_as_user)
        except Exception:
            return None
        if isinstance(vm_state_cache, dict):
            vm_state_cache["key"] = cache_key
            vm_state_cache["state"] = vm_state
            vm_state_cache["checked_at"] = now

    if not nc.is_vm_quiescent_state(vm_state):
        return f"Skipped local LLM inference while VM '{vm_name}' is '{vm_state}' (8 GB RAM protection)."
    return None


def _extract_game_rel_subpath(target_path: str) -> str:
    """Return the folder path relative to the game's install root, or '' if at root."""
    parts = [p for p in PurePosixPath(str(target_path or "").replace("\\", "/")).parts if p not in ("", ".")]
    if not parts:
        return ""
    folded = [p.casefold() for p in parts]
    if folded[0] == "steamlibrary":
        if len(parts) >= 5 and folded[1] == "steamapps" and folded[2] == "common":
            return "/".join(parts[4:])
        return "/".join(parts[2:]) if len(parts) > 2 else ""
    if folded[0] == "hoyo":
        return "/".join(parts[2:]) if len(parts) > 2 else ""
    return "/".join(parts[1:]) if len(parts) > 1 else ""


def _classify_folder_fast_rules(
    *,
    target_path: str,
    extensions: Sequence[str],
    sample_files: Sequence[str],
    total_bytes: int,
    has_blocked_binaries: bool,
    ludusavi: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], str] | None:
    """
    Stage 1 deterministic fast-path classifier (< 1 ms, zero network/LLM calls).

    Handles high-certainty security guards, shader caches, exact Ludusavi
    PCGamingWiki install-dir config/save matches, ephemeral telemetry/logs/auth
    junk, and standard in-folder config directories. Ambiguous folders and
    shared game assets always return ``None`` so Stage 2 (SearXNG + LLM) decides.
    """
    import merge_clone_changes as mcc

    norm_exts = {str(e or "").strip().lower() for e in extensions if str(e or "").strip()}
    sample_names = [
        PurePosixPath(str(f).replace("\\", "/")).name.casefold()
        for f in sample_files
        if str(f or "").strip() and not str(f).startswith("(")
    ]
    for fn in sample_names:
        ext = Path(fn).suffix.lower()
        if ext:
            norm_exts.add(ext)

    # Rule 1: Hard deterministic executable / binary security guard (highest priority)
    if has_blocked_binaries or any(e in mcc.BLOCKED_EXTENSIONS for e in norm_exts):
        return (
            {
                "category": "suspicious_review",
                "action": "manual_review",
                "confidence": 1.0,
                "redirect_kind": "none",
                "reason": "Deterministic security guard: folder contains blocked executable or binary files.",
            },
            "deterministic_rule:blocked_binary",
        )

    rel_sub = _extract_game_rel_subpath(target_path)
    rel_sub_parts = [p.casefold() for p in rel_sub.split("/") if p]
    rel_sub_fold = "/".join(rel_sub_parts)
    leaf = rel_sub_parts[-1] if rel_sub_parts else PurePosixPath(target_path).name.casefold()

    # Rule 2: GPU-specific shader / pipeline caches
    if any(seg in _FAST_SHADER_DIR_NAMES for seg in rel_sub_parts) or any(
        e in _FAST_SHADER_EXTENSIONS for e in norm_exts
    ):
        return (
            {
                "category": "shader_cache",
                "action": "add_win_redirect",
                "confidence": 0.96,
                "redirect_kind": "shader_cache",
                "reason": "Deterministic rule: GPU-specific shader or pipeline cache folder/files.",
            },
            "deterministic_rule:shader_cache",
        )

    has_shared_asset_ext = any(e in _FAST_SHARED_ASSET_EXTENSIONS for e in norm_exts)

    # Rule 3: Exact Ludusavi PCGamingWiki install-dir config/save match
    if (
        not has_shared_asset_ext
        and isinstance(ludusavi, Mapping)
        and ludusavi.get("matched")
        and rel_sub_fold
    ):
        for lp in ludusavi.get("install_dir_paths") or []:
            if not isinstance(lp, Mapping):
                continue
            lp_tags = {str(t).strip().lower() for t in (lp.get("tags") or []) if str(t).strip()}
            matched_tags = lp_tags & {"config", "save"}
            if not matched_tags:
                continue
            lp_raw = str(lp.get("path") or "").replace("\\", "/").strip("/")
            lp_parts = [p.casefold() for p in lp_raw.split("/") if p and "*" not in p and "?" not in p]
            if not lp_parts:
                continue
            clean_lp = "/".join(lp_parts)
            parent_lp = ""
            if len(lp_parts) >= 2 and "." in lp_parts[-1]:
                parent_lp = "/".join(lp_parts[:-1])
            if (
                rel_sub_fold == clean_lp
                or rel_sub_fold.startswith(clean_lp + "/")
                or (parent_lp and rel_sub_fold == parent_lp)
            ):
                tag_label = "/".join(sorted(matched_tags))
                return (
                    {
                        "category": "user_config",
                        "action": "add_win_redirect",
                        "confidence": 0.97,
                        "redirect_kind": "config",
                        "reason": f"Matched Ludusavi PCGamingWiki install-dir {tag_label} path '{lp_raw}'.",
                    },
                    "deterministic_rule:ludusavi_config",
                )

    # Rule 4: Ephemeral junk (logs, telemetry/APM DBs, crash dumps, webcaches, per-user auth)
    if not has_shared_asset_ext:
        matched_junk_dir = next((seg for seg in rel_sub_parts if seg in _FAST_JUNK_DIR_NAMES), "")
        matched_junk_exts = bool(norm_exts) and norm_exts.issubset(_FAST_JUNK_EXTENSIONS)
        matched_junk_files = bool(sample_names) and all(
            any(fn.startswith(pfx) for pfx in _FAST_JUNK_FILENAME_PREFIXES)
            for fn in sample_names
        )
        if matched_junk_dir or matched_junk_exts or matched_junk_files:
            if matched_junk_dir:
                detail = f"folder '{matched_junk_dir}'"
            elif matched_junk_exts:
                detail = f"extensions {', '.join(sorted(norm_exts)[:4])}"
            else:
                detail = "telemetry/log database files"
            return (
                {
                    "category": "ephemeral_junk",
                    "action": "ignore",
                    "confidence": 0.95,
                    "redirect_kind": "none",
                    "reason": f"Deterministic rule: ephemeral telemetry/log/cache data ({detail}).",
                },
                "deterministic_rule:ephemeral_junk",
            )

    # Rule 5: Standard in-folder user config/save directories (small, config-like extensions only)
    is_config_dir = leaf in _FAST_CONFIG_DIR_NAMES or (
        len(rel_sub_parts) >= 2
        and rel_sub_parts[-2] in _FAST_CONFIG_DIR_NAMES
        and leaf in _FAST_CONFIG_PLATFORM_SUBDIRS
    )
    if (
        not has_shared_asset_ext
        and is_config_dir
        and bool(norm_exts)
        and norm_exts.issubset(_FAST_CONFIG_EXTENSIONS)
        and int(total_bytes or 0) < _FAST_CONFIG_MAX_BYTES
    ):
        return (
            {
                "category": "user_config",
                "action": "add_win_redirect",
                "confidence": 0.92,
                "redirect_kind": "config",
                "reason": f"Deterministic rule: per-PC in-folder config/save directory ('{leaf}').",
            },
            "deterministic_rule:user_config",
        )

    return None


def classify_folder_with_ai(
    *,
    game_name: str,
    game_scope: str,
    target_path: str,
    appid: str = "",
    file_count: int = 0,
    total_bytes: int = 0,
    extensions: Sequence[str] = (),
    sample_files: Sequence[str] = (),
    has_blocked_binaries: bool = False,
    force_refresh: bool = False,
    use_fast_rules: bool = True,
    cfg: Mapping[str, Any] | None = None,
    base: Path | str | None = None,
    vm_name: str = nc.DEFAULT_VM_NAME,
    run_as_user: str | None = None,
    vm_state_cache: dict[str, Any] | None = None,
    prefetched_searches: Mapping[str, Mapping[str, Any]] | None = None,
    llm_fn: Callable[..., dict[str, Any]] | None = None,
    searxng_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Classify one folder via Stage 1 deterministic fast-path rules (rules +
    Ludusavi exact match), then Stage 2 disk cache / SearXNG + dynamic LLM.

    Successful LLM verdicts are cached in ``<state_dir>/ai_cache/folder_decisions.json``
    keyed by provider, model, folder path, and observed file extensions so repeated
    clone disconnects skip redundant LLM inference. Error verdicts are never cached.

    Returns ``{verdict, grounding, error}`` without raising on network/LLM outages
    so callers fail closed gracefully.
    """
    root = state_dir(base)
    active_cfg = dict(cfg or get_config(root))

    # Stage 1: Deterministic fast-path (< 1 ms, skips SearXNG, VM guard, and Ollama)
    ludu: dict[str, Any] | None = None
    if use_fast_rules and active_cfg.get("enable_fast_rules", True):
        ludu = lookup_ludusavi(game_name, appid=appid, cfg=active_cfg, base=root, auto_sync=False)
        fast = _classify_folder_fast_rules(
            target_path=target_path,
            extensions=extensions,
            sample_files=sample_files,
            total_bytes=total_bytes,
            has_blocked_binaries=has_blocked_binaries,
            ludusavi=ludu,
        )
        if fast is not None:
            verdict, rule_source = fast
            return {
                "verdict": verdict,
                "grounding": {
                    "decision_source": rule_source,
                    "fast_rule": True,
                    "ludusavi_matched": bool(ludu.get("matched")),
                    "ludusavi_source": str(ludu.get("source") or ""),
                    "ludusavi_install_paths": [
                        p.get("path") for p in (ludu.get("install_dir_paths") or [])[:8]
                    ],
                    "searxng_ok": False,
                    "searxng_cached": False,
                    "searxng_query": "",
                    "searxng_error": None,
                    "searxng_hits": [],
                    "llm_cached": False,
                },
                "error": None,
            }

    ttl_sec = float(active_cfg.get("search_cache_ttl_hours") or DEFAULT_CACHE_TTL_HOURS) * 3600.0
    cache_key = _folder_cache_key(
        provider=str(active_cfg.get("provider") or "ollama"),
        model=str(active_cfg.get("model") or DEFAULT_AI_MODEL),
        game_scope=game_scope,
        target_path=target_path,
        extensions=extensions,
        has_blocked_binaries=has_blocked_binaries,
    )
    if not force_refresh:
        cached = _lookup_folder_decision_cache(cache_key, ttl_sec, root)
        if cached is not None:
            return cached

    if ludu is None:
        ludu = lookup_ludusavi(game_name, appid=appid, cfg=active_cfg, base=root, auto_sync=False)
    folder_leaf = PurePosixPath(target_path).name
    search_query = build_game_search_query(game_name, folder_hint=folder_leaf)
    if isinstance(prefetched_searches, Mapping) and search_query in prefetched_searches:
        search_res = dict(prefetched_searches[search_query])
    else:
        search_caller = searxng_fn or query_searxng
        search_res = search_caller(search_query, active_cfg, root)
    hits = list(search_res.get("results") or [])

    grounding = {
        "decision_source": "llm",
        "fast_rule": False,
        "ludusavi_matched": bool(ludu.get("matched")),
        "ludusavi_source": str(ludu.get("source") or ""),
        "ludusavi_install_paths": [p.get("path") for p in (ludu.get("install_dir_paths") or [])[:8]],
        "searxng_ok": bool(search_res.get("ok")),
        "searxng_cached": bool(search_res.get("cached")),
        "searxng_query": search_query,
        "searxng_error": search_res.get("error"),
        "searxng_hits": [{"title": h.get("title", ""), "url": h.get("url", "")} for h in hits[:5]],
        "llm_cached": False,
    }

    vm_guard = _check_vm_blocks_ai(
        active_cfg,
        vm_name,
        run_as_user or nc.resolve_default_run_as(),
        vm_state_cache=vm_state_cache,
    )
    if vm_guard:
        return {
            "verdict": {
                "category": "suspicious_review",
                "action": "manual_review",
                "confidence": 0.0,
                "redirect_kind": "none",
                "reason": vm_guard,
            },
            "grounding": grounding,
            "error": vm_guard,
        }

    prompt = _build_folder_prompt(
        game_name=game_name,
        game_scope=game_scope,
        appid=appid,
        target_path=target_path,
        file_count=file_count,
        total_bytes=total_bytes,
        extensions=extensions,
        sample_files=sample_files,
        ludusavi=ludu,
        searxng_hits=hits,
    )

    caller = llm_fn or query_llm_decision
    try:
        verdict = caller(_SYSTEM_PROMPT, prompt, active_cfg)
        _store_folder_decision_cache(
            cache_key,
            target_path=target_path,
            model=str(active_cfg.get("model") or DEFAULT_AI_MODEL),
            verdict=verdict,
            grounding=grounding,
            root=root,
        )
        return {"verdict": verdict, "grounding": grounding, "error": None}
    except Exception as exc:
        err = _sanitize_text(str(exc), max_len=300)
        return {
            "verdict": {
                "category": "suspicious_review",
                "action": "manual_review",
                "confidence": 0.0,
                "redirect_kind": "none",
                "reason": f"LLM unavailable ({err}); failing closed to manual review.",
            },
            "grounding": grounding,
            "error": err,
        }


# ---------------------------------------------------------------------------
# Policy Enforcement & Real-Disk Action Applier (`ON` mode or User Approve)
# ---------------------------------------------------------------------------


def _build_win_redirect_entry(
    *,
    game_name: str,
    target_path: str,
    kind: str,
    source: str = "ai",
) -> dict[str, Any]:
    game_slug = _slugify(game_name, max_len=24)
    leaf_slug = _slugify(PurePosixPath(target_path).name, max_len=20)
    short_hash = hashlib.sha1(target_path.casefold().encode("utf-8")).hexdigest()[:6]
    rec_id = f"ai-{game_slug}-{leaf_slug}-{short_hash}"[:60].strip("-")
    win_game = re.sub(r"[^A-Za-z0-9._ -]+", "_", game_name).strip(" ._") or "Game"
    win_leaf = re.sub(r"[^A-Za-z0-9._ -]+", "_", PurePosixPath(target_path).name).strip(" ._") or kind
    norm_kind = "shader_cache" if kind == "shader_cache" else ("client_only" if kind == "client_only" else "config")
    return {
        "id": rec_id,
        "label": f"{game_name} — {PurePosixPath(target_path).name} (AI {norm_kind})",
        "kind": norm_kind,
        "master_rel_path": target_path,
        "windows_target": f"C:\\GameData\\{win_game}\\{win_leaf}",
        "seed_defaults": norm_kind == "config",
        "enabled": True,
        "source": _sanitize_text(source, max_len=48) or "ai",
    }


def apply_decision_to_configs(
    decision: Mapping[str, Any],
    base: Path | str | None = None,
) -> tuple[bool, str]:
    """
    Apply a verified AI decision to ``clone_whitelist.json`` or ``win_redirects.json``.

    Strictly validates paths using ``merge_clone_changes`` and ``win_redirects``
    validators so unsafe paths, system folders, or nested redirects are always rejected.
    """
    import merge_clone_changes as mcc
    import win_redirects as wr

    root = state_dir(base)
    action = str(decision.get("action") or "")
    target_path_raw = str(decision.get("target_path") or "").strip()
    if not target_path_raw:
        return (False, "Decision has no target_path.")

    try:
        norm_rel = mcc.normalize_rel_path(target_path_raw)
    except mcc.CloneChangesError as exc:
        return (False, f"Blocked by path policy: {exc}")

    if action in ("merge_and_whitelist", "merge_once"):
        if action == "merge_once":
            return (True, f"Approved one-time merge for '{norm_rel}' (whitelist unchanged).")
        wl_info = mcc.get_whitelist(root)
        entries = list(wl_info.get("entries") or [])
        folded = {e.casefold() for e in entries}
        if norm_rel.casefold() in folded:
            return (True, f"'{norm_rel}' is already in clone_whitelist.json.")
        entries.append(norm_rel)
        mcc.set_whitelist(entries, root, smart_options=wl_info.get("smart_options"))
        return (True, f"Added '{norm_rel}' to clone_whitelist.json.")

    if action == "add_win_redirect":
        kind = str(decision.get("redirect_kind") or "")
        if kind not in ("shader_cache", "config"):
            kind = "shader_cache" if decision.get("category") == "shader_cache" else "config"
        game_name = str(decision.get("game_name") or PurePosixPath(norm_rel).parts[0])
        reg = wr.get_redirects(root)
        existing = list(reg.get("entries") or [])
        rel_fold = norm_rel.casefold()
        for item in existing:
            ex_fold = str(item.get("master_rel_path") or "").casefold()
            if ex_fold == rel_fold:
                return (True, f"'{norm_rel}' already has a Windows redirect ({item.get('id')}).")
            if rel_fold.startswith(ex_fold + "/") or ex_fold.startswith(rel_fold + "/"):
                return (
                    False,
                    f"Redirect conflict: '{norm_rel}' overlaps existing redirect '{item.get('master_rel_path')}'.",
                )
        src_tag = f"ai:{decision.get('model')}" if decision.get("model") else "ai"
        new_entry = _build_win_redirect_entry(
            game_name=game_name, target_path=norm_rel, kind=kind, source=src_tag
        )
        existing.append(new_entry)
        try:
            wr.set_redirects(existing, root)
        except wr.WinRedirectError as exc:
            return (False, f"Blocked by win_redirects policy: {exc}")
        return (
            True,
            f"Added '{norm_rel}' -> '{new_entry['windows_target']}' ({kind}) to client_local_paths.txt & win_redirects.json.",
        )

    if action == "ignore":
        return (True, f"Marked '{norm_rel}' as ignored ephemeral data.")

    return (False, f"Action '{action}' requires manual review.")


def approve_decision_by_id(
    decision_id: str,
    base: Path | str | None = None,
) -> dict[str, Any]:
    """Operator manually approves an advisory/skipped decision from Cockpit."""
    root = state_dir(base)
    all_items = get_decisions(root, limit=0)
    match = next((d for d in all_items if str(d.get("id")) == str(decision_id)), None)
    if match is None:
        raise AiAdvisorError(f"AI decision {decision_id!r} not found.")
    if str(match.get("action") or "") == "merge_once":
        raise AiAdvisorError(
            "One-time merge decisions ('merge_once') cannot be applied from config-only approval; "
            "merge the files directly in the Clone Changes tab."
        )
    ok, summary = apply_decision_to_configs(match, root)
    if not ok:
        raise AiAdvisorError(summary)
    return update_decision_status(
        decision_id,
        status="approved_by_user",
        applied=True,
        applied_summary=summary,
        base=root,
    )


def dismiss_decision_by_id(
    decision_id: str,
    base: Path | str | None = None,
) -> dict[str, Any]:
    return update_decision_status(
        decision_id,
        status="dismissed",
        applied=False,
        applied_summary="Dismissed by operator.",
        base=base,
    )


def reevaluate_decision_by_id(
    decision_id: str,
    base: Path | str | None = None,
    *,
    vm_name: str = nc.DEFAULT_VM_NAME,
    run_as_user: str | None = None,
    force_refresh: bool = True,
    llm_fn: Callable[..., dict[str, Any]] | None = None,
    searxng_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Re-run grounding + LLM classification for an existing unapplied decision
    (typically one in ``error`` status after an LLM timeout) and update it in place.
    """
    import merge_clone_changes as mcc

    root = state_dir(base)
    cfg = get_config(root)
    mode = str(cfg.get("mode") or "off")
    if mode == "off":
        raise AiAdvisorError(
            "AI Mode is OFF. Switch AI Mode to ADVISORY or ON before re-evaluating."
        )

    all_items = get_decisions(root, limit=0)
    match = next((d for d in all_items if str(d.get("id")) == str(decision_id)), None)
    if match is None:
        raise AiAdvisorError(f"AI decision {decision_id!r} not found.")
    if match.get("applied"):
        raise AiAdvisorError("Decision was already applied and cannot be re-evaluated.")
    target_path = str(match.get("target_path") or "").strip()
    if not target_path:
        raise AiAdvisorError("Decision has no target_path to re-evaluate.")

    sample_files = [str(f) for f in (match.get("sample_files") or []) if str(f).strip()]
    stored_exts = [str(e).lower() for e in (match.get("extensions") or []) if str(e).strip()]
    if stored_exts:
        extensions = sorted(set(stored_exts))
    else:
        extensions = sorted({Path(f).suffix.lower() for f in sample_files if Path(f).suffix})

    has_blocked_binaries = bool(match.get("has_blocked_binaries")) or any(
        ext in mcc.BLOCKED_EXTENSIONS for ext in extensions
    )
    game_scope = str(match.get("game_scope") or "")
    game_name = str(match.get("game_name") or game_scope or PurePosixPath(target_path).parts[0])
    appid = str(match.get("appid") or "")
    file_count = int(match.get("file_count") or len(sample_files))
    total_bytes = int(match.get("total_bytes") or 0)

    root.mkdir(parents=True, exist_ok=True)
    triage_lock_path = root / AI_TRIAGE_LOCK_FILENAME
    triage_fp = open(triage_lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(triage_fp.fileno(), fcntl.LOCK_EX)
        classification = classify_folder_with_ai(
            game_name=game_name,
            game_scope=game_scope,
            target_path=target_path,
            appid=appid,
            file_count=file_count,
            total_bytes=total_bytes,
            extensions=extensions,
            sample_files=sample_files,
            has_blocked_binaries=has_blocked_binaries,
            force_refresh=force_refresh,
            cfg=cfg,
            base=root,
            vm_name=vm_name,
            run_as_user=run_as_user,
            llm_fn=llm_fn,
            searxng_fn=searxng_fn,
        )
    finally:
        try:
            fcntl.flock(triage_fp.fileno(), fcntl.LOCK_UN)
        finally:
            triage_fp.close()

    outcome = _compute_decision_outcome(
        mode=mode,
        cfg=cfg,
        target_path=target_path,
        game_name=game_name,
        classification=classification,
        base=root,
        has_blocked_binaries=has_blocked_binaries,
        allow_merge_once_apply=False,
    )

    now = _now()
    fp = _state_lock_fd(root)
    try:
        raw = _read_json(decisions_path(root))
        items = list(raw.get("decisions") or []) if isinstance(raw, Mapping) else []
        updated_record: dict[str, Any] | None = None
        for item in items:
            if isinstance(item, dict) and str(item.get("id")) == str(decision_id):
                item["mode"] = mode
                item["category"] = outcome["category"]
                item["action"] = outcome["action"]
                item["confidence"] = round(outcome["confidence"], 4)
                item["redirect_kind"] = outcome["redirect_kind"]
                item["reason"] = _sanitize_text(outcome["reason"], max_len=600)
                item["model"] = (
                    "fast-rule"
                    if outcome["grounding"].get("fast_rule")
                    else str(cfg.get("model") or DEFAULT_AI_MODEL)
                )
                item["provider"] = str(cfg.get("provider") or "ollama")
                item["grounding"] = outcome["grounding"]
                item["status"] = outcome["status"]
                item["applied"] = bool(outcome["applied"])
                item["applied_summary"] = _sanitize_text(outcome["applied_summary"], max_len=400)
                item["extensions"] = extensions[:15]
                item["has_blocked_binaries"] = has_blocked_binaries
                item["acted_at"] = now
                item["acted_at_iso"] = _iso(now)
                item["reevaluated_at"] = now
                item["reevaluated_at_iso"] = _iso(now)
                updated_record = dict(item)
                break
        if updated_record is None:
            raise AiAdvisorError(f"AI decision {decision_id!r} not found.")
        _atomic_write_json(
            decisions_path(root),
            {"version": 1, "updated_at": now, "decisions": items},
        )
        return updated_record
    finally:
        _release_lock(fp)


# ---------------------------------------------------------------------------
# New Game Detection (Manifest Diff + Shallow Folder Probe, No Whole-Disk Scan)
# ---------------------------------------------------------------------------


def _parse_steam_acf_minimal(acf_path: Path) -> tuple[str, str, str] | None:
    """Fast stdlib parser for Steam appmanifest_*.acf -> (appid, name, installdir)."""
    try:
        text = acf_path.read_text(encoding="utf-8", errors="replace")[:65536]
    except OSError:
        return None
    m_id = re.search(r'"appid"\s+"(\d+)"', text, re.IGNORECASE)
    m_name = re.search(r'"name"\s+"([^"]+)"', text, re.IGNORECASE)
    m_dir = re.search(r'"installdir"\s+"([^"]+)"', text, re.IGNORECASE)
    if not m_id or not m_dir:
        return None
    appid = m_id.group(1).strip()
    installdir = m_dir.group(1).strip()
    name = (m_name.group(1).strip() if m_name else installdir) or installdir
    return (appid, name, installdir)


def _discover_games_on_mount(
    mount_root: Path,
    *,
    steam_subdir: str = "SteamLibrary",
    hoyo_subdir: str = "hoyo",
) -> dict[str, dict[str, Any]]:
    """
    Discover installed Steam, HoYoPlay, and standalone top-level games on a mounted
    master volume using fast manifest/1-level scans (never walks the full NTFS tree).
    """
    discovered: dict[str, dict[str, Any]] = {}

    def _find_child_ci(parent: Path, want: str) -> Path | None:
        if not parent.is_dir():
            return None
        w = want.casefold()
        try:
            with os.scandir(parent) as it:
                for entry in it:
                    if entry.name.casefold() == w and entry.is_dir(follow_symlinks=False):
                        return Path(entry.path)
        except OSError:
            pass
        return None

    # 1. Steam: read tiny appmanifest_*.acf files
    steam_dir = _find_child_ci(mount_root, steam_subdir)
    if steam_dir is not None:
        steamapps = _find_child_ci(steam_dir, "steamapps")
        common_dir = _find_child_ci(steamapps, "common") if steamapps else None
        if steamapps is not None:
            try:
                with os.scandir(steamapps) as it:
                    for entry in it:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        fname = entry.name.lower()
                        if not (fname.startswith("appmanifest_") and fname.endswith(".acf")):
                            continue
                        parsed = _parse_steam_acf_minimal(Path(entry.path))
                        if not parsed:
                            continue
                        appid, name, installdir = parsed
                        if "/" in installdir or "\\" in installdir or installdir in (".", ".."):
                            continue
                        scope_id = f"steam:{installdir.casefold()}"
                        rel_path = f"{steam_dir.name}/{steamapps.name}/{(common_dir.name if common_dir else 'common')}/{installdir}"
                        discovered[scope_id] = {
                            "scope_id": scope_id,
                            "platform": "steam",
                            "appid": appid,
                            "name": name,
                            "install_rel_path": rel_path,
                        }
            except OSError:
                pass

    # 2. HoYoPlay: 1-level subdirs under hoyo/
    hoyo_dir = _find_child_ci(mount_root, hoyo_subdir)
    if hoyo_dir is not None:
        try:
            with os.scandir(hoyo_dir) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False) or entry.name.startswith("."):
                        continue
                    scope_id = f"hoyo:{entry.name.casefold()}"
                    discovered[scope_id] = {
                        "scope_id": scope_id,
                        "platform": "hoyo",
                        "appid": "",
                        "name": entry.name,
                        "install_rel_path": f"{hoyo_dir.name}/{entry.name}",
                    }
        except OSError:
            pass

    # 3. Standalone top-level game directories (1-level only, skip system & known roots)
    skip_top = set(_SKIP_STANDALONE_TOP_DIRS)
    skip_top.add(steam_subdir.casefold())
    skip_top.add(hoyo_subdir.casefold())
    try:
        with os.scandir(mount_root) as it:
            for entry in it:
                if not entry.is_dir(follow_symlinks=False) or entry.name.startswith("."):
                    continue
                if entry.name.casefold() in skip_top:
                    continue
                scope_id = f"path:{entry.name.casefold()}"
                discovered[scope_id] = {
                    "scope_id": scope_id,
                    "platform": "standalone",
                    "appid": "",
                    "name": entry.name,
                    "install_rel_path": entry.name,
                }
    except OSError:
        pass

    return discovered


def _collect_shallow_candidate_dirs(
    mount_root: Path,
    game_rel_path: str,
    *,
    max_depth: int = 3,
    max_candidates: int = 8,
) -> list[dict[str, Any]]:
    """
    Walk at most ``max_depth`` levels inside ONE game directory to locate likely
    config, shader-cache, or dynamic resource subdirectories without scanning the disk.
    """
    game_abs = mount_root / game_rel_path
    if not game_abs.is_dir() or game_abs.is_symlink():
        return []
    candidates: list[dict[str, Any]] = []
    hint_names = (
        _PROACTIVE_SHADER_DIR_HINTS | _PROACTIVE_CONFIG_DIR_HINTS | _PROACTIVE_RESOURCE_DIR_HINTS
    )
    queue: list[tuple[Path, str, int]] = [(game_abs, game_rel_path, 0)]
    visited = 0

    while queue and len(candidates) < max_candidates and visited < 300:
        cur_path, cur_rel, depth = queue.pop(0)
        if depth >= max_depth:
            continue
        try:
            with os.scandir(cur_path) as it:
                entries = sorted(it, key=lambda e: e.name.casefold())
        except OSError:
            continue
        for entry in entries:
            visited += 1
            if not entry.is_dir(follow_symlinks=False) or entry.name.startswith("."):
                continue
            child_rel = f"{cur_rel}/{entry.name}"
            folded = entry.name.casefold()
            is_hint = folded in hint_names or folded.endswith("_data") or "shader" in folded or "config" in folded
            if is_hint:
                samples: list[str] = []
                exts: set[str] = set()
                try:
                    with os.scandir(entry.path) as sub_it:
                        for sub in sub_it:
                            if len(samples) >= 8:
                                break
                            samples.append(sub.name)
                            if sub.is_file(follow_symlinks=False):
                                ext = Path(sub.name).suffix.lower()
                                if ext:
                                    exts.add(ext)
                except OSError:
                    pass
                candidates.append(
                    {
                        "target_path": child_rel,
                        "sample_files": samples,
                        "extensions": sorted(exts),
                    }
                )
                if len(candidates) >= max_candidates:
                    break
            if depth + 1 < max_depth:
                queue.append((Path(entry.path), child_rel, depth + 1))

    return candidates


def detect_new_games_on_mount(
    mount_root: Path,
    *,
    steam_subdir: str = "SteamLibrary",
    hoyo_subdir: str = "hoyo",
    trigger: str = "new_game_install",
    base: Path | str | None = None,
    vm_name: str = nc.DEFAULT_VM_NAME,
    run_as_user: str | None = None,
    force_analyze_scopes: Sequence[str] | None = None,
    logger: Any = None,
    llm_fn: Callable[..., dict[str, Any]] | None = None,
    searxng_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Detect newly installed games on a mounted ``lv_game_master``, ground them with
    Ludusavi Manifest + SearXNG, ask the configured LLM about likely shader cache /
    config / resource folders, log all decisions, and apply them if AI Mode is ``on``.
    """
    root = state_dir(base)
    cfg = get_config(root)
    mode = cfg.get("mode", "off")
    if mode == "off" or not cfg.get("enable_new_game_detection", True):
        return {"mode": mode, "new_games": [], "decisions": []}

    discovered = _discover_games_on_mount(
        mount_root, steam_subdir=steam_subdir, hoyo_subdir=hoyo_subdir
    )
    known = get_known_games(root)
    force_set = {s.casefold() for s in (force_analyze_scopes or ())}
    now = _now()

    new_scopes: list[str] = []
    for scope_id, info in discovered.items():
        if scope_id not in known:
            known[scope_id] = {
                **info,
                "status": "awaiting_first_play",
                "first_seen_at": now,
                "first_seen_at_iso": _iso(now),
                "last_seen_at": now,
                "last_seen_at_iso": _iso(now),
            }
            new_scopes.append(scope_id)
        else:
            known[scope_id]["last_seen_at"] = now
            known[scope_id]["last_seen_at_iso"] = _iso(now)
            known[scope_id]["install_rel_path"] = info["install_rel_path"]
            if info.get("appid"):
                known[scope_id]["appid"] = info["appid"]
            if info.get("name"):
                known[scope_id]["name"] = info["name"]
            if scope_id.casefold() in force_set:
                new_scopes.append(scope_id)

    _save_known_games(known, root)
    if not new_scopes:
        return {"mode": mode, "new_games": [], "decisions": []}

    decisions_out: list[dict[str, Any]] = []
    vm_state_cache: dict[str, Any] = {}
    for scope_id in new_scopes:
        ginfo = known[scope_id]
        gname = str(ginfo.get("name") or scope_id)
        gpath = str(ginfo.get("install_rel_path") or "")
        appid = str(ginfo.get("appid") or "")
        if logger and hasattr(logger, "log"):
            logger.log(f"[AI] New game detected ({mode}): {gname} [{scope_id}] at '{gpath}'")

        # Check Ludusavi install-dir hints + shallow 3-level folder probe
        ludu = lookup_ludusavi(gname, appid=appid, cfg=cfg, base=root, auto_sync=False)
        shallow = _collect_shallow_candidate_dirs(mount_root, gpath, max_depth=3, max_candidates=6)
        seen_targets: set[str] = {c["target_path"].casefold() for c in shallow}
        for lp in (ludu.get("install_dir_paths") or [])[:4]:
            rel_sub = str(lp.get("path") or "").strip("/")
            if not rel_sub:
                continue
            # Strip wildcard leaf if present so we target the folder
            parts = [p for p in rel_sub.split("/") if p and "*" not in p and "?" not in p]
            if not parts:
                continue
            cand_rel = f"{gpath}/{'/'.join(parts)}"
            if cand_rel.casefold() not in seen_targets:
                seen_targets.add(cand_rel.casefold())
                shallow.append(
                    {
                        "target_path": cand_rel,
                        "sample_files": [f"(Ludusavi manifest tags={','.join(lp.get('tags') or [])})"],
                        "extensions": [],
                    }
                )

        if not shallow:
            # Record a single new-game awareness entry noting first-play watch is armed
            rec = record_decision(
                {
                    "mode": mode,
                    "trigger": trigger,
                    "game_scope": scope_id,
                    "game_name": gname,
                    "appid": appid,
                    "target_path": gpath,
                    "file_count": 0,
                    "total_bytes": 0,
                    "sample_files": [],
                    "category": "suspicious_review",
                    "action": "manual_review",
                    "confidence": 1.0,
                    "redirect_kind": "none",
                    "reason": (
                        f"New game '{gname}' detected. No obvious in-folder config/shader "
                        "directories exist yet; armed first-play targeted watch for next disconnect."
                    ),
                    "model": cfg.get("model"),
                    "provider": cfg.get("provider"),
                    "grounding": {
                        "ludusavi_matched": bool(ludu.get("matched")),
                        "ludusavi_source": str(ludu.get("source") or ""),
                        "ludusavi_install_paths": [
                            p.get("path") for p in (ludu.get("install_dir_paths") or [])[:6]
                        ],
                        "searxng_ok": False,
                        "searxng_hits": [],
                    },
                    "status": "advisory_logged",
                    "applied": False,
                    "applied_summary": "Armed awaiting_first_play watch.",
                },
                root,
            )
            decisions_out.append(rec)
            continue

        for cand in shallow:
            res = classify_folder_with_ai(
                game_name=gname,
                game_scope=scope_id,
                target_path=cand["target_path"],
                appid=appid,
                file_count=len(cand["sample_files"]),
                total_bytes=0,
                extensions=cand["extensions"],
                sample_files=cand["sample_files"],
                cfg=cfg,
                base=root,
                vm_name=vm_name,
                run_as_user=run_as_user,
                vm_state_cache=vm_state_cache,
                llm_fn=llm_fn,
                searxng_fn=searxng_fn,
            )
            rec = _finalize_and_log_decision(
                mode=mode,
                cfg=cfg,
                trigger=trigger,
                clone_lv="",
                game_scope=scope_id,
                game_name=gname,
                appid=appid,
                target_path=cand["target_path"],
                file_count=len(cand["sample_files"]),
                total_bytes=0,
                sample_files=cand["sample_files"],
                extensions=cand["extensions"],
                classification=res,
                base=root,
                logger=logger,
            )
            decisions_out.append(rec)

    return {
        "mode": mode,
        "new_games": [known[s] for s in new_scopes],
        "decisions": decisions_out,
    }


# ---------------------------------------------------------------------------
# Clone Diff Triage & Clone Merge Decision Engine
# ---------------------------------------------------------------------------


def _target_folder_for_path(rel_path: str) -> str:
    """
    Collapse a file path into its meaningful parent folder (capped at game + 3 levels),
    NEVER collapsing into a library container or a game's root install directory.
    """
    p = PurePosixPath(rel_path)
    parts = [c for c in p.parent.parts if c not in ("", ".")]
    if not parts:
        return rel_path
    folded = [c.casefold() for c in parts]
    # Never collapse a file sitting directly in a library container or game install root
    # into that whole container / game root folder.
    if folded[0] == "steamlibrary":
        if len(folded) <= 2:
            return rel_path
        if folded[1] == "steamapps" and len(folded) >= 3 and folded[2] == "common":
            if len(folded) <= 4:
                return rel_path
            return "/".join(parts[:7])  # SteamLibrary/steamapps/common/<Game>/a/b/c
        return "/".join(parts[:4])
    if folded[0] == "hoyo":
        if len(folded) <= 2:
            return rel_path
        return "/".join(parts[:5])  # hoyo/<Game>/a/b/c
    if len(folded) <= 1:
        return rel_path
    return "/".join(parts[:4])


def _game_name_from_scope(game_scope: str, known_games: Mapping[str, Mapping[str, Any]]) -> tuple[str, str]:
    info = known_games.get(game_scope)
    if isinstance(info, Mapping):
        return (str(info.get("name") or game_scope), str(info.get("appid") or ""))
    if ":" in game_scope:
        return (game_scope.split(":", 1)[1], "")
    return (game_scope, "")


def _compute_decision_outcome(
    *,
    mode: str,
    cfg: Mapping[str, Any],
    target_path: str,
    game_name: str,
    classification: Mapping[str, Any],
    base: Path,
    has_blocked_binaries: bool = False,
    allow_merge_once_apply: bool = True,
) -> dict[str, Any]:
    verdict = dict(classification.get("verdict") or {})
    grounding = dict(classification.get("grounding") or {})
    err = classification.get("error")

    category = str(verdict.get("category") or "suspicious_review")
    action = str(verdict.get("action") or "manual_review")
    confidence = float(verdict.get("confidence") or 0.0)
    redirect_kind = str(verdict.get("redirect_kind") or "none")
    reason = str(verdict.get("reason") or "")
    min_conf = float(cfg.get("min_confidence") or DEFAULT_MIN_CONFIDENCE)

    status = "advisory_logged"
    applied = False
    applied_summary = "Logged only (ADVISORY mode — no changes made to disk)."

    if err:
        status = "error"
        applied = False
        applied_summary = f"AI unavailable: {err}"
    elif (has_blocked_binaries and action in ("merge_and_whitelist", "merge_once")) or (
        str(grounding.get("decision_source") or "") == "deterministic_rule:blocked_binary"
    ):
        status = "blocked_by_policy"
        applied = False
        applied_summary = "Blocked by deterministic security policy: folder contains executable/blocked binaries."
    elif mode == "on":
        feature_allowed = True
        if action in ("merge_and_whitelist", "merge_once") and not cfg.get("enable_resource_merge", True):
            feature_allowed = False
            applied_summary = "Resource merge automation is disabled in AI config."
        elif action == "add_win_redirect" and not cfg.get("enable_local_folder_redirects", True):
            feature_allowed = False
            applied_summary = "Local folder redirect automation is disabled in AI config."

        if not feature_allowed:
            status = "advisory_logged"
        elif action == "manual_review" or category == "suspicious_review":
            status = "skipped_low_confidence"
            applied_summary = "AI recommended manual review; left untouched."
        elif confidence < min_conf:
            status = "skipped_low_confidence"
            applied_summary = (
                f"Confidence {confidence:.2f} below threshold {min_conf:.2f}; logged for review only."
            )
        elif action == "ignore" and category == "ephemeral_junk":
            status = "applied_ignored"
            applied = True
            applied_summary = f"Excluded ephemeral folder '{target_path}' from clone merge."
        elif action == "merge_once" and not allow_merge_once_apply:
            status = "advisory_logged"
            applied = False
            applied_summary = (
                "One-time merge ('merge_once') requires merging files from the Clone Changes tab."
            )
        else:
            ok, summary = apply_decision_to_configs(
                {
                    "action": action,
                    "category": category,
                    "redirect_kind": redirect_kind,
                    "target_path": target_path,
                    "game_name": game_name,
                    "model": str(cfg.get("model") or DEFAULT_AI_MODEL),
                },
                base,
            )
            if ok:
                status = "applied"
                applied = True
                applied_summary = summary
            else:
                status = "blocked_by_policy"
                applied = False
                applied_summary = summary

    return {
        "category": category,
        "action": action,
        "confidence": confidence,
        "redirect_kind": redirect_kind,
        "reason": reason,
        "grounding": grounding,
        "status": status,
        "applied": applied,
        "applied_summary": applied_summary,
    }


def _finalize_and_log_decision(
    *,
    mode: str,
    cfg: Mapping[str, Any],
    trigger: str,
    clone_lv: str,
    game_scope: str,
    game_name: str,
    appid: str,
    target_path: str,
    file_count: int,
    total_bytes: int,
    sample_files: Sequence[str],
    classification: Mapping[str, Any],
    base: Path,
    logger: Any = None,
    has_blocked_binaries: bool = False,
    extensions: Sequence[str] = (),
) -> dict[str, Any]:
    outcome = _compute_decision_outcome(
        mode=mode,
        cfg=cfg,
        target_path=target_path,
        game_name=game_name,
        classification=classification,
        base=base,
        has_blocked_binaries=has_blocked_binaries,
        allow_merge_once_apply=True,
    )
    category = outcome["category"]
    action = outcome["action"]
    confidence = outcome["confidence"]
    status = outcome["status"]
    applied_summary = outcome["applied_summary"]

    record = record_decision(
        {
            "mode": mode,
            "trigger": trigger,
            "clone": clone_lv,
            "game_scope": game_scope,
            "game_name": game_name,
            "appid": appid,
            "target_path": target_path,
            "file_count": int(file_count),
            "total_bytes": int(total_bytes),
            "sample_files": list(sample_files)[:10],
            "extensions": sorted({str(e).lower() for e in extensions if str(e).strip()})[:15],
            "has_blocked_binaries": bool(has_blocked_binaries),
            "category": category,
            "action": action,
            "confidence": round(confidence, 4),
            "redirect_kind": outcome["redirect_kind"],
            "reason": outcome["reason"],
            "model": (
                "fast-rule"
                if outcome["grounding"].get("fast_rule")
                else str(cfg.get("model") or DEFAULT_AI_MODEL)
            ),
            "provider": str(cfg.get("provider") or "ollama"),
            "grounding": outcome["grounding"],
            "status": status,
            "applied": outcome["applied"],
            "applied_summary": applied_summary,
        },
        base,
    )
    if logger and hasattr(logger, "log"):
        logger.log(
            f"[AI:{mode.upper()}] {target_path} -> {category}/{action} "
            f"(conf={confidence:.2f}, status={status}): {applied_summary}"
        )
    return record


def evaluate_clone_changes(
    changed_records: Sequence[Mapping[str, Any]],
    *,
    clone_lv: str,
    trigger: str = "auto_merge",
    base: Path | str | None = None,
    vm_name: str = nc.DEFAULT_VM_NAME,
    run_as_user: str | None = None,
    max_folders: int = 25,
    force_refresh: bool = False,
    logger: Any = None,
    llm_fn: Callable[..., dict[str, Any]] | None = None,
    searxng_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Evaluate changed files from a clone diff, grouping by ``(game_scope, folder)``.

    Returns:
      - ``mode``: active AI mode
      - ``decisions``: list of logged decision records
      - ``merge_approved_paths``: file paths AI approved for merging (non-empty ONLY in ``on`` mode,
        and strictly excluding policy-blocked/executable files!)
      - ``exclude_from_merge_paths``: file paths AI classified as shader_cache / user_config /
        ephemeral_junk (non-empty ONLY in ``on`` mode)
      - ``redirects_added``: list of target folders added to ``win_redirects.json``
      - ``whitelisted_added``: list of target folders added to ``clone_whitelist.json``
    """
    import merge_clone_changes as mcc

    root = state_dir(base)
    cfg = get_config(root)
    mode = cfg.get("mode", "off")
    if mode == "off" or not changed_records:
        return {
            "mode": mode,
            "decisions": [],
            "merge_approved_paths": [],
            "exclude_from_merge_paths": [],
            "redirects_added": [],
            "whitelisted_added": [],
        }

    known_games = get_known_games(root)

    # Group changed files by folder
    groups: dict[str, dict[str, Any]] = {}
    for rec in changed_records:
        rel = str(rec.get("path") or "").strip()
        if not rel:
            continue
        folder = _target_folder_for_path(rel)
        gscope = str(rec.get("game_scope") or mcc.resolve_game_scope(rel)[0])
        grp = groups.setdefault(
            folder.casefold(),
            {
                "target_path": folder,
                "game_scope": gscope,
                "records": [],
                "safe_paths": [],
                "all_paths": [],
                "total_bytes": 0,
                "extensions": set(),
                "sample_files": [],
                "has_blocked_binaries": False,
            },
        )
        grp["records"].append(rec)
        grp["all_paths"].append(rel)
        grp["total_bytes"] += int(rec.get("size") or 0)
        ext = Path(rel).suffix.lower()
        if ext:
            grp["extensions"].add(ext)
        if len(grp["sample_files"]) < 10:
            grp["sample_files"].append(PurePosixPath(rel).name)

        # Hard deterministic security check: executables / blocked files are NEVER merge-approved
        is_binary_blocked = mcc._is_binary_consistency_blocker(rec)
        if is_binary_blocked:
            grp["has_blocked_binaries"] = True
        elif rec.get("status") == "eligible" or (
            rec.get("status") == "blocked"
            and "overwrite" in str(rec.get("reason") or "").casefold()
            and not is_binary_blocked
            and ext not in mcc.BLOCKED_EXTENSIONS
        ):
            grp["safe_paths"].append(rel)

    # Prioritize larger / multi-file groups first, capped to bound CPU time on 4-core NAS
    ordered_groups = sorted(
        groups.values(),
        key=lambda g: (len(g["records"]), g["total_bytes"]),
        reverse=True,
    )[:max_folders]

    decisions: list[dict[str, Any]] = []
    merge_approved: list[str] = []
    exclude_paths: list[str] = []
    redirects_added: list[str] = []
    whitelisted_added: list[str] = []

    # Pre-resolve game metadata and concurrently pre-fetch SearXNG only for
    # folders that miss both Stage 1 fast rules and the folder decision cache.
    resolved_items: list[tuple[dict[str, Any], str, str, list[str]]] = []
    queries_to_prefetch: list[str] = []
    seen_prefetch_queries: set[str] = set()
    ttl_sec = float(cfg.get("search_cache_ttl_hours") or DEFAULT_CACHE_TTL_HOURS) * 3600.0
    fast_rules_on = bool(cfg.get("enable_fast_rules", True))

    for grp in ordered_groups:
        gname, appid = _game_name_from_scope(grp["game_scope"], known_games)
        sorted_exts = sorted(grp["extensions"])
        resolved_items.append((grp, gname, appid, sorted_exts))
        if not cfg.get("searxng_enabled", True):
            continue
        if fast_rules_on:
            ludu = lookup_ludusavi(gname, appid=appid, cfg=cfg, base=root, auto_sync=False)
            if (
                _classify_folder_fast_rules(
                    target_path=grp["target_path"],
                    extensions=sorted_exts,
                    sample_files=grp["sample_files"],
                    total_bytes=grp["total_bytes"],
                    has_blocked_binaries=grp["has_blocked_binaries"],
                    ludusavi=ludu,
                )
                is not None
            ):
                continue
        if not force_refresh:
            ckey = _folder_cache_key(
                provider=str(cfg.get("provider") or "ollama"),
                model=str(cfg.get("model") or DEFAULT_AI_MODEL),
                game_scope=grp["game_scope"],
                target_path=grp["target_path"],
                extensions=sorted_exts,
                has_blocked_binaries=grp["has_blocked_binaries"],
            )
            if _lookup_folder_decision_cache(ckey, ttl_sec, root) is not None:
                continue
        q = build_game_search_query(gname, folder_hint=PurePosixPath(grp["target_path"]).name)
        if q not in seen_prefetch_queries:
            seen_prefetch_queries.add(q)
            queries_to_prefetch.append(q)

    prefetched_searches: dict[str, dict[str, Any]] = {}
    if len(queries_to_prefetch) >= 2:
        search_caller = searxng_fn or query_searxng

        def _fetch_one(query_str: str) -> tuple[str, dict[str, Any]]:
            try:
                return (query_str, dict(search_caller(query_str, cfg, root)))
            except Exception as exc:
                return (
                    query_str,
                    {"ok": False, "cached": False, "query": query_str, "results": [], "error": str(exc)},
                )

        with ThreadPoolExecutor(max_workers=min(4, len(queries_to_prefetch))) as pool:
            for q_str, q_res in pool.map(_fetch_one, queries_to_prefetch):
                prefetched_searches[q_str] = q_res

    vm_state_cache: dict[str, Any] = {}
    for grp, gname, appid, sorted_exts in resolved_items:
        classification = classify_folder_with_ai(
            game_name=gname,
            game_scope=grp["game_scope"],
            target_path=grp["target_path"],
            appid=appid,
            file_count=len(grp["records"]),
            total_bytes=grp["total_bytes"],
            extensions=sorted_exts,
            sample_files=grp["sample_files"],
            has_blocked_binaries=grp["has_blocked_binaries"],
            force_refresh=force_refresh,
            cfg=cfg,
            base=root,
            vm_name=vm_name,
            run_as_user=run_as_user,
            vm_state_cache=vm_state_cache,
            prefetched_searches=prefetched_searches,
            llm_fn=llm_fn,
            searxng_fn=searxng_fn,
        )
        rec = _finalize_and_log_decision(
            mode=mode,
            cfg=cfg,
            trigger=trigger,
            clone_lv=clone_lv,
            game_scope=grp["game_scope"],
            game_name=gname,
            appid=appid,
            target_path=grp["target_path"],
            file_count=len(grp["records"]),
            total_bytes=grp["total_bytes"],
            sample_files=grp["sample_files"],
            extensions=sorted_exts,
            classification=classification,
            base=root,
            logger=logger,
            has_blocked_binaries=grp["has_blocked_binaries"],
        )
        decisions.append(rec)

        if mode == "on" and rec.get("applied"):
            act = rec.get("action")
            if act in ("merge_and_whitelist", "merge_once") and rec.get("category") == "shared_game_asset":
                merge_approved.extend(grp["safe_paths"])
                if act == "merge_and_whitelist":
                    whitelisted_added.append(grp["target_path"])
            elif act == "add_win_redirect":
                exclude_paths.extend(grp["all_paths"])
                redirects_added.append(grp["target_path"])
            elif act == "ignore":
                exclude_paths.extend(grp["all_paths"])

    return {
        "mode": mode,
        "decisions": decisions,
        "merge_approved_paths": sorted(set(merge_approved)),
        "exclude_from_merge_paths": sorted(set(exclude_paths)),
        "redirects_added": redirects_added,
        "whitelisted_added": whitelisted_added,
    }


def triage_saved_clone_report(
    clone_lv: str,
    *,
    base: Path | str | None = None,
    vm_name: str = nc.DEFAULT_VM_NAME,
    run_as_user: str | None = None,
    llm_fn: Callable[..., dict[str, Any]] | None = None,
    searxng_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run AI triage over an already-saved ``clones/<clone>.changes.json`` (zero disk I/O)."""
    import merge_clone_changes as mcc

    root = state_dir(base)
    cfg = get_config(root)
    if cfg.get("mode", "off") == "off":
        raise AiAdvisorError("AI Mode is OFF. Switch AI Mode to ADVISORY or ON first.")
    report = mcc.load_report(clone_lv, root)
    if not report or not isinstance(report.get("files"), list):
        raise AiAdvisorError(f"No saved clone scan report found for '{clone_lv}'. Run Scan Changes first.")

    result = evaluate_clone_changes(
        report["files"],
        clone_lv=clone_lv,
        trigger="manual_scan_triage",
        base=root,
        vm_name=vm_name,
        run_as_user=run_as_user,
        llm_fn=llm_fn,
        searxng_fn=searxng_fn,
    )
    return {
        "ok": True,
        "clone": clone_lv,
        "mode": result["mode"],
        "decisions_logged": len(result["decisions"]),
        "decisions": result["decisions"],
        "merge_approved_count": len(result["merge_approved_paths"]),
        "redirects_added": result["redirects_added"],
        "whitelisted_added": result["whitelisted_added"],
    }


def triage_payload_file(
    payload_path: Path | str,
    *,
    base: Path | str | None = None,
    delete_payload: bool = False,
    logger: Any = None,
    llm_fn: Callable[..., dict[str, Any]] | None = None,
    searxng_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Evaluate a deferred clone-diff payload JSON file without holding the LVM/updater lock.

    Uses a dedicated ``<state_dir>/.ai_triage.lock`` so overlapping background triage
    jobs serialize cleanly against the local LLM without blocking clone refreshes or
    scheduled game updaters.
    """
    p = Path(payload_path)
    root = state_dir(base)
    root.mkdir(parents=True, exist_ok=True)
    triage_lock_path = root / AI_TRIAGE_LOCK_FILENAME
    lock_fp = open(triage_lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
        raw = _read_json(p)
        if not isinstance(raw, Mapping):
            raise AiAdvisorError(f"AI triage payload {p} is missing or invalid JSON.")
        clone_lv = str(raw.get("clone_lv") or "").strip() or "unknown"
        trigger = str(raw.get("trigger") or "auto_merge").strip() or "auto_merge"
        records = raw.get("records")
        if not isinstance(records, list):
            records = []
        awaiting_scopes = [str(s) for s in (raw.get("awaiting_scopes") or []) if str(s).strip()]
        vm_name = str(raw.get("vm_name") or nc.DEFAULT_VM_NAME)
        run_as_user = str(raw.get("run_as_user") or "").strip() or None
        expected_mode = str(raw.get("expected_mode") or "").strip().lower()
        active_mode = get_ai_mode(root)
        if expected_mode and active_mode != expected_mode:
            if logger and hasattr(logger, "log"):
                logger.log(
                    f"[AI] Skipping deferred {expected_mode.upper()} triage for {clone_lv}: "
                    f"AI mode is now '{active_mode}'."
                )
            return {
                "ok": True,
                "clone": clone_lv,
                "mode": active_mode,
                "skipped": True,
                "decisions_logged": 0,
            }
        res = evaluate_clone_changes(
            records,
            clone_lv=clone_lv,
            trigger=trigger,
            base=root,
            vm_name=vm_name,
            run_as_user=run_as_user,
            logger=logger,
            llm_fn=llm_fn,
            searxng_fn=searxng_fn,
        )
        if awaiting_scopes:
            mark_games_first_play_reviewed(awaiting_scopes, root)
        return {
            "ok": True,
            "clone": clone_lv,
            "mode": res["mode"],
            "decisions_logged": len(res["decisions"]),
            "decisions": res["decisions"],
        }
    finally:
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fp.close()
        if delete_payload:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def spawn_background_advisory_triage(
    changed_records: Sequence[Mapping[str, Any]],
    *,
    clone_lv: str,
    trigger: str = "auto_merge",
    awaiting_scopes: Sequence[str] = (),
    base: Path | str | None = None,
    vm_name: str = nc.DEFAULT_VM_NAME,
    run_as_user: str | None = None,
    log_dir: Path | str | None = None,
    python_bin: str | None = None,
) -> Path | None:
    """
    Persist changed-file metadata and launch a detached ``ai_advisor.py triage-payload``
    worker so ``advisory`` AI classification runs after mounts/locks are released.

    Closes all inherited file descriptors (``stdin/stdout/stderr=DEVNULL``,
    ``close_fds=True``, ``start_new_session=True``) so callers using
    ``subprocess.run(..., capture_output=True)`` return immediately.
    """
    import subprocess

    if not changed_records:
        return None
    root = state_dir(base)
    cdir = cache_dir(root)
    cdir.mkdir(parents=True, exist_ok=True)
    safe_clone = _slugify(clone_lv, max_len=32)
    payload_path = cdir / f"pending-triage-{safe_clone}-{int(_now() * 1000)}-{os.getpid()}.json"
    _atomic_write_json(
        payload_path,
        {
            "version": 1,
            "created_at": _now(),
            "clone_lv": clone_lv,
            "trigger": trigger,
            "expected_mode": "advisory",
            "vm_name": vm_name,
            "run_as_user": run_as_user or "",
            "awaiting_scopes": list(awaiting_scopes),
            "records": [dict(r) for r in changed_records],
        },
        mode=0o600,
    )
    cmd = [
        python_bin or sys.executable,
        str(Path(__file__).resolve()),
        "--state-dir",
        str(root),
        "triage-payload",
        "--payload-file",
        str(payload_path),
        "--delete-payload",
    ]
    if log_dir:
        cmd.extend(["--log-dir", str(log_dir)])
    if run_as_user:
        cmd.extend(["--run-as", str(run_as_user)])
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
    except OSError:
        payload_path.unlink(missing_ok=True)
        raise
    return payload_path


def status_summary(base: Path | str | None = None, *, env_file: Path | None = None) -> dict[str, Any]:
    root = state_dir(base)
    cfg = get_config(root, env_file=env_file)
    stats = decision_stats(root)
    games = get_known_games(root)
    awaiting = sum(1 for g in games.values() if g.get("status") == "awaiting_first_play")
    ludu = ludusavi_cache_status(root)
    return {
        "mode": cfg["mode"],
        "provider": cfg["provider"],
        "model": cfg["model"],
        "llm_url": cfg["llm_url"],
        "searxng_enabled": cfg["searxng_enabled"],
        "searxng_url": cfg["searxng_url"],
        "ludusavi_enabled": cfg["ludusavi_enabled"],
        "ludusavi_cached": ludu["cached"],
        "ludusavi_game_count": ludu["game_count"],
        "min_confidence": cfg["min_confidence"],
        "decisions": stats,
        "known_games_count": len(games),
        "awaiting_first_play_count": awaiting,
    }


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AI Mode configuration, grounding (Ludusavi + SearXNG), and decision engine."
    )
    parser.add_argument("--state-dir", default=None, help="Override NAS_CLONE_STATE_DIR")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Show AI config, grounding status, and decision summary.")

    p_mode = sub.add_parser("set-mode", help="Set AI Mode (off, advisory, on) and optional model.")
    p_mode.add_argument("--mode", choices=VALID_AI_MODES, required=True)
    p_mode.add_argument("--model", default=None)

    p_sync = sub.add_parser("sync-ludusavi", help="Download and index Ludusavi PCGamingWiki manifest.")
    p_sync.add_argument("--url", default=None)

    sub.add_parser("models", help="List available models from configured LLM endpoint.")
    p_pull = sub.add_parser("pull-model", help="Pull/download an Ollama model using 'ollama pull'.")
    p_pull.add_argument("--model", required=True)
    sub.add_parser("test", help="Test LLM, SearXNG, and Ludusavi connectivity.")
    sub.add_parser("warmup", help="Pre-load the configured LLM into RAM and prime its system-prompt KV cache.")

    p_dec = sub.add_parser("decisions", help="List logged AI decisions.")
    p_dec.add_argument("--limit", type=int, default=50)
    p_dec.add_argument("--status", default=None)

    p_reeval = sub.add_parser(
        "reevaluate",
        help="Re-evaluate an existing unapplied AI decision (e.g. timed-out error) in place.",
    )
    p_reeval.add_argument("--id", required=True)

    p_triage = sub.add_parser("triage-report", help="Run AI triage on a saved clone scan report.")
    p_triage.add_argument("--clone", required=True)

    p_payload = sub.add_parser(
        "triage-payload",
        help="Run serialized AI triage from a saved payload JSON (used by detached advisory workers).",
    )
    p_payload.add_argument("--payload-file", required=True)
    p_payload.add_argument("--delete-payload", action="store_true")
    p_payload.add_argument("--log-dir", default=None)
    p_payload.add_argument("--run-as", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    base = Path(args.state_dir) if args.state_dir else None
    try:
        if args.command == "status":
            print(json.dumps({"ok": True, "config": get_config(base), "summary": status_summary(base)}, indent=2))
            return 0
        if args.command == "set-mode":
            updates: dict[str, Any] = {"mode": args.mode}
            if args.model:
                updates["model"] = args.model
            cfg = set_config(updates, base)
            print(json.dumps({"ok": True, "config": cfg}, indent=2))
            return 0
        if args.command == "sync-ludusavi":
            cfg = get_config(base)
            if args.url:
                cfg["ludusavi_url"] = args.url
            print(json.dumps(sync_ludusavi_manifest(cfg, base), indent=2))
            return 0
        if args.command == "models":
            print(json.dumps(list_available_models(base=base), indent=2))
            return 0
        if args.command == "pull-model":
            print(json.dumps(pull_ollama_model(args.model, base=base), indent=2))
            return 0
        if args.command == "test":
            print(json.dumps(test_connections(base=base), indent=2))
            return 0
        if args.command == "warmup":
            res = warmup_llm(base=base)
            print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 1
        if args.command == "decisions":
            print(json.dumps({"ok": True, "decisions": get_decisions(base, status=args.status, limit=args.limit)}, indent=2))
            return 0
        if args.command == "reevaluate":
            print(json.dumps({"ok": True, "decision": reevaluate_decision_by_id(args.id, base=base)}, indent=2))
            return 0
        if args.command == "triage-report":
            print(json.dumps(triage_saved_clone_report(args.clone, base=base), indent=2))
            return 0
        if args.command == "triage-payload":
            run_logger = None
            if args.log_dir:
                run_logger = nc.RunLogger(
                    Path(args.log_dir),
                    owner_user=(args.run_as or nc.resolve_default_run_as()),
                    file_prefix="clone-ai-advisory",
                )
                run_logger.open()
            try:
                res = triage_payload_file(
                    args.payload_file,
                    base=base,
                    delete_payload=bool(args.delete_payload),
                    logger=run_logger,
                )
            finally:
                if run_logger is not None:
                    run_logger.close()
            print(json.dumps(res, indent=2))
            return 0
    except AiAdvisorError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
