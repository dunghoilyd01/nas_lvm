#!/usr/bin/env python3
"""
Steam Store Catalog & Free DLC Discovery Helpers (`steamcmd/steam_store.py`)
============================================================================

Provides stdlib-only helpers for browsing/searching Free-to-Play Steam games
and discovering Free DLCs for any Steam application, shared by both
`manage_games.py` (CLI) and `cockpit/nas_cockpit_api.py` (Cockpit WebUI).
"""

from __future__ import annotations

import atexit
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
import errno
from html.parser import HTMLParser
import html
import http.client
import json
from pathlib import Path
import re
import socket
import ssl
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import zlib

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import update_steam_library as usl

USER_AGENT = "NAS-Game-Manager/1.0"
_MAX_STORE_RAW_BYTES = 16 * 1024 * 1024
_MAX_STORE_DECOMPRESSED_BYTES = 64 * 1024 * 1024
_ALLOWED_REDIRECT_HOSTS = frozenset(
    {
        "store.steampowered.com",
        "api.steampowered.com",
        "steamcommunity.com",
        "api.steamcmd.net",
    }
)
_CACHED_PROXIES: dict[str, str] | None = None
_PROXIES_LOCK = threading.Lock()


def _get_proxies_cached() -> dict[str, str]:
    global _CACHED_PROXIES
    if _CACHED_PROXIES is not None:
        return _CACHED_PROXIES
    with _PROXIES_LOCK:
        if _CACHED_PROXIES is None:
            _CACHED_PROXIES = urllib.request.getproxies()
        return _CACHED_PROXIES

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


_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_RETRYABLE_REUSED_ERRORS = (
    http.client.HTTPException,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
    EOFError,
    ssl.SSLEOFError,
)


def _close_quietly(conn: Any) -> None:
    try:
        conn.close()
    except Exception:
        pass


def _restore_socket_timeout(sock: socket.socket, timeout: Any) -> None:
    if timeout is socket._GLOBAL_DEFAULT_TIMEOUT:
        sock.settimeout(socket.getdefaulttimeout())
    else:
        sock.settimeout(timeout)


def _connect_addrinfo(
    info: tuple[Any, ...],
    timeout: Any,
    source_address: tuple[str, int] | None,
) -> socket.socket:
    af, socktype, proto, _canonname, sa = info
    sock: socket.socket | None = None
    try:
        sock = socket.socket(af, socktype, proto)
        if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
            sock.settimeout(timeout)
        if source_address:
            sock.bind(source_address)
        sock.connect(sa)
        return sock
    except OSError:
        if sock is not None:
            _close_quietly(sock)
        raise


def _connect_fast(
    address: tuple[str, int],
    timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address: tuple[str, int] | None = None,
) -> socket.socket:
    """Connect with a short IPv6 probe before falling back to IPv4 on dual-stack hosts."""
    host, port = address
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    if not infos:
        raise OSError(f"getaddrinfo returned no addresses for {host}:{port}")

    v6_infos = [info for info in infos if info[0] == socket.AF_INET6]
    v4_infos = [info for info in infos if info[0] == socket.AF_INET]
    if infos[0][0] == socket.AF_INET6 and v6_infos and v4_infos:
        probe_timeout = (
            min(1.0, float(timeout))
            if isinstance(timeout, (int, float)) and timeout > 0
            else 1.0
        )
        last_exc: OSError | None = None
        try:
            sock = _connect_addrinfo(v6_infos[0], probe_timeout, source_address)
            _restore_socket_timeout(sock, timeout)
            return sock
        except OSError as exc:
            last_exc = exc
        for info in v4_infos:
            try:
                return _connect_addrinfo(info, timeout, source_address)
            except OSError as exc:
                last_exc = exc
        for info in v6_infos[1:]:
            try:
                return _connect_addrinfo(info, timeout, source_address)
            except OSError as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc

    return socket.create_connection(address, timeout, source_address)


def _connect_and_wrap_tls(
    info: tuple[Any, ...],
    timeout: Any,
    source_address: tuple[str, int] | None,
    ssl_ctx: ssl.SSLContext,
    server_hostname: str,
) -> socket.socket:
    sock = _connect_addrinfo(info, timeout, source_address)
    try:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as exc:
            if exc.errno != errno.ENOPROTOOPT:
                raise
        return ssl_ctx.wrap_socket(sock, server_hostname=server_hostname)
    except BaseException:
        _close_quietly(sock)
        raise


class _PooledHTTPConnection(http.client.HTTPConnection):
    _create_connection = staticmethod(_connect_fast)


