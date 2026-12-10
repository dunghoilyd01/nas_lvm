#!/usr/bin/env python3
"""
Steam Store Catalog & Free DLC Discovery Helpers (`steamcmd/steam_store.py`)
============================================================================

Provides stdlib-only helpers for browsing/searching Free-to-Play Steam games
and discovering Free DLCs for any Steam application, shared by both
`manage_games.py` (CLI) and `cockpit/nas_cockpit_api.py` (Cockpit WebUI).
"""

from __future__ import annotations

from collections.abc import Sequence
from html.parser import HTMLParser
import html
import json
from pathlib import Path
import re
import sys
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import update_steam_library as usl

USER_AGENT = "NAS-Game-Manager/1.0"

STEAM_STORE_SEARCH_API_URL = "https://store.steampowered.com/api/storesearch/"
STEAM_STORE_SEARCH_RESULTS_URL = "https://store.steampowered.com/search/results/"
STEAM_STORE_APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
STEAM_STORE_DLC_AJAX_URL = (
    "https://store.steampowered.com/dlc/{appid}/_/ajaxgetfilteredrecommendations/"
)
STEAMCMD_NET_INFO_URL = "https://api.steamcmd.net/v1/info/{appid}"

F2P_SORT_MAP: dict[str, str] = {
    "popular": "",
    "reviews": "Reviews_DESC",
    "released": "Released_DESC",
    "name": "Name_ASC",
}

F2P_GENRE_TAGS: dict[str, tuple[str, str]] = {
    "": ("", "All Genres"),
    "action": ("19", "Action"),
    "fps": ("1663", "FPS"),
    "rpg": ("122", "RPG"),
    "strategy": ("9", "Strategy"),
    "multiplayer": ("3859", "Multiplayer"),
    "coop": ("1685", "Co-op"),
    "anime": ("4085", "Anime"),
}

_VOID_HTML_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"})


class SteamStoreError(RuntimeError):
    """Raised when querying a Steam Store / metadata web endpoint fails."""


