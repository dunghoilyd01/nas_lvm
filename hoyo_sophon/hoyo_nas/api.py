"""HoYoPlay (HYP) & Sophon Chunk/Patch HTTP API client (stdlib only)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import gzip
import http.client
import json
import re
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import zlib

USER_AGENT = "HYPContainer/1.3.4.182"
VOICE_LANG_FIELD_RE = re.compile(r"^[a-z]{2,3}-[a-z]{2,4}$")
SAFE_HOYO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SAFE_HOYO_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_HTTP_RAW_BYTES = 16 * 1024 * 1024
MAX_HTTP_DECOMPRESSED_BYTES = 64 * 1024 * 1024


def _decompress_gzip_bounded(raw_bytes: bytes, max_bytes: int = MAX_HTTP_DECOMPRESSED_BYTES) -> bytes:
    decomp = zlib.decompressobj(zlib.MAX_WBITS | 16)
    out = decomp.decompress(raw_bytes, max_bytes + 1)
    if len(out) > max_bytes or decomp.unconsumed_tail:
        raise HoyoApiError(f"API response exceeded maximum decompressed size ({max_bytes} bytes)")
    tail = decomp.flush(max_bytes - len(out) + 1)
    if len(out) + len(tail) > max_bytes:
        raise HoyoApiError(f"API response exceeded maximum decompressed size ({max_bytes} bytes)")
    return out + tail


_NTFS_ILLEGAL_DIR_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')


def sanitize_install_dir_name(raw_dir: str, fallback: str) -> str:
    """Ensure a catalog-supplied installation directory name is a safe single relative folder name."""
    candidate = str(raw_dir or "").strip()
    if (
        not candidate
        or candidate.startswith(".")
        or candidate.endswith(".")
        or _NTFS_ILLEGAL_DIR_RE.search(candidate)
    ):
        cleaned_fb = _NTFS_ILLEGAL_DIR_RE.sub("_", str(fallback or "HoYoGame")).strip(". ")
        return cleaned_fb or "HoYoGame"
    return candidate


@dataclass(frozen=True)
class RegionEndpoint:
    code: str          # "OSREL" or "CNREL"
    label: str         # "Global" or "China"
    launcher_id: str
    hyp_base: str
    sophon_base: str


REGIONS: dict[str, RegionEndpoint] = {
    "OSREL": RegionEndpoint(
        code="OSREL",
        label="Global",
        launcher_id="VYTpXlbWo8",
        hyp_base="https://sg-hyp-api.hoyoverse.com/hyp/hyp-connect/api",
        sophon_base="https://sg-downloader-api.hoyoverse.com/downloader/sophon_chunk/api",
    ),
    "CNREL": RegionEndpoint(
        code="CNREL",
        label="China",
        launcher_id="jGHBHlcOq1",
        hyp_base="https://hyp-api.mihoyo.com/hyp/hyp-connect/api",
        sophon_base="https://downloader-api.mihoyo.com/downloader/sophon_chunk/api",
    ),
}

# Mapping from biz prefix to short gameId used by tools like SophonDownloader
BIZ_TO_SHORT_ID: dict[str, str] = {
    "hk4e": "hk4e",
    "hkrpg": "hkrpg",
    "nap": "nap",
    "bh3": "bh3",
    "hyg": "hyg",
}

# Well-known fallback metadata if getGameConfigs omits fields
KNOWN_GAME_DEFAULTS: dict[str, dict[str, str]] = {
    "hyg_global": {
        "exe": "PetitPlanet.exe",
        "dir": "Petit Planet Game",
        "cps": "mihoyo",
    },
    "hyg_cn": {
        "exe": "PetitPlanet.exe",
        "dir": "Petit Planet Game",
        "cps": "mihoyo",
    },
    "hk4e_global": {
        "exe": "GenshinImpact.exe",
        "dir": "Genshin Impact game",
        "cps": "mihoyo",
    },
    "hk4e_cn": {
        "exe": "YuanShen.exe",
        "dir": "Genshin Impact Game",
        "cps": "mihoyo",
    },
    "hkrpg_global": {
        "exe": "StarRail.exe",
        "dir": "Star Rail Games",
        "cps": "mihoyo",
    },
    "hkrpg_cn": {
        "exe": "StarRail.exe",
        "dir": "Star Rail Game",
        "cps": "mihoyo",
    },
    "nap_global": {
        "exe": "ZenlessZoneZero.exe",
        "dir": "ZenlessZoneZero Game",
        "cps": "mihoyo",
    },
    "nap_cn": {
        "exe": "ZenlessZoneZero.exe",
        "dir": "ZenlessZoneZero Game",
        "cps": "mihoyo",
    },
    "bh3_global": {
        "exe": "BH3.exe",
        "dir": "Honkai Impact 3rd game",
        "cps": "mihoyo",
    },
    "bh3_cn": {
        "exe": "BH3.exe",
        "dir": "BH3",
        "cps": "mihoyo",
    },
}


@dataclass
class BranchInfo:
    branch: str
    package_id: str
    password: str
    tag: str
    diff_tags: list[str] = field(default_factory=list)


@dataclass
class SophonCategoryManifest:
    category_id: str
    category_name: str
    matching_field: str  # "game", "en-us", "ja-jp", "zh-cn", "ko-kr", etc.
    manifest_id: str
    manifest_checksum: str
    manifest_url_prefix: str
    chunk_url_prefix: str
    compressed_size: int
    uncompressed_size: int


@dataclass
class RemoteGameCatalogEntry:
    region: str  # "OSREL" or "CNREL"
    game_id: str
    biz: str
    name: str
    exe_file_name: str
    default_install_dir: str
    audio_pkg_scan_dir: str
    main_branch: BranchInfo | None = None
    pre_download_branch: BranchInfo | None = None

    @property
    def short_id(self) -> str:
        prefix = self.biz.split("_", 1)[0]
        return BIZ_TO_SHORT_ID.get(prefix, self.game_id)

    @property
    def supports_voice_packs(self) -> bool:
        """Return False for titles like Honkai Impact 3rd (bh3) that bundle audio inside core/asb."""
        return not self.biz.lower().startswith("bh3")


def is_voice_pack_field(matching_field: str) -> bool:
    """Return True for base voice-over locale fields (e.g. 'ja-jp', 'en-us', 'zh-cn', 'ko-kr')."""
    cleaned = matching_field.strip().lower()
    return bool(VOICE_LANG_FIELD_RE.match(cleaned))


def is_core_package_field(matching_field: str) -> bool:
    """Return True for core non-voice, non-quest Sophon categories (e.g. 'game', 'asb')."""
    cleaned = matching_field.strip().lower()
    if not cleaned or is_voice_pack_field(cleaned):
        return False
    # Exclude ZZZ modular numeric quest packs ('10108') and quest voice packs ('ja-jp-10100')
    if cleaned.isdigit() or "-" in cleaned:
        return False
    return True


def default_core_packages(biz: str) -> list[str]:
    """Fallback core package list when Sophon getBuild manifests are not queried."""
    if biz.strip().lower().startswith("bh3"):
        return ["game", "asb"]
    return ["game"]


def classify_sophon_manifests(
    manifests: list[SophonCategoryManifest],
    biz: str = "",
) -> tuple[list[str], list[str]]:
    """Split Sophon getBuild manifests into (core_packages, voice_packages)."""
    if not manifests:
        core = default_core_packages(biz)
        voices = [] if biz.strip().lower().startswith("bh3") else ["ja-jp", "en-us", "zh-cn", "ko-kr"]
        return core, voices

    core_seen: list[str] = []
    voice_seen: list[str] = []
    for m in manifests:
        mf = m.matching_field.strip().lower()
        if not mf:
            continue
        if is_voice_pack_field(mf):
            if mf not in voice_seen:
                voice_seen.append(mf)
        elif is_core_package_field(mf):
            if mf not in core_seen:
                core_seen.append(mf)

    # Ensure 'game' is ordered first among core packages (e.g. ['game', 'asb'])
    core_ordered = sorted(core_seen, key=lambda x: (0 if x == "game" else 1, x))
    if not core_ordered:
        core_ordered = default_core_packages(biz)
    return core_ordered, voice_seen


class HoyoApiError(RuntimeError):
    """Raised when HoYoPlay or Sophon API returns an HTTP or retcode error."""


class HoyoApiClient:
    """HTTP client for HoYoPlay catalog, branch, and Sophon manifest endpoints."""

    def __init__(self, timeout: float = 20.0, retries: int = 3) -> None:
        self.timeout = timeout
        self.retries = max(1, retries)
        self._build_cache: dict[tuple[str, str, str], list[SophonCategoryManifest]] = {}

    def _request_json(
        self,
        url: str,
        method: str = "GET",
        body: bytes | None = None,
    ) -> dict[str, Any]:
        last_err: Exception | None = None
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        }
        if method == "POST":
            headers["Content-Type"] = "application/json"
            if body is None:
                body = b""

        for attempt in range(1, self.retries + 1):
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    try:
                        raw_bytes = resp.read(MAX_HTTP_RAW_BYTES + 1)
                    except TypeError:
                        raw_bytes = resp.read()
                    if len(raw_bytes) > MAX_HTTP_RAW_BYTES:
                        raise HoyoApiError(
                            f"API response exceeded maximum size ({MAX_HTTP_RAW_BYTES} bytes) ({url})"
                        )
                    resp_headers = getattr(resp, "headers", None)
                    enc = str(
                        resp_headers.get("Content-Encoding", "")
                        if resp_headers
                        else ""
                    ).lower()
                    if enc == "gzip" or raw_bytes[:2] == b"\x1f\x8b":
                        raw_bytes = _decompress_gzip_bounded(raw_bytes)
                    raw = raw_bytes.decode("utf-8", errors="replace")
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    raise HoyoApiError(f"API error: unexpected JSON response type ({url})")
                if payload.get("retcode", -1) != 0:
                    raise HoyoApiError(
                        f"API error {payload.get('retcode')}: {payload.get('message')} ({url})"
                    )
                data = payload.get("data")
                return data if isinstance(data, dict) else {}
            except HoyoApiError:
                raise
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                TimeoutError,
                OSError,
                EOFError,
                zlib.error,
                json.JSONDecodeError,
            ) as exc:
                last_err = exc
                if attempt < self.retries:
                    time.sleep(min(2.0, 0.5 * attempt))
        raise HoyoApiError(f"Failed requesting {url}: {last_err}") from last_err

    @staticmethod
    def _parse_branch(raw: dict[str, Any] | None, fallback_branch: str) -> BranchInfo | None:
        if not isinstance(raw, dict) or not raw.get("tag"):
            return None
        tag = str(raw["tag"]).strip()
        if not SAFE_HOYO_TAG_RE.fullmatch(tag):
            return None
        raw_diff_tags = raw.get("diff_tags")
        diff_tags: list[str] = []
        if isinstance(raw_diff_tags, list):
            for t in raw_diff_tags:
                if t is None:
                    continue
                t_str = str(t).strip()
                if t_str and SAFE_HOYO_TAG_RE.fullmatch(t_str):
                    diff_tags.append(t_str)
        return BranchInfo(
            branch=str(raw.get("branch") or fallback_branch),
            package_id=str(raw.get("package_id") or ""),
            password=str(raw.get("password") or ""),
            tag=tag,
            diff_tags=diff_tags,
        )

    def fetch_catalog(
        self,
        regions: list[str] | None = None,
        language: str = "en-us",
    ) -> list[RemoteGameCatalogEntry]:
        """Fetch all HoYoPlay games, launch configs, and live/predownload branches."""
        raw_regions = regions if regions is not None else ["OSREL"]
        target_regions = list(
            dict.fromkeys(
                str(r).strip().upper()
                for r in raw_regions
                if r is not None and str(r).strip()
            )
        )
        if not target_regions:
            target_regions = ["OSREL"]
        entries: list[RemoteGameCatalogEntry] = []
        seen_biz: set[str] = set()

        for reg_code in target_regions:
            endpoint = REGIONS.get(reg_code.upper())
            if not endpoint:
                raise ValueError(
                    f"Unknown HoYoPlay region '{reg_code}'. Valid regions: {', '.join(REGIONS)}"
                )

            q = urllib.parse.urlencode(
                {"launcher_id": endpoint.launcher_id, "language": language}
            )
            with ThreadPoolExecutor(max_workers=3) as pool:
                fut_games = pool.submit(self._request_json, f"{endpoint.hyp_base}/getGames?{q}")
                fut_branches = pool.submit(
                    self._request_json, f"{endpoint.hyp_base}/getGameBranches?{q}"
                )
                fut_configs = pool.submit(
                    self._request_json, f"{endpoint.hyp_base}/getGameConfigs?{q}"
                )
                games_data = fut_games.result()
                branches_data = fut_branches.result()
                configs_by_id: dict[str, dict[str, Any]] = {}
                try:
                    cfg_data = fut_configs.result()
                    for cfg in cfg_data.get("launch_configs") or []:
                        if not isinstance(cfg, dict):
                            continue
                        game_obj = cfg.get("game") if isinstance(cfg.get("game"), dict) else {}
                        gid = str(game_obj.get("id") or cfg.get("game_id") or "")
                        if gid:
                            configs_by_id[gid] = cfg
                except HoyoApiError:
                    pass

            branches_by_id: dict[str, dict[str, Any]] = {}
            for b in branches_data.get("game_branches") or []:
                if not isinstance(b, dict):
                    continue
                game_obj = b.get("game") if isinstance(b.get("game"), dict) else {}
                gid = str(game_obj.get("id") or b.get("game_id") or "")
                if gid:
                    branches_by_id[gid] = b

            for g in games_data.get("games") or []:
                if not isinstance(g, dict):
                    continue
                gid = str(g.get("id") or "").strip()
                biz = str(g.get("biz") or "").strip()
                if not gid or not biz:
                    continue
                if not SAFE_HOYO_ID_RE.fullmatch(gid) or not SAFE_HOYO_ID_RE.fullmatch(biz):
                    continue

                biz_key = biz.lower()
                if biz_key in seen_biz:
                    continue

                display_raw = g.get("display")
                display = display_raw if isinstance(display_raw, dict) else {}
                name = str(display.get("name") or g.get("name") or biz)

                cfg_raw = configs_by_id.get(gid)
                cfg = cfg_raw if isinstance(cfg_raw, dict) else {}
                defaults = KNOWN_GAME_DEFAULTS.get(biz) or {}

                exe_name = str(cfg.get("exe_file_name") or defaults.get("exe") or "")
                raw_default_dir = str(
                    cfg.get("installation_dir")
                    or defaults.get("dir")
                    or f"{name} Game"
                )
                default_dir = sanitize_install_dir_name(raw_default_dir, f"{biz}_game")
                audio_scan_dir = str(cfg.get("audio_pkg_scan_dir") or "")

                b_raw_val = branches_by_id.get(gid)
                b_raw = b_raw_val if isinstance(b_raw_val, dict) else {}
                main_b = self._parse_branch(b_raw.get("main"), "main")
                pre_b = self._parse_branch(b_raw.get("pre_download"), "predownload")

                # Only include games actually distributed via Sophon branches
                if main_b is None:
                    continue

                seen_biz.add(biz_key)
                entries.append(
                    RemoteGameCatalogEntry(
                        region=endpoint.code,
                        game_id=gid,
                        biz=biz,
                        name=name,
                        exe_file_name=exe_name,
                        default_install_dir=default_dir,
                        audio_pkg_scan_dir=audio_scan_dir,
                        main_branch=main_b,
                        pre_download_branch=pre_b,
                    )
                )

        return entries

    def fetch_sophon_build(
        self,
        region: str,
        branch_info: BranchInfo,
    ) -> list[SophonCategoryManifest]:
        """Query Sophon getBuild for exact category manifests and byte sizes."""
        endpoint = REGIONS.get(region.upper())
        if not endpoint:
            raise ValueError(f"Unknown HoYoPlay region '{region}'. Valid regions: {', '.join(REGIONS)}")
        q = urllib.parse.urlencode(
            {
                "branch": branch_info.branch,
                "package_id": branch_info.package_id,
                "password": branch_info.password,
            }
        )
        data = self._request_json(f"{endpoint.sophon_base}/getBuild?{q}", method="GET")
        return self._parse_manifests(data)

    def fetch_sophon_patch_build(
        self,
        region: str,
        branch_info: BranchInfo,
    ) -> dict[str, Any]:
        """Query Sophon getPatchBuild (POST) for incremental patch metadata."""
        endpoint = REGIONS.get(region.upper())
        if not endpoint:
            raise ValueError(f"Unknown HoYoPlay region '{region}'. Valid regions: {', '.join(REGIONS)}")
        q = urllib.parse.urlencode(
            {
                "branch": branch_info.branch,
                "package_id": branch_info.package_id,
                "password": branch_info.password,
            }
        )
        return self._request_json(f"{endpoint.sophon_base}/getPatchBuild?{q}", method="POST")

    @staticmethod
    def _parse_manifests(data: dict[str, Any]) -> list[SophonCategoryManifest]:
        if not isinstance(data, dict):
            return []
        manifests_raw = data.get("manifests")
        if not isinstance(manifests_raw, list):
            return []

        def _safe_nonneg_int(val: Any, field_name: str) -> int:
            if val is None or val == "":
                return 0
            try:
                return max(0, int(val))
            except (TypeError, ValueError) as exc:
                raise HoyoApiError(
                    f"Invalid integer for Sophon manifest '{field_name}': {val!r}"
                ) from exc

        result: list[SophonCategoryManifest] = []
        for m in manifests_raw:
            if not isinstance(m, dict):
                continue
            manifest_obj = m.get("manifest") if isinstance(m.get("manifest"), dict) else {}
            manifest_dl = (
                m.get("manifest_download") if isinstance(m.get("manifest_download"), dict) else {}
            )
            chunk_dl = m.get("chunk_download") if isinstance(m.get("chunk_download"), dict) else {}
            stats = m.get("stats") if isinstance(m.get("stats"), dict) else {}
            result.append(
                SophonCategoryManifest(
                    category_id=str(m.get("category_id") or ""),
                    category_name=str(m.get("category_name") or ""),
                    matching_field=str(m.get("matching_field") or ""),
                    manifest_id=str(manifest_obj.get("id") or ""),
                    manifest_checksum=str(manifest_obj.get("checksum") or ""),
                    manifest_url_prefix=str(manifest_dl.get("url_prefix") or ""),
                    chunk_url_prefix=str(chunk_dl.get("url_prefix") or ""),
                    compressed_size=_safe_nonneg_int(stats.get("compressed_size"), "compressed_size"),
                    uncompressed_size=_safe_nonneg_int(
                        stats.get("uncompressed_size"), "uncompressed_size"
                    ),
                )
            )
        return result


def format_bytes(num_bytes: int | float) -> str:
    """Human-readable binary size string (e.g. 74.2 GiB)."""
    val = float(max(0, num_bytes))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if val < 1024.0 or unit == "TiB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} TiB"
