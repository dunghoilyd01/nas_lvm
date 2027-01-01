"""Anime Games Launcher game catalog (registry + manifest client)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import time
from typing import Any
import urllib.error
import urllib.request

DEFAULT_AGL_REGISTRY_URL = (
    "https://raw.githubusercontent.com/an-anime-team/game-integrations/"
    "refs/heads/master/games/registry.json"
)
DEFAULT_AGL_REGISTRY_ENV = "AGL_REGISTRY_URL"
MAX_JSON_BYTES = 4 * 1024 * 1024
USER_AGENT = "nas-game-updater-agl/1.0"

_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

# HoYoPlay titles are intentionally owned by the existing hoyo_sophon updater.
# The AGL catalog still lists them, but installs are redirected to the HoYo tab.
HOYO_GAMES: dict[str, dict[str, Any]] = {
    "genshin-impact": {
        "game_name": "genshin_impact",
        "title": "Genshin Impact",
        "biz": {"OSREL": "hk4e_global", "CNREL": "hk4e_cn"},
    },
    "honkai-star-rail": {
        "game_name": "honkai_star_rail",
        "title": "Honkai: Star Rail",
        "biz": {"OSREL": "hkrpg_global", "CNREL": "hkrpg_cn"},
    },
    "zenless-zone-zero": {
        "game_name": "zenless_zone_zero",
        "title": "Zenless Zone Zero",
        "biz": {"OSREL": "nap_global", "CNREL": "nap_cn"},
    },
    "petit-planet": {
        "game_name": "petit_planet",
        "title": "Petit Planet",
        "biz": {"OSREL": "hyg_global", "CNREL": "hyg_cn"},
    },
    "hi3": {
        "game_name": "honkai_impact_3rd",
        "title": "Honkai Impact 3rd",
        "biz": {
            "OSREL": "bh3_global",
            "CNREL": "bh3_cn",
        },
    },
}

_HOYO_BY_GAME_NAME = {
    str(meta["game_name"]).lower(): slug for slug, meta in HOYO_GAMES.items()
}

# Known editions for current integrations. Unknown/future games simply default
# to the integration's own default edition, or can be inspected via runner.
KNOWN_EDITIONS: dict[str, list[str]] = {
    "genshin-impact": ["global", "china"],
    "honkai-star-rail": ["global", "china"],
    "zenless-zone-zero": ["global", "china"],
    "petit-planet": ["global", "china"],
    "arknights": ["global", "japan", "korea"],
    "factorio": ["standard", "space_age"],
}

_KNOWN_GAME_TITLES: dict[str, str] = {
    "silver-palace": "Silver Palace",
    "arknights": "Arknights",
    "nikke": "GODDESS OF VICTORY: NIKKE",
    "votv": "Voices of the Void",
    "mindustry": "Mindustry",
    "factorio": "Factorio",
}


class AglCatalogError(RuntimeError):
    """Raised when the AGL registry or a game manifest cannot be loaded."""


def _resolve_registry_url(registry_url: str | None = None) -> str:
    if registry_url:
        return registry_url.strip()
    return os.environ.get(DEFAULT_AGL_REGISTRY_ENV, "").strip() or DEFAULT_AGL_REGISTRY_URL


def _is_http_url(value: str) -> bool:
    lower = value.strip().lower()
    return lower.startswith("https://") or lower.startswith("http://")


def _fetch_json(url: str, timeout: float = 20.0) -> Any:
    if not _is_http_url(url):
        raise AglCatalogError(f"Only http(s) URLs are supported for AGL catalog resources: {url!r}")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            if status < 200 or status >= 300:
                raise AglCatalogError(f"HTTP {status} while fetching {url}")
            raw = resp.read(MAX_JSON_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AglCatalogError(f"Failed to fetch {url}: {exc}") from exc
    if len(raw) > MAX_JSON_BYTES:
        raise AglCatalogError(f"Response too large while fetching {url}")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AglCatalogError(f"Invalid JSON from {url}: {exc}") from exc


def localize(value: Any, lang: str = "en") -> str:
    """Return a plain string from AGL LocalizableString-shaped values."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if lang in value and isinstance(value[lang], str):
            return value[lang]
        for key in (lang.split("-")[0], "en"):
            by_lang = value.get(key)
            if isinstance(by_lang, str):
                return by_lang
        for candidate in value.values():
            if isinstance(candidate, str) and candidate.strip():
                return candidate
        return ""
    return str(value)