class _PooledHTTPSConnection(http.client.HTTPSConnection):
    _create_connection = staticmethod(_connect_fast)

    def connect(self) -> None:
        if self._tunnel_host:
            super().connect()
            return

        sys.audit("http.client.connect", self, self.host, self.port)
        infos = socket.getaddrinfo(self.host, self.port, 0, socket.SOCK_STREAM)
        if not infos:
            raise OSError(f"getaddrinfo returned no addresses for {self.host}:{self.port}")

        has_timeout = isinstance(self.timeout, (int, float)) and self.timeout > 0
        read_timeout = float(self.timeout) if has_timeout else 12.0
        handshake_timeout = min(4.0, read_timeout)

        v6_infos = [info for info in infos if info[0] == socket.AF_INET6]
        v4_infos = [info for info in infos if info[0] == socket.AF_INET]
        if infos[0][0] == socket.AF_INET6 and v6_infos and v4_infos:
            # Probe TCP + TLS handshake together over IPv6 with a short cap so
            # broken IPv6 PMTU / blackholed handshakes fall back quickly to IPv4.
            ordered_attempts: list[tuple[tuple[Any, ...], float]] = [
                (v6_infos[0], min(2.0, read_timeout)),
                *((info, handshake_timeout) for info in v4_infos),
                *((info, handshake_timeout) for info in v6_infos[1:]),
            ]
        else:
            ordered_attempts = [(info, handshake_timeout) for info in infos]

        # Bound total connect+TLS attempts across multiple DNS records so a
        # blocked/blackholed host fails quickly instead of stacking N * timeout.
        deadline = time.monotonic() + min(6.0, read_timeout)
        last_exc: OSError | None = None
        for idx, (info, per_try_timeout) in enumerate(ordered_attempts):
            if idx > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0.25:
                    break
                attempt_timeout = min(per_try_timeout, remaining)
            else:
                attempt_timeout = per_try_timeout

            try:
                sock = _connect_and_wrap_tls(
                    info,
                    attempt_timeout,
                    self.source_address,
                    self._context,
                    self.host,
                )
                _restore_socket_timeout(sock, self.timeout)
                self.sock = sock
                return
            except ssl.SSLCertVerificationError:
                raise
            except OSError as exc:
                last_exc = exc

        if last_exc is not None:
            raise last_exc
        raise OSError(f"Failed to connect to {self.host}:{self.port}")


def _create_https_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    # Steam Store / Akamai edges can stall TLS handshakes that omit ALPN.
    if getattr(ssl, "HAS_ALPN", False):
        ctx.set_alpn_protocols(["http/1.1"])
    return ctx


class _HttpConnectionPool:
    """Thread-safe pool of reusable HTTP/HTTPS keep-alive connections."""

    def __init__(self, max_per_host: int = 8, max_idle_sec: float = 45.0) -> None:
        self._lock = threading.Lock()
        self._max_per_host = max_per_host
        self._max_idle_sec = max_idle_sec
        self._idle: dict[
            tuple[str, str, int], list[tuple[http.client.HTTPConnection, float]]
        ] = {}
        self._ssl_ctx: ssl.SSLContext | None = None

    def _get_ssl_ctx(self) -> ssl.SSLContext:
        ctx = self._ssl_ctx
        if ctx is None:
            with self._lock:
                ctx = self._ssl_ctx
                if ctx is None:
                    ctx = _create_https_ssl_context()
                    self._ssl_ctx = ctx
        return ctx

    def acquire(
        self,
        scheme: str,
        host: str,
        port: int,
        timeout_sec: float,
    ) -> tuple[http.client.HTTPConnection, bool]:
        key = (scheme, host, port)
        now = time.monotonic()
        stale: list[http.client.HTTPConnection] = []
        chosen: http.client.HTTPConnection | None = None

        with self._lock:
            bucket = self._idle.get(key)
            while bucket:
                conn, last_used = bucket.pop()
                if now - last_used > self._max_idle_sec or conn.sock is None:
                    stale.append(conn)
                    continue
                chosen = conn
                break
            if bucket is not None and not bucket:
                self._idle.pop(key, None)

        for conn in stale:
            _close_quietly(conn)

        if chosen is not None:
            chosen.timeout = timeout_sec
            try:
                if chosen.sock is not None:
                    chosen.sock.settimeout(timeout_sec)
                return chosen, True
            except OSError:
                _close_quietly(chosen)

        if scheme == "https":
            return (
                _PooledHTTPSConnection(
                    host, port, timeout=timeout_sec, context=self._get_ssl_ctx()
                ),
                False,
            )
        return _PooledHTTPConnection(host, port, timeout=timeout_sec), False

    def release(
        self,
        scheme: str,
        host: str,
        port: int,
        conn: http.client.HTTPConnection,
    ) -> None:
        if conn.sock is None:
            _close_quietly(conn)
            return
        key = (scheme, host, port)
        evict = False
        with self._lock:
            bucket = self._idle.setdefault(key, [])
            if len(bucket) < self._max_per_host:
                bucket.append((conn, time.monotonic()))
            else:
                evict = True
        if evict:
            _close_quietly(conn)

    def close_all(self) -> None:
        with self._lock:
            conns = [
                conn
                for bucket in self._idle.values()
                for conn, _last_used in bucket
            ]
            self._idle.clear()
        for conn in conns:
            _close_quietly(conn)


