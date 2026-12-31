"""Local game folder scanner, CRLF-safe config.ini manager, and predownload state."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Iterable

from .api import KNOWN_GAME_DEFAULTS, SAFE_HOYO_ID_RE, SAFE_HOYO_TAG_RE, RemoteGameCatalogEntry


def _is_within_dir(base_resolved: Path, candidate: Path) -> bool:
    try:
        resolved = candidate.resolve()
    except OSError:
        return False
    return base_resolved in resolved.parents


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(data)
            fp.flush()
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

DEFAULT_AUDIO_LANG = "ja-jp"

# Standard HoYoPlay voice-over codes <-> marker file names (ordered with default ja-jp first)
AUDIO_CODE_TO_MARKER: dict[str, str] = {
    "ja-jp": "Audio_Japanese_pkg_version",
    "en-us": "Audio_English(US)_pkg_version",
    "zh-cn": "Audio_Chinese_pkg_version",
    "ko-kr": "Audio_Korean_pkg_version",
}
AUDIO_CODE_TO_RECORD_LINE: dict[str, str] = {
    "ja-jp": "Japanese",
    "en-us": "English(US)",
    "zh-cn": "Chinese",
    "ko-kr": "Korean",
}
MARKER_TO_AUDIO_CODE: dict[str, str] = {
    v.lower(): k for k, v in AUDIO_CODE_TO_MARKER.items()
}

AUDIO_SUBDIR_HINTS: dict[str, str] = {
    "japanese": "ja-jp",
    "jp": "ja-jp",
    "ja": "ja-jp",
    "ja-jp": "ja-jp",
    "english(us)": "en-us",
    "english": "en-us",
    "en": "en-us",
    "en-us": "en-us",
    "chinese": "zh-cn",
    "chinese(prc)": "zh-cn",
    "cn": "zh-cn",
    "zh": "zh-cn",
    "zh-cn": "zh-cn",
    "korean": "ko-kr",
    "kr": "ko-kr",
    "ko": "ko-kr",
    "ko-kr": "ko-kr",
}


def normalize_audio_lang(raw: str) -> str:
    """Normalize shorthand or display language names (e.g. 'jp' -> 'ja-jp')."""
    cleaned = raw.strip().lower()
    if not cleaned:
        return ""
    return AUDIO_SUBDIR_HINTS.get(cleaned, cleaned)


def normalize_audio_langs(langs: Iterable[str]) -> list[str]:
    """Normalize and deduplicate a list of voiceover language codes."""
    result: set[str] = set()
    for item in langs:
        norm = normalize_audio_lang(str(item))
        if norm:
            result.add(norm)
    return sorted(result)

GAME_META_FILENAME = ".hoyo_nas_meta.json"
CACHE_DIRNAME = ".sophon_cache"
ARMED_MARKER_FILENAME = ".predownload_armed"


@dataclass
class PredownloadState:
    biz: str
    from_version: str
    target_version: str
    branch_package_id: str
    audio_langs: list[str]
    backend: str
    status: str  # "downloading" | "ready"
    cache_dir: Path


@dataclass
class InstalledGame:
    biz: str
    region: str
    game_id: str
    name: str
    install_path: Path
    local_version: str
    audio_langs: list[str] = field(default_factory=list)
    predownload: PredownloadState | None = None


def parse_ini_simple(path: Path) -> dict[str, dict[str, str]]:
    """Parse HoYo config.ini tolerating BOM, CRLF, and duplicate/unsectioned keys."""
    sections: dict[str, dict[str, str]] = {"": {}}
    current = ""
    raw = path.read_bytes().decode("utf-8-sig", errors="replace")
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith((";", "#")):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            current = stripped[1:-1].strip().lower()
            sections.setdefault(current, {})
            continue
        if "=" in stripped:
            k, v = stripped.split("=", 1)
            sections.setdefault(current, {})[k.strip().lower()] = v.strip()
    return sections


def write_or_update_config_ini(
    game_dir: Path,
    game_version: str,
    biz: str,
    cps: str = "mihoyo",
) -> None:
    """Update game_version in config.ini while preserving Windows CRLF and extra keys."""
    game_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = game_dir / "config.ini"
    newline = "\r\n"  # Always prefer CRLF for Windows clients
    if cfg_path.exists():
        raw = cfg_path.read_bytes().decode("utf-8-sig", errors="replace")
        lines = raw.splitlines()
        has_general = any(line.strip().lower() == "[general]" for line in lines)
        target_section = "general" if has_general else ""
        current_section = ""
        replaced = False
        out_lines: list[str] = []
        for line in lines:
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                current_section = stripped[1:-1].strip().lower()
                out_lines.append(line)
                continue
            if (
                current_section == target_section
                and re.match(r"^\s*game_version\s*=", line, flags=re.IGNORECASE)
            ):
                if not replaced:
                    out_lines.append(f"game_version={game_version}")
                    replaced = True
            else:
                out_lines.append(line)
        if not replaced:
            # Insert under [General] or append
            inserted = False
            final_lines: list[str] = []
            for line in out_lines:
                final_lines.append(line)
                if not inserted and line.strip().lower() == "[general]":
                    final_lines.append(f"game_version={game_version}")
                    inserted = True
            if not inserted:
                final_lines.extend(["[General]", f"game_version={game_version}"])
            out_lines = final_lines
        content = newline.join(out_lines) + newline
    else:
        default_cps = KNOWN_GAME_DEFAULTS.get(biz, {}).get("cps", cps)
        content = (
            "[General]\r\n"
            "channel=1\r\n"
            f"cps={default_cps}\r\n"
            f"game_version={game_version}\r\n"
            "sub_channel=0\r\n"
        )

    if not SAFE_HOYO_TAG_RE.fullmatch(str(game_version or "").strip()):
        raise ValueError(f"Invalid game_version for config.ini: {game_version!r}")
    _atomic_write_bytes(cfg_path, content.encode("utf-8"))


def read_game_meta(game_dir: Path) -> dict[str, Any]:
    meta_path = game_dir / GAME_META_FILENAME
    if not meta_path.is_file():
        return {}
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def write_game_meta(
    game_dir: Path,
    entry: RemoteGameCatalogEntry,
    audio_langs: list[str],
    *,
    install_status: str = "installed",
) -> None:
    game_dir.mkdir(parents=True, exist_ok=True)
    normalized_langs = normalize_audio_langs(audio_langs)
    meta_path = game_dir / GAME_META_FILENAME
    payload = {
        "biz": entry.biz,
        "region": entry.region,
        "game_id": entry.game_id,
        "name": entry.name,
        "exe_file_name": entry.exe_file_name,
        "audio_langs": normalized_langs,
        "install_status": install_status,
    }
    _atomic_write_bytes(meta_path, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))

    # Sync Audio_*_pkg_version marker files to match normalized_langs
    selected_set = set(normalized_langs)
    try:
        for child in game_dir.iterdir():
            code = MARKER_TO_AUDIO_CODE.get(child.name.lower())
            if code and code not in selected_set and not child.is_symlink() and child.is_file():
                try:
                    child.unlink()
                except OSError:
                    pass
    except OSError:
        pass
    for lang in normalized_langs:
        marker = AUDIO_CODE_TO_MARKER.get(lang)
        if marker:
            marker_path = game_dir / marker
            if not marker_path.exists() and not marker_path.is_symlink():
                marker_path.touch()

    # Sync HoYoPlay Persistent audio record file (e.g. audio_lang_14 / audio_lang_launcher / audio_lang)
    if normalized_langs and entry.audio_pkg_scan_dir:
        rel_scan = entry.audio_pkg_scan_dir.replace("\\", "/").lstrip("/")
        rel_lower = rel_scan.lower()
        is_persistent_record_file = (
            "persistent/" in rel_lower
            or rel_lower.endswith(".txt")
            or Path(rel_scan).name.lower().startswith("audio_lang")
        )
        if rel_scan and is_persistent_record_file and ".." not in Path(rel_scan).parts:
            rec_path = game_dir / rel_scan
            game_resolved = game_dir.resolve()
            try:
                parent_resolved = rec_path.parent.resolve()
            except OSError:
                parent_resolved = None
            if (
                not rec_path.is_dir()
                and not rec_path.is_symlink()
                and _is_within_dir(game_resolved, rec_path)
                and parent_resolved is not None
                and (parent_resolved == game_resolved or _is_within_dir(game_resolved, rec_path.parent))
            ):
                rec_lines = [AUDIO_CODE_TO_RECORD_LINE.get(lang, lang) for lang in normalized_langs]
                try:
                    _atomic_write_bytes(rec_path, ("\r\n".join(rec_lines) + "\r\n").encode("utf-8"))
                except OSError:
                    pass


def _read_audio_record_file(rec_path: Path, found: set[str]) -> None:
    """Parse language lines (e.g. 'Japanese', 'English(US)') from a Persistent audio record file."""
    try:
        for line in rec_path.read_text(encoding="utf-8-sig", errors="ignore").splitlines():
            cleaned = line.strip().strip("\"',")
            if not cleaned:
                continue
            code = AUDIO_SUBDIR_HINTS.get(cleaned.lower())
            if code:
                found.add(code)
    except OSError:
        pass


def detect_audio_packs(game_dir: Path, catalog_entry: RemoteGameCatalogEntry | None = None) -> list[str]:
    """Detect installed voiceover language packs inside a HoYoverse game directory."""
    if catalog_entry is not None and not catalog_entry.supports_voice_packs:
        return []

    # 1. Explicit NAS metadata file is authoritative when audio_langs is a list (including [])
    meta = read_game_meta(game_dir)
    meta_langs = meta.get("audio_langs")
    if isinstance(meta_langs, list):
        return normalize_audio_langs(
            lang for lang in meta_langs if isinstance(lang, str) and lang.strip()
        )

    found: set[str] = set()

    # 2. Root Audio_*_pkg_version marker files
    try:
        for child in game_dir.iterdir():
            code = MARKER_TO_AUDIO_CODE.get(child.name.lower())
            if code:
                found.add(code)
    except OSError:
        pass

    # 3. Persistent audio record text files (from getGameConfigs audio_pkg_scan_dir + known locations)
    record_file_candidates: list[Path] = []
    scan_dir_candidates: list[Path] = []
    if catalog_entry and catalog_entry.audio_pkg_scan_dir:
        rel_scan = catalog_entry.audio_pkg_scan_dir.replace("\\", "/").lstrip("/")
        if rel_scan and ".." not in Path(rel_scan).parts:
            custom_scan_path = game_dir / rel_scan
            record_file_candidates.append(custom_scan_path)
            scan_dir_candidates.append(custom_scan_path)

    for rel_record in (
        "GenshinImpact_Data/Persistent/audio_lang_14",
        "YuanShen_Data/Persistent/audio_lang_14",
        "GenshinImpact_Data/Persistent/AudioLaucherRecord.txt",
        "YuanShen_Data/Persistent/AudioLaucherRecord.txt",
        "StarRail_Data/Persistent/AudioLaucherRecord.txt",
        "ZenlessZoneZero_Data/Persistent/audio_lang_launcher",
        "ZenlessZoneZero_Data/Persistent/AudioLaucherRecord.txt",
        "PetitPlanet_Data/Persistent/audio_lang",
        "PetitPlanet_Data/Persistent/AudioLaucherRecord.txt",
    ):
        record_file_candidates.append(game_dir / rel_record)

    seen_files: set[Path] = set()
    for rec in record_file_candidates:
        if rec in seen_files:
            continue
        seen_files.add(rec)
        if rec.is_file():
            _read_audio_record_file(rec, found)

    # 4. Audio asset directories (if audio_pkg_scan_dir is a directory or StreamingAssets paths exist)
    scan_dir_candidates.extend(
        [
            game_dir / "GenshinImpact_Data/StreamingAssets/AudioAssets",
            game_dir / "YuanShen_Data/StreamingAssets/AudioAssets",
            game_dir / "StarRail_Data/Persistent/Audio/AudioPackage/Windows",
            game_dir / "StarRail_Data/StreamingAssets/Audio/AudioPackage/Windows",
            game_dir / "ZenlessZoneZero_Data/StreamingAssets/Audio/Windows",
        ]
    )
    for scan_dir in scan_dir_candidates:
        if scan_dir.is_dir():
            try:
                for sub in scan_dir.iterdir():
                    if sub.is_dir():
                        code = AUDIO_SUBDIR_HINTS.get(sub.name.lower())
                        if code:
                            found.add(code)
            except OSError:
                pass

    return sorted(found) if found else [DEFAULT_AUDIO_LANG]


def load_predownload_state(games_root: Path, biz: str) -> PredownloadState | None:
    if not SAFE_HOYO_ID_RE.fullmatch(str(biz or "").strip()):
        return None
    cache_root = games_root / CACHE_DIRNAME
    state_file = cache_root / biz / "predownload_state.json"
    if state_file.is_symlink() or not state_file.is_file():
        return None
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        target_ver = str(raw["target_version"]).strip()
        if not SAFE_HOYO_TAG_RE.fullmatch(target_ver):
            return None
        cache_root_resolved = cache_root.resolve()
        default_cache_dir = cache_root / biz / target_ver
        stored_cache_dir = Path(raw["cache_dir"]) if raw.get("cache_dir") else default_cache_dir
        if (
            stored_cache_dir.exists()
            and not stored_cache_dir.is_symlink()
            and _is_within_dir(cache_root_resolved, stored_cache_dir)
        ):
            cache_dir = stored_cache_dir
        elif default_cache_dir.exists() and not default_cache_dir.is_symlink():
            # Tolerate NAS mount point relocation between predownload and extraction
            cache_dir = default_cache_dir
        else:
            return None
        return PredownloadState(
            biz=biz,
            from_version=str(raw.get("from_version") or ""),
            target_version=target_ver,
            branch_package_id=str(raw.get("branch_package_id") or ""),
            audio_langs=[str(x).strip().lower() for x in (raw.get("audio_langs") or []) if str(x).strip()],
            backend=str(raw.get("backend") or ""),
            status=str(raw.get("status") or ""),
            cache_dir=cache_dir,
        )
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None


def save_predownload_state(games_root: Path, state: PredownloadState) -> None:
    if not SAFE_HOYO_ID_RE.fullmatch(str(state.biz or "").strip()):
        raise ValueError(f"Invalid biz identifier for predownload state: {state.biz!r}")
    biz_cache = games_root / CACHE_DIRNAME / state.biz
    biz_cache.mkdir(parents=True, exist_ok=True)
    state_file = biz_cache / "predownload_state.json"
    payload = {
        "biz": state.biz,
        "from_version": state.from_version,
        "target_version": state.target_version,
        "branch_package_id": state.branch_package_id,
        "audio_langs": sorted({x.strip().lower() for x in state.audio_langs if x.strip()}),
        "backend": state.backend,
        "status": state.status,
        "cache_dir": str(state.cache_dir),
    }
    _atomic_write_bytes(state_file, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))
    refresh_armed_marker(games_root)


def clear_predownload_state(games_root: Path, biz: str) -> None:
    import shutil

    cleaned_biz = str(biz or "").strip()
    if not SAFE_HOYO_ID_RE.fullmatch(cleaned_biz):
        return
    cache_root = games_root / CACHE_DIRNAME
    biz_cache = cache_root / cleaned_biz
    if biz_cache.exists() and not biz_cache.is_symlink():
        if _is_within_dir(cache_root.resolve(), biz_cache):
            shutil.rmtree(biz_cache, ignore_errors=True)
    refresh_armed_marker(games_root)


def refresh_armed_marker(games_root: Path) -> None:
    """Maintain .sophon_cache/.predownload_armed so 2-minute cron watchers fast-exit when idle."""
    cache_root = games_root / CACHE_DIRNAME
    armed_path = cache_root / ARMED_MARKER_FILENAME
    ready_biz: list[str] = []
    if cache_root.is_dir():
        for child in cache_root.iterdir():
            if child.is_dir():
                st = load_predownload_state(games_root, child.name)
                if st and st.status == "ready":
                    ready_biz.append(f"{st.biz}:{st.target_version}")

    if ready_biz:
        cache_root.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_root / f"{ARMED_MARKER_FILENAME}.tmp"
        try:
            tmp_path.write_text("\n".join(sorted(ready_biz)) + "\n", encoding="utf-8")
            os.replace(tmp_path, armed_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
    elif armed_path.exists():
        try:
            armed_path.unlink()
        except OSError:
            pass


def _candidate_game_dirs(games_root: Path) -> list[Path]:
    """Return candidate game installation directories up to 2 levels deep (e.g. HoYoPlay/games/*)."""
    candidates: list[Path] = []
    if not games_root.is_dir():
        return candidates

    # Check if games_root itself is a single game folder
    if (games_root / "config.ini").is_file() or (games_root / GAME_META_FILENAME).is_file():
        candidates.append(games_root)

    try:
        level1 = sorted(p for p in games_root.iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError:
        return candidates

    for d1 in level1:
        if d1.name.endswith((".staging", ".old")):
            continue
        if (d1 / "config.ini").is_file() or (d1 / GAME_META_FILENAME).is_file():
            candidates.append(d1)
        # Also inspect HoYoPlay/games/<GameDir>
        if d1.name.lower() == "games" or not (d1 / "config.ini").is_file():
            try:
                for d2 in sorted(p for p in d1.iterdir() if p.is_dir() and not p.name.startswith(".")):
                    if d2.name.endswith((".staging", ".old")):
                        continue
                    if (d2 / "config.ini").is_file() or (d2 / GAME_META_FILENAME).is_file():
                        candidates.append(d2)
            except OSError:
                pass

    # Deduplicate while preserving order
    seen: set[Path] = set()
    unique: list[Path] = []
    for c in candidates:
        resolved = c.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(c)
    return unique


def _has_exe_file(game_dir: Path, exe_file_name: str) -> bool:
    """Check for exe_file_name inside game_dir, tolerating case variations on Linux."""
    rel_exe = exe_file_name.replace("\\", "/").lstrip("/")
    if not rel_exe:
        return False
    if (game_dir / rel_exe).is_file():
        return True
    if "/" not in rel_exe:
        target_lower = rel_exe.lower()
        try:
            for child in game_dir.iterdir():
                if child.name.lower() == target_lower and child.is_file():
                    return True
        except OSError:
            pass
    return False


def _match_dir_to_catalog(
    game_dir: Path,
    ini_sections: dict[str, dict[str, str]],
    meta: dict[str, Any],
    catalog: list[RemoteGameCatalogEntry],
) -> RemoteGameCatalogEntry | None:
    by_biz = {c.biz.lower(): c for c in catalog}
    by_id = {c.game_id: c for c in catalog}
    catalog_regions = {c.region.upper() for c in catalog if c.region}

    # 1. Explicit metadata match — never fall through to .exe/folder heuristics
    #    if explicit identity/region is present but absent from the active catalog
    #    (e.g. a CNREL game scanned under --regions OSREL).
    meta_region = str(meta.get("region") or "").strip().upper()
    if meta_region and meta_region not in catalog_regions:
        return None

    meta_biz = str(meta.get("biz") or "").strip().lower()
    if meta_biz:
        return by_biz.get(meta_biz)

    meta_game_id = str(meta.get("game_id") or "").strip()
    if meta_game_id:
        return by_id.get(meta_game_id)

    general = ini_sections.get("general") or ini_sections.get("") or {}
    ini_biz = (general.get("game_biz") or general.get("biz") or "").strip().lower()
    if ini_biz:
        return by_biz.get(ini_biz)

    # Region hints from config.ini cps/channel (only restrict on unambiguous markers)
    cps = general.get("cps", "").lower()
    channel = general.get("channel", "").strip()
    cn_hint = "bilibili" in cps or channel == "14"
    os_hint = any(tok in cps for tok in ("hoyoverse", "cognosphere", "epicgames"))

    def _passes_region_hint(entry: RemoteGameCatalogEntry) -> bool:
        if cn_hint:
            return entry.region.upper() == "CNREL" or "cn" in entry.biz.lower()
        if os_hint:
            return entry.region.upper() == "OSREL"
        return True

    # 2. Match by executable filename inside game_dir
    exe_matches: list[RemoteGameCatalogEntry] = []
    for entry in catalog:
        if entry.exe_file_name and _has_exe_file(game_dir, entry.exe_file_name) and _passes_region_hint(entry):
            exe_matches.append(entry)

    folder_lower = game_dir.name.lower()
    if len(exe_matches) == 1:
        return exe_matches[0]
    if len(exe_matches) > 1:
        # Disambiguate CN vs Global when both share the same .exe (e.g. StarRail.exe / ZZZ)
        # First check exact default folder name match (e.g. "Star Rail Game" vs "Star Rail Games")
        dir_matches = [m for m in exe_matches if m.default_install_dir.lower() == folder_lower]
        if len(dir_matches) == 1:
            return dir_matches[0]
        # Ambiguous CN/Global entries sharing the same exe and folder: never guess
        # OSREL blindly; leaving it unmatched is safer than patching with the wrong region.
        return None

    # 3. Match by folder name == default_install_dir
    for entry in catalog:
        if entry.default_install_dir.lower() == folder_lower and _passes_region_hint(entry):
            return entry

    return None


def scan_installed_games(
    games_root: Path,
    catalog: list[RemoteGameCatalogEntry],
) -> dict[str, InstalledGame]:
    """Scan games_root and map installed HoYoverse games keyed by biz."""
    installed: dict[str, InstalledGame] = {}
    has_meta_match: dict[str, bool] = {}
    for cand in _candidate_game_dirs(games_root):
        cfg_path = cand / "config.ini"
        try:
            ini_data = parse_ini_simple(cfg_path) if cfg_path.is_file() else {}
        except OSError:
            ini_data = {}
        meta = read_game_meta(cand)

        matched = _match_dir_to_catalog(cand, ini_data, meta, catalog)
        if not matched:
            continue

        meta_status = str(meta.get("install_status") or "").strip().lower()
        if meta_status in ("incomplete", "installing"):
            continue

        general = ini_data.get("general") or ini_data.get("") or {}
        local_ver = general.get("game_version") or str(meta.get("game_version") or "")
        if not local_ver:
            continue

        # Prefer explicit metadata-backed matches over heuristic matches if duplicates exist
        meta_biz = str(meta.get("biz") or "").strip().lower()
        meta_game_id = str(meta.get("game_id") or "").strip()
        ini_biz = (general.get("game_biz") or general.get("biz") or "").strip().lower()
        explicit = (
            (bool(meta_biz) and meta_biz == matched.biz.lower())
            or (bool(meta_game_id) and meta_game_id == matched.game_id)
            or (bool(ini_biz) and ini_biz == matched.biz.lower())
        )
        if matched.biz in installed and has_meta_match.get(matched.biz) and not explicit:
            continue

        # Ensure launcher-level HoYoPlay config.ini (which has no game_version) is ignored above
        langs = detect_audio_packs(cand, matched)
        pre_state = load_predownload_state(games_root, matched.biz)

        installed[matched.biz] = InstalledGame(
            biz=matched.biz,
            region=matched.region,
            game_id=matched.game_id,
            name=matched.name,
            install_path=cand,
            local_version=local_ver,
            audio_langs=langs,
            predownload=pre_state,
        )
        has_meta_match[matched.biz] = explicit

    return installed


def write_incomplete_game_meta(
    game_dir: Path,
    entry: RemoteGameCatalogEntry,
    audio_langs: list[str],
    *,
    target_version: str = "",
) -> None:
    """Persist an in-progress/incomplete metadata marker before downloading files."""
    game_dir.mkdir(parents=True, exist_ok=True)
    normalized_langs = normalize_audio_langs(audio_langs)
    meta_path = game_dir / GAME_META_FILENAME
    payload: dict[str, Any] = {
        "biz": entry.biz,
        "region": entry.region,
        "game_id": entry.game_id,
        "name": entry.name,
        "exe_file_name": entry.exe_file_name,
        "audio_langs": normalized_langs,
        "install_status": "incomplete",
    }
    if target_version:
        payload["target_version"] = target_version
    tmp_path = game_dir / f"{GAME_META_FILENAME}.tmp"
    try:
        tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, meta_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def find_incomplete_game_dirs(games_root: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Return [(dir_path, meta)] for HoYo directories marked incomplete or missing config version."""
    found: list[tuple[Path, dict[str, Any]]] = []
    for cand in _candidate_game_dirs(games_root):
        meta = read_game_meta(cand)
        if not meta:
            continue
        status = str(meta.get("install_status") or "").strip().lower()
        cfg_path = cand / "config.ini"
        try:
            ini_data = parse_ini_simple(cfg_path) if cfg_path.is_file() else {}
        except OSError:
            ini_data = {}
        general = ini_data.get("general") or ini_data.get("") or {}
        local_ver = general.get("game_version") or str(meta.get("game_version") or "")
        if status in ("incomplete", "installing") or not local_ver:
            found.append((cand, meta))
    return found


def directory_size_bytes(path: Path) -> int:
    """
    Compute recursive byte size of a directory using `os.scandir` + cached
    `DirEntry.stat(follow_symlinks=False)` to avoid duplicate `lstat`/`stat`
    syscalls per file on NTFS over HDDs.
    """
    if not path.exists():
        return 0
    total = 0
    stack = [str(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total