def _http_get_json(url: str, timeout_sec: int = 12) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise SteamStoreError(
                "Steam Store rate-limited the request (HTTP 429); wait a moment and try again."
            ) from exc
        raise SteamStoreError(
            f"Steam Store returned HTTP {exc.code} while requesting catalog data."
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SteamStoreError(f"Steam Store request failed: {exc}") from exc

    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SteamStoreError(f"Invalid JSON returned by Steam Store: {exc}") from exc


def _normalize_ws(text: str) -> str:
    return " ".join(text.split())


def _parse_review_tooltip(raw_html: str) -> str:
    """Convert Steam's `data-tooltip-html` review string into `Rating (XX%)`."""
    if not raw_html:
        return ""
    unescaped = html.unescape(raw_html)
    segments = re.split(r"<br\s*/?>", unescaped, flags=re.IGNORECASE)
    cleaned_parts = [
        _normalize_ws(re.sub(r"<[^>]+>", " ", seg)) for seg in segments
    ]
    non_empty = [part for part in cleaned_parts if part]
    if not non_empty:
        return ""
    headline = non_empty[0]
    remainder = " ".join(non_empty[1:])
    pct_match = re.search(r"(\d+%)", remainder)
    if pct_match:
        return f"{headline} ({pct_match.group(1)})"
    return headline


def _attr_map(attrs: list[tuple[str, str | None]]) -> dict[str, str]:
    return {k.lower(): (v or "") for k, v in attrs}


def _class_tokens(attrs: dict[str, str]) -> set[str]:
    return {tok.strip() for tok in attrs.get("class", "").split() if tok.strip()}


def _is_positive_int_id(raw: str) -> bool:
    cleaned = raw.strip()
    return cleaned.isdigit() and int(cleaned) > 0


def _pop_tag_stack(stack: list[tuple[str, set[str]]], tag: str) -> None:
    for idx in range(len(stack) - 1, -1, -1):
        if stack[idx][0] == tag:
            del stack[idx:]
            return


def _stack_has_class(stack: list[tuple[str, set[str]]], *names: str) -> bool:
    target = set(names)
    return any(bool(cls & target) for _tag, cls in stack)


class _SteamSearchResultsParser(HTMLParser):
    """Parse Steam Store `/search/results/?infinite=1` `results_html` fragments."""

    def __init__(self, *, default_free: bool) -> None:
        super().__init__(convert_charrefs=True)
        self.default_free = default_free
        self.items: list[dict[str, Any]] = []
        self._seen_appids: set[str] = set()
        self._row: dict[str, Any] | None = None
        self._tag_stack: list[tuple[str, set[str]]] = []
        self._anchor_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        amap = _attr_map(attrs)
        classes = _class_tokens(amap)

        if self._row is None:
            if tag_l == "a" and "search_result_row" in classes:
                if "data-ds-bundleid" in amap:
                    return
                appid = amap.get("data-ds-appid", "").strip()
                if not _is_positive_int_id(appid):
                    return
                self._row = {
                    "appid": appid,
                    "name_parts": [],
                    "release_parts": [],
                    "final_price_parts": [],
                    "search_price_parts": [],
                    "price_cents": None,
                    "review_summary": "",
                }
                self._tag_stack = [(tag_l, classes)]
                self._anchor_depth = 1
            return

        if "data-price-final" in amap:
            raw_cents = amap["data-price-final"].strip()
            if re.fullmatch(r"-?\d+", raw_cents):
                self._row["price_cents"] = int(raw_cents)

        if "search_review_summary" in classes and "data-tooltip-html" in amap:
            parsed_review = _parse_review_tooltip(amap["data-tooltip-html"])
            if parsed_review:
                self._row["review_summary"] = parsed_review

        if tag_l in _VOID_HTML_TAGS:
            return

        if tag_l == "a":
            self._anchor_depth += 1
        self._tag_stack.append((tag_l, classes))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_data(self, data: str) -> None:
        if self._row is None or not data:
            return
        if _stack_has_class(self._tag_stack, "discount_original_price"):
            return
        if _stack_has_class(self._tag_stack, "title"):
            self._row["name_parts"].append(data)
        elif _stack_has_class(self._tag_stack, "search_released"):
            self._row["release_parts"].append(data)
        elif _stack_has_class(self._tag_stack, "discount_final_price"):
            self._row["final_price_parts"].append(data)
        elif _stack_has_class(self._tag_stack, "search_price"):
            self._row["search_price_parts"].append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._row is None:
            return
        tag_l = tag.lower()
        if tag_l in _VOID_HTML_TAGS:
            return
        _pop_tag_stack(self._tag_stack, tag_l)
        if tag_l == "a":
            self._anchor_depth -= 1
            if self._anchor_depth <= 0:
                self._finalize_row()

    def close(self) -> None:
        super().close()
        if self._row is not None:
            self._finalize_row()

    def _finalize_row(self) -> None:
        row = self._row
        self._row = None
        self._tag_stack = []
        self._anchor_depth = 0
        if row is None:
            return

        appid = row["appid"]
        if appid in self._seen_appids:
            return

        name = _normalize_ws("".join(row["name_parts"]))
        if not name:
            return

        self._seen_appids.add(appid)
        release_date = _normalize_ws("".join(row["release_parts"]))
        price_cents: int | None = row["price_cents"]
        final_price_text = _normalize_ws("".join(row["final_price_parts"]))
        search_price_text = _normalize_ws("".join(row["search_price_parts"]))
        price_text = final_price_text or search_price_text

        if price_cents is not None:
            is_free = price_cents == 0
        elif price_text:
            low = price_text.lower()
            if low.startswith("free"):
                is_free = True
            elif re.search(r"\d", price_text):
                is_free = False
            else:
                is_free = self.default_free
        else:
            is_free = self.default_free

        if is_free:
            price_str = "Free"
        elif price_text:
            price_str = price_text
        elif price_cents is not None:
            price_str = f"${price_cents / 100:.2f}"
        else:
            price_str = "Unknown"

        self.items.append(
            {
                "appid": appid,
                "name": name,
                "price": price_str,
                "is_free": bool(is_free),
                "release_date": release_date,
                "review_summary": row["review_summary"],
            }
        )


class _SteamDlcAjaxParser(HTMLParser):
    """Parse Steam `/dlc/<appid>/_/ajaxgetfilteredrecommendations/` HTML blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: dict[str, dict[str, Any]] = {}
        self._row: dict[str, Any] | None = None
        self._tag_stack: list[tuple[str, set[str]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        amap = _attr_map(attrs)
        classes = _class_tokens(amap)

        if self._row is None:
            raw_appid = amap.get("data-ds-appid", "").strip()
            if (
                raw_appid
                and tag_l in ("div", "a", "li")
                and "data-ds-bundleid" not in amap
                and _is_positive_int_id(raw_appid)
            ):
                self._row = {
                    "appid": raw_appid,
                    "title_parts": [],
                    "link_parts": [],
                    "title_attr": amap.get("title", "").strip(),
                    "final_price_parts": [],
                    "price_parts": [],
                    "price_cents": None,
                }
                if "data-price-final" in amap and re.fullmatch(
                    r"-?\d+", amap["data-price-final"].strip()
                ):
                    self._row["price_cents"] = int(amap["data-price-final"].strip())
                if tag_l not in _VOID_HTML_TAGS:
                    self._tag_stack = [(tag_l, classes)]
            return

        if "data-price-final" in amap:
            raw_cents = amap["data-price-final"].strip()
            if re.fullmatch(r"-?\d+", raw_cents):
                self._row["price_cents"] = int(raw_cents)

        if not self._row["title_attr"] and amap.get("title"):
            if tag_l == "a" or "recommendation_link" in classes:
                self._row["title_attr"] = amap["title"].strip()

        if tag_l in _VOID_HTML_TAGS:
            return
        self._tag_stack.append((tag_l, classes))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_data(self, data: str) -> None:
        if self._row is None or not data:
            return
        if _stack_has_class(self._tag_stack, "discount_original_price"):
            return
        if _stack_has_class(
            self._tag_stack,
            "recommendation_title",
            "color_created",
            "title",
            "game_area_dlc_name",
        ):
            self._row["title_parts"].append(data)
        elif _stack_has_class(self._tag_stack, "discount_final_price"):
            self._row["final_price_parts"].append(data)
        elif _stack_has_class(
            self._tag_stack,
            "game_purchase_price",
            "price",
            "game_area_dlc_price",
            "discount_prices",
        ):
            self._row["price_parts"].append(data)
        elif _stack_has_class(self._tag_stack, "recommendation_link"):
            self._row["link_parts"].append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._row is None:
            return
        tag_l = tag.lower()
        if tag_l in _VOID_HTML_TAGS:
            return
        _pop_tag_stack(self._tag_stack, tag_l)
        if not self._tag_stack:
            self._finalize_row()

    def close(self) -> None:
        super().close()
        if self._row is not None:
            self._finalize_row()

    def _finalize_row(self) -> None:
        row = self._row
        self._row = None
        self._tag_stack = []
        if row is None:
            return

        appid = row["appid"]
        name = (
            _normalize_ws("".join(row["title_parts"]))
            or _normalize_ws("".join(row["link_parts"]))
            or _normalize_ws(row["title_attr"])
        )

        price_cents: int | None = row["price_cents"]
        final_price_text = _normalize_ws("".join(row["final_price_parts"]))
        raw_price_text = _normalize_ws("".join(row["price_parts"]))
        price_text = final_price_text or raw_price_text

        is_free: bool | None = None
        if price_cents is not None:
            is_free = price_cents == 0
        elif price_text:
            low = price_text.lower()
            if low.startswith("free"):
                is_free = True
            elif re.search(r"[$€£¥₩₫₹]|\d+[.,]\d+|\d+", price_text):
                is_free = False

        if is_free is True:
            price_str = "Free"
        elif price_text:
            price_str = price_text
        elif price_cents is not None and price_cents > 0:
            price_str = f"${price_cents / 100:.2f}"
        else:
            price_str = ""

        existing = self.items.get(appid)
        if existing is None:
            self.items[appid] = {
                "appid": appid,
                "name": name,
                "price": price_str,
                "is_free": is_free,
            }
        else:
            if name and not existing["name"]:
                existing["name"] = name
            if is_free is not None and existing["is_free"] is None:
                existing["is_free"] = is_free
            if price_str and not existing["price"]:
                existing["price"] = price_str


def search_steam_store_simple(
    query: str, timeout_sec: int = 10
) -> list[dict[str, Any]]:
    """
    Query Steam Store `/api/storesearch/` by keyword, returning up to 10 dicts:
    `[{appid, name, price, is_free}]`.
    """
    cleaned = (query or "").strip()
    if not cleaned:
        return []
    url = (
        f"{STEAM_STORE_SEARCH_API_URL}?term={urllib.parse.quote(cleaned)}&l=english&cc=us"
    )
    payload = _http_get_json(url, timeout_sec=timeout_sec)

    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []

    results: list[dict[str, Any]] = []
    for item in items[:10]:
        if not isinstance(item, dict):
            continue
        appid = item.get("id")
        name = item.get("name")
        if appid is None or not name:
            continue
        price_info = item.get("price")
        if isinstance(price_info, dict) and price_info.get("final") is not None:
            cents = int(price_info["final"])
            currency = str(price_info.get("currency") or "").strip()
            if cents == 0:
                price_str = "Free"
                is_free: bool | None = True
            else:
                price_str = f"{cents / 100:.2f} {currency}".strip()
                is_free = False
        else:
            price_str = "Free / Unknown"
            is_free = None
        results.append(
            {
                "appid": str(appid),
                "name": str(name),
                "price": price_str,
                "is_free": is_free,
            }
        )
    return results


def browse_steam_games(
    *,
    query: str = "",
    free_only: bool = True,
    sort: str = "popular",
    tag: str = "",
    start: int = 0,
    count: int = 25,
    os_filter: str = "win",
    timeout_sec: int = 12,
) -> dict[str, Any]:
    """Browse or search Steam Store games (defaulting to Windows Free-to-Play)."""
    cleaned_query = (query or "").strip()
    if len(cleaned_query) > 120:
        raise ValueError("Search query must be at most 120 characters.")

    cleaned_sort = (sort or "popular").strip().lower()
    if cleaned_sort not in F2P_SORT_MAP:
        allowed = ", ".join(sorted(F2P_SORT_MAP))
        raise ValueError(f"Invalid sort '{sort}'. Allowed values: {allowed}.")

    cleaned_tag = (tag or "").strip().lower()
    if cleaned_tag in F2P_GENRE_TAGS:
        tag_id = F2P_GENRE_TAGS[cleaned_tag][0]
    elif cleaned_tag.isdigit() and int(cleaned_tag) > 0:
        tag_id = cleaned_tag
    else:
        raise ValueError(
            f"Invalid Steam genre/tag '{tag}'. Use a preset key or positive numeric Steam tag ID."
        )

    start_val = max(0, int(start))
    count_val = max(1, min(50, int(count)))

    params: list[tuple[str, str]] = [
        ("query", ""),
        ("start", str(start_val)),
        ("count", str(count_val)),
        ("infinite", "1"),
        ("category1", "998"),
        ("cc", "us"),
        ("l", "english"),
    ]
    if os_filter:
        params.append(("os", os_filter))
    if cleaned_query:
        params.append(("term", cleaned_query))
    if free_only:
        params.append(("maxprice", "free"))
    sort_param = F2P_SORT_MAP[cleaned_sort]
    if sort_param:
        params.append(("sort_by", sort_param))
    if tag_id:
        params.append(("tags", tag_id))

    url = f"{STEAM_STORE_SEARCH_RESULTS_URL}?{urllib.parse.urlencode(params)}"
    try:
        payload = _http_get_json(url, timeout_sec=timeout_sec)
        if not isinstance(payload, dict):
            raise SteamStoreError("Unexpected non-object payload from Steam Store search.")
        results_html = payload.get("results_html") or ""
        if isinstance(results_html, list):
            results_html = "".join(str(x) for x in results_html)
        parser = _SteamSearchResultsParser(default_free=bool(free_only))
        parser.feed(str(results_html))
        parser.close()

        items = list(parser.items)
        if free_only:
            items = [it for it in items if it["is_free"] is True]

        raw_total = payload.get("total_count")
        try:
            total_count = int(raw_total) if raw_total is not None else len(items)
        except (TypeError, ValueError):
            total_count = len(items)

        has_more = (start_val + count_val) < total_count and bool(parser.items)
    except SteamStoreError:
        if not cleaned_query:
            raise
        simple_items = search_steam_store_simple(cleaned_query, timeout_sec=timeout_sec)
        fallback_items: list[dict[str, Any]] = []
        for entry in simple_items:
            if free_only and entry["is_free"] is False:
                continue
            resolved_free = (
                bool(entry["is_free"])
                if entry["is_free"] is not None
                else bool(free_only)
            )
            fallback_items.append(
                {
                    "appid": entry["appid"],
                    "name": entry["name"],
                    "price": "Free" if resolved_free else entry["price"],
                    "is_free": resolved_free,
                    "release_date": "",
                    "review_summary": "",
                }
            )
        items = fallback_items
        total_count = len(items)
        has_more = False

    return {
        "query": cleaned_query,
        "free_only": bool(free_only),
        "sort": cleaned_sort,
        "tag": cleaned_tag,
        "start": start_val,
        "count": count_val,
        "total_count": total_count,
        "has_more": has_more,
        "items": items,
    }


def _ensure_dlc_candidate(
    candidates: dict[str, dict[str, Any]],
    dlc_id: str,
) -> dict[str, Any]:
    cand = candidates.get(dlc_id)
    if cand is None:
        cand = {
            "appid": dlc_id,
            "name": "",
            "price": "",
            "is_free": None,
            "has_windows_depot": None,
            "is_optional_dlc": False,
            "windows_supported": None,
            "needs_basic": False,
            "store_missing": False,
        }
        candidates[dlc_id] = cand
    return cand


def _merge_dlc_candidate(
    candidates: dict[str, dict[str, Any]],
    dlc_id: str,
    *,
    name: str = "",
    price: str = "",
    is_free: bool | None = None,
) -> dict[str, Any]:
    cand = _ensure_dlc_candidate(candidates, dlc_id)
    if name and not cand["name"]:
        cand["name"] = name
    if is_free is not None and cand["is_free"] is None:
        cand["is_free"] = is_free
    if price and (not cand["price"] or cand["is_free"] is not True):
        cand["price"] = "Free" if cand["is_free"] is True else price
    elif cand["is_free"] is True and not cand["price"]:
        cand["price"] = "Free"
    return cand


def _resolve_dlc_batch_prices(
    candidates: dict[str, dict[str, Any]],
    warnings: list[str],
    timeout_sec: int,
) -> None:
    unresolved_ids = sorted(
        (cid for cid, c in candidates.items() if c["is_free"] is None),
        key=int,
    )
    for offset in range(0, len(unresolved_ids), 50):
        chunk = unresolved_ids[offset : offset + 50]
        url = (
            f"{STEAM_STORE_APPDETAILS_URL}?appids={','.join(chunk)}"
            "&filters=price_overview&cc=us"
        )
        try:
            payload = _http_get_json(url, timeout_sec=timeout_sec)
        except SteamStoreError as exc:
            warnings.append(f"DLC price batch check incomplete: {exc}")
            break
        if not isinstance(payload, dict):
            continue
        for dlc_id in chunk:
            cand = candidates[dlc_id]
            entry = payload.get(dlc_id)
            if not isinstance(entry, dict) or not entry.get("success"):
                cand["store_missing"] = True
                continue
            data = entry.get("data")
            pov = data.get("price_overview") if isinstance(data, dict) else None
            if isinstance(pov, dict) and pov.get("final") is not None:
                final_cents = int(pov["final"])
                if final_cents > 0:
                    cand["is_free"] = False
                    formatted = str(pov.get("final_formatted") or "").strip()
                    currency = str(pov.get("currency") or "").strip()
                    cand["price"] = formatted or f"{final_cents / 100:.2f} {currency}".strip()
                else:
                    cand["is_free"] = True
                    cand["price"] = "Free"
            else:
                cand["needs_basic"] = True


def _resolve_single_dlc_details(
    candidates: dict[str, dict[str, Any]],
    platform: str,
    max_detail_lookups: int,
    warnings: list[str],
    timeout_sec: int,
) -> bool:
    queue = [
        cid
        for cid, c in candidates.items()
        if (
            c["needs_basic"]
            or (c["is_free"] is True and not c["name"])
            or (c["store_missing"] and c["has_windows_depot"] is True)
        )
    ]

    def _queue_key(dlc_id: str) -> tuple[int, int]:
        depot_flag = candidates[dlc_id]["has_windows_depot"]
        prio = 0 if depot_flag is True else (1 if depot_flag is None else 2)
        return (prio, int(dlc_id))

    queue.sort(key=_queue_key)
    truncated_lookups = len(queue) > max_detail_lookups
    if truncated_lookups:
        warnings.append(
            f"Detailed metadata lookup capped at {max_detail_lookups} DLC(s); "
            f"{len(queue) - max_detail_lookups} additional item(s) could not be checked."
        )
    target_OS = platform.strip().lower()

    for dlc_id in queue[:max_detail_lookups]:
        cand = candidates[dlc_id]
        if not cand["store_missing"]:
            basic_url = (
                f"{STEAM_STORE_APPDETAILS_URL}?appids={dlc_id}&filters=basic&cc=us&l=english"
            )
            try:
                payload = _http_get_json(basic_url, timeout_sec=timeout_sec)
            except SteamStoreError as exc:
                warnings.append(f"DLC metadata lookup stopped early: {exc}")
                break
            entry = payload.get(dlc_id) if isinstance(payload, dict) else None
            if isinstance(entry, dict) and entry.get("success"):
                data = entry.get("data")
                if isinstance(data, dict):
                    nm = str(data.get("name") or "").strip()
                    if nm and not cand["name"]:
                        cand["name"] = nm
                    platforms = data.get("platforms")
                    if isinstance(platforms, dict) and "windows" in platforms:
                        cand["windows_supported"] = bool(platforms["windows"])
                    if cand["is_free"] is None:
                        if bool(data.get("is_free", False)):
                            cand["is_free"] = True
                            cand["price"] = "Free"
                        else:
                            cand["is_free"] = False
                            cand["price"] = "Paid / Bundle only"
                continue
            cand["store_missing"] = True

        if cand["store_missing"] and cand["has_windows_depot"] is True:
            info_url = STEAMCMD_NET_INFO_URL.format(appid=dlc_id)
            try:
                payload = _http_get_json(info_url, timeout_sec=timeout_sec)
            except SteamStoreError as exc:
                warnings.append(f"SteamCMD metadata fallback failed for DLC {dlc_id}: {exc}")
                continue
            data_root = payload.get("data") if isinstance(payload, dict) else None
            app_node = data_root.get(dlc_id) if isinstance(data_root, dict) else None
            if not isinstance(app_node, dict):
                continue
            common = usl.get_ci(app_node, "common")
            extended = usl.get_ci(app_node, "extended")
            nm = str(usl.get_ci(common, "name", "") or "").strip()
            if nm and not cand["name"]:
                cand["name"] = nm
            is_opt = str(usl.get_ci(extended, "optionaldlc", "") or "").strip() == "1"
            cand["is_optional_dlc"] = is_opt
            oslist_raw = str(usl.get_ci(common, "oslist", "") or "").strip().lower()
            if oslist_raw:
                os_tokens = {tok.strip() for tok in oslist_raw.split(",") if tok.strip()}
                cand["windows_supported"] = target_OS in os_tokens
            is_free_flag = (
                str(
                    usl.get_ci(common, "isfreeapp", "")
                    or usl.get_ci(extended, "isfreeapp", "")
                    or ""
                ).strip()
                == "1"
            )
            if cand["is_free"] is None:
                if is_opt or is_free_flag:
                    cand["is_free"] = True
                    cand["price"] = "Free"
                else:
                    cand["is_free"] = False
                    cand["price"] = "Paid / Bundle only"

    return truncated_lookups


def _dlc_sort_key(item: dict[str, Any]) -> tuple[int, str, int]:
    is_free = item["is_free"] is True
    installed = bool(item["installed"])
    win_ok = item["windows_supported"] is not False and item["has_windows_depot"] is not False
    if is_free and not installed and win_ok:
        bucket = 0
    elif is_free and not installed:
        bucket = 1
    elif is_free and installed:
        bucket = 2
    elif not installed:
        bucket = 3
    else:
        bucket = 4
    return (bucket, item["name"].lower(), int(item["appid"]))


def fetch_steam_game_dlcs(
    appid: str,
    *,
    free_only: bool = True,
    installed_dlcs: Sequence[str] | set[str] | None = None,
    platform: str = "windows",
    timeout_sec: int = 12,
    max_detail_lookups: int = 25,
) -> dict[str, Any]:
    """
    Discover DLCs for base Steam `appid` across Steam Store `appdetails`,
    `api.steamcmd.net`, and the paginated Store DLC AJAX catalog, confirming free
    status accurately without false positives from bundle-only/delisted paid DLCs.
    """
    cleaned_appid = str(appid or "").strip()
    if not _is_positive_int_id(cleaned_appid):
        raise ValueError(
            f"Invalid Steam AppID '{appid}': must be a positive integer."
        )

    installed_set = {
        str(x).strip()
        for x in (installed_dlcs or ())
        if _is_positive_int_id(str(x))
    }

    candidates: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    source_errors: list[str] = []
    game_name = ""
    depots_known = False
    dlc_depots: dict[str, frozenset[str]] = {}

    # Source 1: Steam Store appdetails for parent app
    parent_url = f"{STEAM_STORE_APPDETAILS_URL}?appids={cleaned_appid}&l=english&cc=us"
    try:
        parent_payload = _http_get_json(parent_url, timeout_sec=timeout_sec)
        entry = parent_payload.get(cleaned_appid) if isinstance(parent_payload, dict) else None
        if isinstance(entry, dict) and entry.get("success"):
            pdata = entry.get("data")
            if isinstance(pdata, dict):
                game_name = str(pdata.get("name") or "").strip()
                raw_dlcs = pdata.get("dlc")
                if isinstance(raw_dlcs, list):
                    for raw_id in raw_dlcs:
                        sid = str(raw_id).strip()
                        if _is_positive_int_id(sid):
                            _ensure_dlc_candidate(candidates, sid)
    except SteamStoreError as exc:
        source_errors.append(str(exc))
        warnings.append(f"Steam Store appdetails unavailable: {exc}")

    # Source 2: api.steamcmd.net for extended listofdlc + platform DLC depots
    info_url = STEAMCMD_NET_INFO_URL.format(appid=cleaned_appid)
    try:
        info_payload = _http_get_json(info_url, timeout_sec=timeout_sec)
        data_root = info_payload.get("data") if isinstance(info_payload, dict) else None
        app_node = data_root.get(cleaned_appid) if isinstance(data_root, dict) else None
        if isinstance(app_node, dict):
            depots_known = True
            common = usl.get_ci(app_node, "common")
            extended = usl.get_ci(app_node, "extended")
            if not game_name:
                game_name = str(usl.get_ci(common, "name", "") or "").strip()
            listofdlc_raw = str(usl.get_ci(extended, "listofdlc", "") or "")
            for dlc_id in usl._parse_appid_csv_tuple(listofdlc_raw):
                _ensure_dlc_candidate(candidates, dlc_id)
            dlc_depots = usl.extract_dlc_depots_from_appinfo(
                app_node, branch="public", platform=platform
            )
            for dlc_id, depot_ids in dlc_depots.items():
                if depot_ids:
                    _ensure_dlc_candidate(candidates, dlc_id)
    except SteamStoreError as exc:
        source_errors.append(str(exc))
        warnings.append(f"SteamCMD appinfo mirror unavailable: {exc}")

    # Source 3: Store DLC AJAX endpoint (up to 3 pages of 100) for fast names + prices
    ajax_base = STEAM_STORE_DLC_AJAX_URL.format(appid=cleaned_appid)
    for page_idx in range(3):
        start_offset = page_idx * 100
        ajax_params = urllib.parse.urlencode(
            {
                "query": "",
                "start": str(start_offset),
                "count": "100",
                "dynamic_data": "",
                "sort": "newreleases",
                "cc": "us",
                "l": "english",
            }
        )
        try:
            ajax_payload = _http_get_json(
                f"{ajax_base}?{ajax_params}", timeout_sec=timeout_sec
            )
        except SteamStoreError as exc:
            if page_idx == 0:
                source_errors.append(str(exc))
            warnings.append(f"Steam Store DLC catalog unavailable: {exc}")
            break
        if not isinstance(ajax_payload, dict):
            break
        raw_html = ajax_payload.get("results_html") or ""
        parser = _SteamDlcAjaxParser()
        parser.feed(str(raw_html))
        parser.close()
        for dlc_id, parsed_dlc in parser.items.items():
            _merge_dlc_candidate(
                candidates,
                dlc_id,
                name=parsed_dlc["name"],
                price=parsed_dlc["price"],
                is_free=parsed_dlc["is_free"],
            )
        try:
            ajax_total = int(ajax_payload.get("total_count") or 0)
        except (TypeError, ValueError):
            ajax_total = 0
        if not parser.items or (ajax_total and start_offset + 100 >= ajax_total):
            break

    if len(source_errors) == 3:
        raise SteamStoreError(
            f"All Steam Store DLC sources failed for AppID {cleaned_appid}: {source_errors[0]}"
        )

    if depots_known:
        for dlc_id, cand in candidates.items():
            cand["has_windows_depot"] = bool(dlc_depots.get(dlc_id))

    if candidates:
        _resolve_dlc_batch_prices(candidates, warnings, timeout_sec)
        truncated_lookups = _resolve_single_dlc_details(
            candidates,
            platform=platform,
            max_detail_lookups=max_detail_lookups,
            warnings=warnings,
            timeout_sec=timeout_sec,
        )
    else:
        truncated_lookups = False

    rows: list[dict[str, Any]] = []
    free_dlc_count = 0
    paid_dlc_count = 0
    for dlc_id, cand in candidates.items():
        is_free = cand["is_free"]
        if is_free is True:
            free_dlc_count += 1
        elif is_free is False:
            paid_dlc_count += 1

        if free_only and is_free is not True:
            continue

        price_str = cand["price"]
        if is_free is True:
            price_str = "Free"
        elif not price_str:
            price_str = "Paid / Bundle only" if is_free is False else "Unknown"

        rows.append(
            {
                "appid": dlc_id,
                "name": cand["name"] or f"DLC {dlc_id}",
                "price": price_str,
                "is_free": is_free,
                "installed": dlc_id in installed_set,
                "has_windows_depot": cand["has_windows_depot"],
                "is_optional_dlc": bool(cand["is_optional_dlc"]),
                "windows_supported": cand["windows_supported"],
            }
        )

    rows.sort(key=_dlc_sort_key)
    return {
        "appid": cleaned_appid,
        "game_name": game_name or f"App {cleaned_appid}",
        "total_dlc_count": len(candidates),
        "free_dlc_count": free_dlc_count,
        "paid_dlc_count": paid_dlc_count,
        "free_only": bool(free_only),
        "truncated_lookups": truncated_lookups,
        "warnings": warnings,
        "dlcs": rows,
    }