def is_hoyo_game(game_slug: str, game_name: str | None = None) -> bool:
    slug_key = str(game_slug or "").strip().lower()
    if slug_key in HOYO_GAMES:
        return True
    if game_name and str(game_name).strip().lower() in _HOYO_BY_GAME_NAME:
        return True
    return False


def _hoyo_meta_for(game_slug: str, game_name: str | None) -> dict[str, Any] | None:
    slug_key = str(game_slug or "").strip().lower()
    if slug_key in HOYO_GAMES:
        return HOYO_GAMES[slug_key]
    if game_name:
        mapped_slug = _HOYO_BY_GAME_NAME.get(str(game_name).strip().lower())
        if mapped_slug:
            return HOYO_GAMES[mapped_slug]
    return None


@dataclass(frozen=True)
class AglGame:
    id: str
    name: str
    title: str
    manifest_url: str
    package_url: str
    package_output: str = "integration"
    description: str = ""
    description_i18n: dict[str, str] = field(default_factory=dict)
    developer: str = ""
    publisher: str = ""
    tags: tuple[str, ...] = ()
    icon: str = ""
    poster: str = ""
    background: str = ""
    featured: bool = False
    hoyo_managed: bool = False
    hoyo_biz: dict[str, str] = field(default_factory=dict)
    editions: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "title": self.title,
            "manifest_url": self.manifest_url,
            "package_url": self.package_url,
            "package_output": self.package_output,
            "description": self.description,
            "description_i18n": dict(self.description_i18n),
            "developer": self.developer,
            "publisher": self.publisher,
            "tags": list(self.tags),
            "icon": self.icon,
            "poster": self.poster,
            "background": self.background,
            "featured": self.featured,
            "hoyo_managed": self.hoyo_managed,
            "hoyo_biz": dict(self.hoyo_biz),
            "editions": list(self.editions),
        }


def _parse_manifest(entry_url: str, manifest_url: str, featured: bool, registry_hint_slug: str = "") -> AglGame:
    manifest = _fetch_json(manifest_url)
    if not isinstance(manifest, dict):
        raise AglCatalogError(f"Manifest at {manifest_url} is not a JSON object")
    game = manifest.get("game")
    package = manifest.get("package")
    if not isinstance(game, dict) or not isinstance(package, dict):
        raise AglCatalogError(f"Manifest at {manifest_url} is missing game/package info")

    package_url = str(package.get("url") or "").strip()
    if not package_url:
        raise AglCatalogError(f"Manifest at {manifest_url} is missing package.url")
    package_output = str(package.get("output") or "integration").strip() or "integration"

    slug = registry_hint_slug
    if not slug:
        # .../games/<slug>/manifest.json
        parts = [p for p in manifest_url.split("?", 1)[0].split("/") if p]
        if "games" in parts:
            idx = parts.index("games")
            if idx + 1 < len(parts):
                slug = parts[idx + 1]
    slug = slug.strip()
    if not slug or not _SAFE_SLUG_RE.fullmatch(slug):
        raise AglCatalogError(f"Invalid AGL game slug derived from {manifest_url!r}")

    game_name = str(game.get("name") or slug).strip()
    title = localize(game.get("title"), "en") or _KNOWN_GAME_TITLES.get(slug, slug)
    description_i18n = game.get("description") if isinstance(game.get("description"), dict) else {}
    description = localize(game.get("description"), "en")

    images = game.get("images") if isinstance(game.get("images"), dict) else {}
    tags_raw = game.get("tags") if isinstance(game.get("tags"), list) else []
    tags = tuple(str(t) for t in tags_raw if isinstance(t, str))

    hoyo_meta = _hoyo_meta_for(slug, game_name)
    hoyo_managed = hoyo_meta is not None
    hoyo_biz = dict(hoyo_meta.get("biz") or {}) if hoyo_meta else {}
    editions = tuple(KNOWN_EDITIONS.get(slug, ()))

    return AglGame(
        id=slug,
        name=game_name,
        title=title,
        manifest_url=entry_url if entry_url.startswith(("http://", "https://")) and entry_url.endswith("manifest.json") else manifest_url,
        package_url=package_url,
        package_output=package_output,
        description=description,
        description_i18n={str(k): str(v) for k, v in description_i18n.items() if isinstance(v, str)},
        developer=localize(game.get("developer"), "en"),
        publisher=localize(game.get("publisher"), "en"),
        tags=tags,
        icon=str(images.get("icon") or ""),
        poster=str(images.get("poster") or ""),
        background=str(images.get("background") or ""),
        featured=featured,
        hoyo_managed=hoyo_managed,
        hoyo_biz=hoyo_biz,
        editions=editions,
    )