_HTTP_POOL = _HttpConnectionPool()
atexit.register(_HTTP_POOL.close_all)


def _decompress_bounded(raw_bytes: bytes, wbits: int, max_bytes: int = _MAX_STORE_DECOMPRESSED_BYTES) -> bytes:
    decomp = zlib.decompressobj(wbits)
    out = decomp.decompress(raw_bytes, max_bytes + 1)
    if len(out) > max_bytes or decomp.unconsumed_tail:
        raise SteamStoreError(f"Steam Store response exceeded maximum decompressed size ({max_bytes} bytes).")
    tail = decomp.flush(max_bytes - len(out) + 1)
    if len(out) + len(tail) > max_bytes:
        raise SteamStoreError(f"Steam Store response exceeded maximum decompressed size ({max_bytes} bytes).")
    return out + tail


def _decode_http_body(raw_bytes: bytes, content_encoding: str) -> str:
    enc = content_encoding.strip().lower()
    if enc == "gzip":
        raw_bytes = _decompress_bounded(raw_bytes, zlib.MAX_WBITS | 16)
    elif enc == "deflate":
        try:
            raw_bytes = _decompress_bounded(raw_bytes, zlib.MAX_WBITS)
        except zlib.error:
            raw_bytes = _decompress_bounded(raw_bytes, -zlib.MAX_WBITS)
    return raw_bytes.decode("utf-8", errors="replace")


def _http_get_json_via_urllib(url: str, timeout_sec: int) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
        },
    )
    try:
        with urllib.request.urlopen(
            req, timeout=timeout_sec, context=_HTTP_POOL._get_ssl_ctx()
        ) as resp:
            raw_bytes = resp.read(_MAX_STORE_RAW_BYTES + 1)
            if len(raw_bytes) > _MAX_STORE_RAW_BYTES:
                raise SteamStoreError(
                    f"Steam Store response exceeded maximum size ({_MAX_STORE_RAW_BYTES} bytes)."
                )
            encoding = resp.headers.get("Content-Encoding", "")
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise SteamStoreError(
                "Steam Store rate-limited the request (HTTP 429); wait a moment and try again."
            ) from exc
        raise SteamStoreError(
            f"Steam Store returned HTTP {exc.code} while requesting catalog data."
        ) from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, zlib.error, OSError) as exc:
        raise SteamStoreError(f"Steam Store request failed: {exc}") from exc

    raw = _decode_http_body(raw_bytes, encoding)
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SteamStoreError(f"Invalid JSON returned by Steam Store: {exc}") from exc