def _cache_path(cache_dir: Path) -> Path:
    return cache_dir / "agl_catalog_cache.json"


def fetch_catalog(
    registry_url: str | None = None,
    *,
    timeout: float = 20.0,
    cache_dir: Path | str | None = None,
    cache_ttl_sec: float = 3600.0,
    force_refresh: bool = False,
    max_workers: int = 8,
) -> list[AglGame]:
    """Fetch the AGL games registry and all referenced game manifests."""
    url = _resolve_registry_url(registry_url)
    cache_file: Path | None = None
    if cache_dir is not None:
        cache_file = _cache_path(Path(cache_dir))
        if not force_refresh and cache_file.is_file():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                age = time.time() - float(cached.get("fetched_at") or 0)
                if age <= max(0.0, cache_ttl_sec) and isinstance(cached.get("games"), list):
                    games = [_game_from_json(item) for item in cached["games"]]
                    return _sort_catalog(games)
            except (OSError, ValueError, TypeError, AglCatalogError):
                pass

    try:
        registry = _fetch_json(url, timeout=timeout)
        if not isinstance(registry, dict) or not isinstance(registry.get("games"), list):
            raise AglCatalogError(f"Invalid AGL registry JSON from {url}")

        entries: list[tuple[str, bool]] = []
        for item in registry["games"]:
            if not isinstance(item, dict):
                continue
            manifest_url = str(item.get("url") or "").strip()
            if not manifest_url:
                continue
            if not _is_http_url(manifest_url):
                continue
            featured = bool(item.get("featured"))
            entries.append((manifest_url, featured))

        def _load(entry: tuple[str, bool]) -> AglGame | None:
            manifest_url, featured = entry
            try:
                return _parse_manifest(manifest_url, manifest_url, featured)
            except AglCatalogError:
                return None

        games: list[AglGame] = []
        if entries:
            with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(entries)))) as pool:
                for parsed in pool.map(_load, entries):
                    if parsed is not None:
                        games.append(parsed)
        if not games:
            raise AglCatalogError("AGL registry returned no loadable game manifests")
    except AglCatalogError:
        # Allow a stale cache as fallback when the network/upstream is down.
        if cache_file is not None and cache_file.is_file():
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(cached.get("games"), list):
                    return _sort_catalog([_game_from_json(item) for item in cached["games"]])
            except (OSError, ValueError, TypeError, AglCatalogError):
                pass
        raise

    games = _sort_catalog(games)
    if cache_file is not None:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(
                json.dumps(
                    {
                        "fetched_at": time.time(),
                        "registry_url": url,
                        "games": [g.to_dict() for g in games],
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
    return games


def _game_from_json(item: Any) -> AglGame:
    if not isinstance(item, dict):
        raise AglCatalogError("Invalid cached AGL game entry")
    return AglGame(
        id=str(item["id"]),
        name=str(item.get("name") or item["id"]),
        title=str(item.get("title") or item["id"]),
        manifest_url=str(item.get("manifest_url") or ""),
        package_url=str(item.get("package_url") or ""),
        package_output=str(item.get("package_output") or "integration"),
        description=str(item.get("description") or ""),
        description_i18n={
            str(k): str(v)
            for k, v in (item.get("description_i18n") or {}).items()
            if isinstance(v, str)
        },
        developer=str(item.get("developer") or ""),
        publisher=str(item.get("publisher") or ""),
        tags=tuple(str(t) for t in (item.get("tags") or []) if isinstance(t, str)),
        icon=str(item.get("icon") or ""),
        poster=str(item.get("poster") or ""),
        background=str(item.get("background") or ""),
        featured=bool(item.get("featured")),
        hoyo_managed=bool(item.get("hoyo_managed")),
        hoyo_biz={
            str(k): str(v)
            for k, v in (item.get("hoyo_biz") or {}).items()
            if isinstance(v, str)
        },
        editions=tuple(str(e) for e in (item.get("editions") or []) if isinstance(e, str)),
    )


def _sort_catalog(games: list[AglGame]) -> list[AglGame]:
    return sorted(games, key=lambda g: (not g.featured, g.title.lower(), g.id.lower()))


def find_agl_game(games: list[AglGame], target: str) -> AglGame | None:
    """Resolve an AGL game by id, manifest name, or title (case-insensitive)."""
    query = str(target or "").strip().lower()
    if not query:
        return None
    for game in games:
        candidates = {
            game.id.lower(),
            game.name.lower(),
            game.title.lower(),
            game.id.lower().replace("-", "_"),
            game.name.lower().replace("_", "-"),
        }
        if query in candidates:
            return game
    return None