def _http_get_json(url: str, timeout_sec: int = 12) -> Any:
    current_url = url
    proxies = _get_proxies_cached()
    initial = urllib.parse.urlsplit(url)
    origin_scheme = initial.scheme.lower()
    origin_host = (initial.hostname or "").lower()
    origin_port = initial.port or (443 if origin_scheme == "https" else 80)

    for redirect_hop in range(5):
        parsed = urllib.parse.urlsplit(current_url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        port = parsed.port or (443 if scheme == "https" else 80)
        if scheme not in ("http", "https") or not host:
            raise SteamStoreError(f"Steam Store request failed: unsupported URL '{current_url}'")
        if redirect_hop > 0:
            same_origin = (scheme, host, port) == (origin_scheme, origin_host, origin_port)
            downgraded = origin_scheme == "https" and scheme != "https"
            allowed_external = scheme == "https" and host in _ALLOWED_REDIRECT_HOSTS
            if downgraded or not (same_origin or allowed_external):
                raise SteamStoreError(
                    f"Steam Store request rejected unsafe redirect target '{current_url}'."
                )

        if proxies.get(scheme) and not urllib.request.proxy_bypass(host):
            return _http_get_json_via_urllib(current_url, timeout_sec=timeout_sec)

        request_target = parsed.path or "/"
        if parsed.query:
            request_target = f"{request_target}?{parsed.query}"
        headers = {
            "Host": parsed.netloc,
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
            "Connection": "keep-alive",
        }

        body_bytes: bytes | None = None
        content_encoding = ""
        redirect_target: str | None = None

        for attempt in range(2):
            conn, reused = _HTTP_POOL.acquire(scheme, host, port, timeout_sec)
            try:
                conn.request("GET", request_target, headers=headers)
                resp = conn.getresponse()
                status = resp.status
                if status in _REDIRECT_STATUSES:
                    loc = resp.getheader("Location")
                    if loc:
                        # Close instead of pooling: redirect bodies may be larger than
                        # the bytes read and would corrupt the next pooled response.
                        _close_quietly(conn)
                        redirect_target = urllib.parse.urljoin(current_url, loc)
                        break
                if status == 429:
                    _close_quietly(conn)
                    raise SteamStoreError(
                        "Steam Store rate-limited the request (HTTP 429); wait a moment and try again."
                    )
                if status >= 400:
                    _close_quietly(conn)
                    raise SteamStoreError(
                        f"Steam Store returned HTTP {status} while requesting catalog data."
                    )

                body_bytes = resp.read(_MAX_STORE_RAW_BYTES + 1)
                if len(body_bytes) > _MAX_STORE_RAW_BYTES:
                    _close_quietly(conn)
                    raise SteamStoreError(
                        f"Steam Store response exceeded maximum size ({_MAX_STORE_RAW_BYTES} bytes)."
                    )
                content_encoding = resp.getheader("Content-Encoding") or ""
                if resp.will_close or (resp.getheader("Connection") or "").lower() == "close":
                    _close_quietly(conn)
                else:
                    _HTTP_POOL.release(scheme, host, port, conn)
                break
            except SteamStoreError:
                raise
            except _RETRYABLE_REUSED_ERRORS as exc:
                _close_quietly(conn)
                if reused and attempt == 0:
                    continue
                raise SteamStoreError(f"Steam Store request failed: {exc}") from exc
            except (TimeoutError, OSError, zlib.error) as exc:
                _close_quietly(conn)
                raise SteamStoreError(f"Steam Store request failed: {exc}") from exc

        if redirect_target is not None:
            current_url = redirect_target
            continue

        if body_bytes is None:
            raise SteamStoreError("Steam Store request failed: empty response state.")

        try:
            raw = _decode_http_body(body_bytes, content_encoding)
        except zlib.error as exc:
            raise SteamStoreError(f"Steam Store request failed: {exc}") from exc

        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SteamStoreError(f"Invalid JSON returned by Steam Store: {exc}") from exc

    raise SteamStoreError("Steam Store request failed: too many redirects.")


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
        cents: int | None = None
        if isinstance(price_info, dict) and price_info.get("final") is not None:
            try:
                cents = int(price_info["final"])
            except (TypeError, ValueError):
                cents = None
        if cents is not None:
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
        if (
            "success" in payload
            and payload.get("success") not in (None, True, 1)
            and not payload.get("results_html")
        ):
            raise SteamStoreError("Steam Store search returned unsuccessful response.")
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


def _apply_batch_price_payload(
    candidates: dict[str, dict[str, Any]],
    chunk: list[str],
    payload: Any,
) -> None:
    if not isinstance(payload, dict):
        return
    for dlc_id in chunk:
        cand = candidates[dlc_id]
        entry = payload.get(dlc_id)
        if not isinstance(entry, dict) or not entry.get("success"):
            cand["store_missing"] = True
            continue
        data = entry.get("data")
        pov = data.get("price_overview") if isinstance(data, dict) else None
        final_cents: int | None = None
        if isinstance(pov, dict) and pov.get("final") is not None:
            try:
                final_cents = int(pov["final"])
            except (TypeError, ValueError):
                final_cents = None
        if final_cents is not None:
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


def _resolve_dlc_batch_prices(
    candidates: dict[str, dict[str, Any]],
    warnings: list[str],
    timeout_sec: int,
) -> None:
    unresolved_ids = sorted(
        (cid for cid, c in candidates.items() if c["is_free"] is None),
        key=int,
    )
    if not unresolved_ids:
        return

    chunks = [
        unresolved_ids[offset : offset + 50]
        for offset in range(0, len(unresolved_ids), 50)
    ]
    stop_event = threading.Event()

    def _fetch_chunk(chunk: list[str]) -> tuple[Any, SteamStoreError | None]:
        if stop_event.is_set():
            return None, None
        url = (
            f"{STEAM_STORE_APPDETAILS_URL}?appids={','.join(chunk)}"
            "&filters=price_overview&cc=us"
        )
        try:
            return _http_get_json(url, timeout_sec=timeout_sec), None
        except SteamStoreError as exc:
            stop_event.set()
            return None, exc

    if len(chunks) == 1:
        results = [_fetch_chunk(chunks[0])]
    else:
        with ThreadPoolExecutor(max_workers=min(4, len(chunks))) as pool:
            results = list(pool.map(_fetch_chunk, chunks))

    warned_batch_error = False
    for chunk, (payload, err) in zip(chunks, results):
        if err is not None:
            if not warned_batch_error:
                warnings.append(f"DLC price batch check incomplete: {err}")
                warned_batch_error = True
            for dlc_id in chunk:
                if candidates[dlc_id]["is_free"] is None:
                    candidates[dlc_id]["store_missing"] = True
            continue
        if payload is None:
            for dlc_id in chunk:
                if candidates[dlc_id]["is_free"] is None:
                    candidates[dlc_id]["store_missing"] = True
            continue
        _apply_batch_price_payload(candidates, chunk, payload)


def _lookup_single_dlc_detail(
    dlc_id: str,
    store_missing: bool,
    has_windows_depot: bool | None,
    current_name: str,
    current_is_free: bool | None,
    target_os: str,
    timeout_sec: int,
    store_stop_event: threading.Event,
    store_sem: threading.Semaphore,
) -> tuple[dict[str, Any], SteamStoreError | None, SteamStoreError | None]:
    updates: dict[str, Any] = {}
    store_err: SteamStoreError | None = None
    steamcmd_err: SteamStoreError | None = None

    if not store_missing:
        if store_stop_event.is_set():
            return updates, None, None
        basic_url = (
            f"{STEAM_STORE_APPDETAILS_URL}?appids={dlc_id}&filters=basic&cc=us&l=english"
        )
        with store_sem:
            if store_stop_event.is_set():
                return updates, None, None
            try:
                payload = _http_get_json(basic_url, timeout_sec=timeout_sec)
            except SteamStoreError as exc:
                store_stop_event.set()
                return updates, exc, None

        entry = payload.get(dlc_id) if isinstance(payload, dict) else None
        if isinstance(entry, dict) and entry.get("success"):
            data = entry.get("data")
            if isinstance(data, dict):
                nm = str(data.get("name") or "").strip()
                if nm and not current_name:
                    updates["name"] = nm
                platforms = data.get("platforms")
                if isinstance(platforms, dict) and "windows" in platforms:
                    updates["windows_supported"] = bool(platforms["windows"])
                if current_is_free is None:
                    if bool(data.get("is_free", False)):
                        updates["is_free"] = True
                        updates["price"] = "Free"
                    else:
                        updates["is_free"] = False
                        updates["price"] = "Paid / Bundle only"
                return updates, None, None

        store_missing = True
        updates["store_missing"] = True

    if store_missing and has_windows_depot is True:
        info_url = STEAMCMD_NET_INFO_URL.format(appid=dlc_id)
        try:
            payload = _http_get_json(info_url, timeout_sec=timeout_sec)
        except SteamStoreError as exc:
            return updates, None, exc
        data_root = payload.get("data") if isinstance(payload, dict) else None
        app_node = data_root.get(dlc_id) if isinstance(data_root, dict) else None
        if not isinstance(app_node, dict):
            return updates, None, None
        common = usl.get_ci(app_node, "common")
        extended = usl.get_ci(app_node, "extended")
        nm = str(usl.get_ci(common, "name", "") or "").strip()
        if nm and not current_name and not updates.get("name"):
            updates["name"] = nm
        is_opt = str(usl.get_ci(extended, "optionaldlc", "") or "").strip() == "1"
        updates["is_optional_dlc"] = is_opt
        oslist_raw = str(usl.get_ci(common, "oslist", "") or "").strip().lower()
        if oslist_raw:
            os_tokens = {tok.strip() for tok in oslist_raw.split(",") if tok.strip()}
            updates["windows_supported"] = target_os in os_tokens
        is_free_flag = (
            str(
                usl.get_ci(common, "isfreeapp", "")
                or usl.get_ci(extended, "isfreeapp", "")
                or ""
            ).strip()
            == "1"
        )
        if current_is_free is None and updates.get("is_free") is None:
            if is_opt or is_free_flag:
                updates["is_free"] = True
                updates["price"] = "Free"
            else:
                updates["is_free"] = False
                updates["price"] = "Paid / Bundle only"

    return updates, store_err, steamcmd_err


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
    target_queue = queue[:max_detail_lookups]
    if not target_queue:
        return truncated_lookups

    target_os = platform.strip().lower()
    store_stop_event = threading.Event()
    # Cap concurrent Steam Store appdetails requests to avoid burst 429 throttling.
    store_sem = threading.Semaphore(4)

    def _run_item(dlc_id: str) -> tuple[dict[str, Any], SteamStoreError | None, SteamStoreError | None]:
        cand = candidates[dlc_id]
        return _lookup_single_dlc_detail(
            dlc_id,
            bool(cand["store_missing"]),
            cand["has_windows_depot"],
            str(cand["name"]),
            cand["is_free"],
            target_os,
            timeout_sec,
            store_stop_event,
            store_sem,
        )

    if len(target_queue) == 1:
        results = [_run_item(target_queue[0])]
    else:
        with ThreadPoolExecutor(max_workers=min(6, len(target_queue))) as pool:
            results = list(pool.map(_run_item, target_queue))

    reported_store_stop = False
    for dlc_id, (updates, store_err, steamcmd_err) in zip(target_queue, results):
        if updates:
            candidates[dlc_id].update(updates)
        if store_err is not None and not reported_store_stop:
            warnings.append(f"DLC metadata lookup stopped early: {store_err}")
            reported_store_stop = True
        if steamcmd_err is not None:
            warnings.append(
                f"SteamCMD metadata fallback failed for DLC {dlc_id}: {steamcmd_err}"
            )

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


def _fetch_parent_appdetails(cleaned_appid: str, timeout_sec: int) -> dict[str, Any]:
    parent_url = f"{STEAM_STORE_APPDETAILS_URL}?appids={cleaned_appid}&l=english&cc=us"
    game_name = ""
    dlc_ids: list[str] = []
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
                            dlc_ids.append(sid)
        return {"game_name": game_name, "dlc_ids": dlc_ids, "error": None}
    except SteamStoreError as exc:
        return {"game_name": "", "dlc_ids": [], "error": str(exc)}


def _fetch_parent_steamcmd_info(
    cleaned_appid: str, platform: str, timeout_sec: int
) -> dict[str, Any]:
    info_url = STEAMCMD_NET_INFO_URL.format(appid=cleaned_appid)
    try:
        info_payload = _http_get_json(info_url, timeout_sec=timeout_sec)
        data_root = info_payload.get("data") if isinstance(info_payload, dict) else None
        app_node = data_root.get(cleaned_appid) if isinstance(data_root, dict) else None
        if not isinstance(app_node, dict):
            return {
                "depots_known": False,
                "game_name": "",
                "dlc_ids": [],
                "dlc_depots": {},
                "error": None,
            }
        common = usl.get_ci(app_node, "common")
        extended = usl.get_ci(app_node, "extended")
        game_name = str(usl.get_ci(common, "name", "") or "").strip()
        listofdlc_raw = str(usl.get_ci(extended, "listofdlc", "") or "")
        dlc_ids = list(usl._parse_appid_csv_tuple(listofdlc_raw))
        dlc_depots = usl.extract_dlc_depots_from_appinfo(
            app_node, branch="public", platform=platform, language=None
        )
        for dlc_id, depot_ids in dlc_depots.items():
            if depot_ids:
                dlc_ids.append(dlc_id)
        return {
            "depots_known": True,
            "game_name": game_name,
            "dlc_ids": dlc_ids,
            "dlc_depots": dlc_depots,
            "error": None,
        }
    except SteamStoreError as exc:
        return {
            "depots_known": False,
            "game_name": "",
            "dlc_ids": [],
            "dlc_depots": {},
            "error": str(exc),
        }


def _fetch_store_dlc_ajax_page(
    ajax_base: str, start_offset: int, timeout_sec: int
) -> tuple[dict[str, dict[str, Any]], int, bool]:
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
    ajax_payload = _http_get_json(
        f"{ajax_base}?{ajax_params}", timeout_sec=timeout_sec
    )
    if not isinstance(ajax_payload, dict):
        return {}, 0, False
    raw_html = ajax_payload.get("results_html") or ""
    parser = _SteamDlcAjaxParser()
    parser.feed(str(raw_html))
    parser.close()
    try:
        ajax_total = int(ajax_payload.get("total_count") or 0)
    except (TypeError, ValueError):
        ajax_total = 0
    return parser.items, ajax_total, True


def _fetch_store_dlc_ajax(cleaned_appid: str, timeout_sec: int) -> dict[str, Any]:
    ajax_base = STEAM_STORE_DLC_AJAX_URL.format(appid=cleaned_appid)
    page_items: list[dict[str, dict[str, Any]]] = []
    warnings: list[str] = []

    try:
        items0, ajax_total, valid0 = _fetch_store_dlc_ajax_page(ajax_base, 0, timeout_sec)
    except SteamStoreError as exc:
        return {
            "page_items": [],
            "warnings": [f"Steam Store DLC catalog unavailable: {exc}"],
            "source_error": str(exc),
        }

    if not valid0:
        return {"page_items": [], "warnings": [], "source_error": None}
    page_items.append(items0)

    if not items0 or (ajax_total and 100 >= ajax_total):
        return {"page_items": page_items, "warnings": warnings, "source_error": None}

    max_pages = 100
    if ajax_total > 200:
        def _safe_page(offset: int) -> tuple[dict[str, dict[str, Any]], bool, SteamStoreError | None]:
            try:
                items_n, _tot, valid_n = _fetch_store_dlc_ajax_page(ajax_base, offset, timeout_sec)
                return items_n, valid_n, None
            except SteamStoreError as exc:
                return {}, False, exc

        offsets = list(range(100, ajax_total, 100))
        if len(offsets) > max_pages:
            warnings.append(
                f"Steam Store DLC catalog truncated at {max_pages} pages ({max_pages * 100} entries)."
            )
            offsets = offsets[:max_pages]
        with ThreadPoolExecutor(max_workers=2) as pool:
            rem_pages = list(pool.map(_safe_page, offsets))
        for items_n, valid_n, err_n in rem_pages:
            if err_n is not None:
                warnings.append(f"Steam Store DLC catalog unavailable: {err_n}")
                break
            if not valid_n:
                break
            page_items.append(items_n)
            if not items_n:
                break
        return {"page_items": page_items, "warnings": warnings, "source_error": None}

    start_offset = 100
    pages_fetched = 1
    while pages_fetched < max_pages:
        try:
            items_n, total_n, valid_n = _fetch_store_dlc_ajax_page(
                ajax_base, start_offset, timeout_sec
            )
        except SteamStoreError as exc:
            warnings.append(f"Steam Store DLC catalog unavailable: {exc}")
            break
        if not valid_n:
            break
        page_items.append(items_n)
        pages_fetched += 1
        effective_total = total_n or ajax_total
        if not items_n or (effective_total and start_offset + 100 >= effective_total):
            break
        start_offset += 100
    else:
        warnings.append(
            f"Steam Store DLC catalog truncated at {max_pages} pages ({max_pages * 100} entries)."
        )

    return {"page_items": page_items, "warnings": warnings, "source_error": None}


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

    with ThreadPoolExecutor(max_workers=3) as pool:
        fut_parent = pool.submit(_fetch_parent_appdetails, cleaned_appid, timeout_sec)
        fut_steamcmd = pool.submit(
            _fetch_parent_steamcmd_info, cleaned_appid, platform, timeout_sec
        )
        fut_ajax = pool.submit(_fetch_store_dlc_ajax, cleaned_appid, timeout_sec)

        src_parent = fut_parent.result()
        src_steamcmd = fut_steamcmd.result()
        src_ajax = fut_ajax.result()

    # Merge Source 1: Steam Store appdetails for parent app
    game_name = src_parent["game_name"]
    for sid in src_parent["dlc_ids"]:
        _ensure_dlc_candidate(candidates, sid)
    if src_parent["error"] is not None:
        source_errors.append(src_parent["error"])
        warnings.append(f"Steam Store appdetails unavailable: {src_parent['error']}")

    # Merge Source 2: api.steamcmd.net for extended listofdlc + platform DLC depots
    depots_known = bool(src_steamcmd["depots_known"])
    dlc_depots: dict[str, frozenset[str]] = src_steamcmd["dlc_depots"]
    if not game_name:
        game_name = src_steamcmd["game_name"]
    for dlc_id in src_steamcmd["dlc_ids"]:
        _ensure_dlc_candidate(candidates, dlc_id)
    if src_steamcmd["error"] is not None:
        source_errors.append(src_steamcmd["error"])
        warnings.append(f"SteamCMD appinfo mirror unavailable: {src_steamcmd['error']}")

    # Merge Source 3: Store DLC AJAX endpoint
    if src_ajax["source_error"] is not None:
        source_errors.append(src_ajax["source_error"])
    warnings.extend(src_ajax["warnings"])
    for items_map in src_ajax["page_items"]:
        for dlc_id, parsed_dlc in items_map.items():
            _merge_dlc_candidate(
                candidates,
                dlc_id,
                name=parsed_dlc["name"],
                price=parsed_dlc["price"],
                is_free=parsed_dlc["is_free"],
            )

    if len(source_errors) == 3:
        raise SteamStoreError(
            f"All Steam Store DLC sources failed for AppID {cleaned_appid}: {source_errors[0]}"
        )

    if depots_known:
        for dlc_id, cand in candidates.items():
            cand["has_windows_depot"] = bool(dlc_depots.get(dlc_id))

    store_host_down = bool(src_parent["error"] and src_ajax["source_error"])

    if candidates:
        if store_host_down:
            for cand in candidates.values():
                if cand["is_free"] is None:
                    cand["store_missing"] = True
        else:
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


def _extract_parent_appid_from_node(appid: str, app_node: dict[str, Any]) -> str | None:
    common = usl.get_ci(app_node, "common")
    extended = usl.get_ci(app_node, "extended")
    dlcfor = str(usl.get_ci(extended, "dlcforappid", "") or "").strip()
    if _is_positive_int_id(dlcfor) and dlcfor != appid:
        return dlcfor
    app_type = str(usl.get_ci(common, "type", "") or "").strip().lower()
    common_parent = str(usl.get_ci(common, "parent", "") or "").strip()
    if app_type == "dlc" and _is_positive_int_id(common_parent) and common_parent != appid:
        return common_parent
    return None


def fetch_steam_game_branches(
    appid: str,
    *,
    timeout_sec: int = 12,
) -> dict[str, Any]:
    """
    Fetch available depot branches and build IDs for a Steam AppID via `api.steamcmd.net`.
    If `appid` is a DLC with no branches of its own, automatically resolves to its parent AppID.
    """
    cleaned_appid = str(appid or "").strip()
    if not _is_positive_int_id(cleaned_appid):
        raise ValueError(
            f"Invalid Steam AppID '{appid}': must be a positive integer."
        )

    def _fetch_node(target_id: str) -> dict[str, Any]:
        url = STEAMCMD_NET_INFO_URL.format(appid=target_id)
        payload = _http_get_json(url, timeout_sec=timeout_sec)
        data_root = payload.get("data") if isinstance(payload, dict) else None
        node = data_root.get(target_id) if isinstance(data_root, dict) else None
        if not isinstance(node, dict):
            raise SteamStoreError(
                f"Steam appinfo mirror returned no metadata for AppID {target_id}."
            )
        return node

    resolved_appid = cleaned_appid
    app_node = _fetch_node(cleaned_appid)
    branches = usl.extract_branches_from_appinfo(app_node)
    warnings: list[str] = []

    if not branches:
        parent_id = _extract_parent_appid_from_node(cleaned_appid, app_node)
        if parent_id:
            try:
                parent_node = _fetch_node(parent_id)
            except SteamStoreError as exc:
                warnings.append(
                    f"Parent AppID {parent_id} branch lookup failed: {exc}"
                )
            else:
                resolved_appid = parent_id
                app_node = parent_node
                branches = usl.extract_branches_from_appinfo(app_node)
                warnings.append(
                    f"AppID {cleaned_appid} is a DLC for parent AppID {parent_id}; "
                    f"showing branches for {parent_id}."
                )

    common = usl.get_ci(app_node, "common")
    game_name = str(usl.get_ci(common, "name", "") or "").strip()
    if not game_name:
        parent_details = _fetch_parent_appdetails(resolved_appid, timeout_sec)
        game_name = parent_details.get("game_name") or ""

    formatted_branches = [
        {
            "name": b["name"],
            "buildid": b.get("buildid"),
            "description": b.get("description") or "",
            "timeupdated": b.get("timeupdated"),
            "updated_utc": usl._format_branch_updated_utc(b.get("timeupdated")),
            "pwdrequired": bool(b.get("pwdrequired")),
        }
        for b in branches
    ]

    app_info = usl.parse_remote_appinfo(
        resolved_appid,
        app_node,
        "public",
        "windows",
        "webapi",
    )
    requires_language = bool(app_info.requires_language)
    languages = list(app_info.available_languages())

    return {
        "appid": cleaned_appid,
        "resolved_appid": resolved_appid,
        "game_name": game_name or f"App {resolved_appid}",
        "source": "webapi",
        "branches": formatted_branches,
        "languages": languages,
        "requires_language": requires_language,
        "language_depots": usl.extract_language_depots(app_info),
        "warnings": warnings,
    }
