#!/usr/bin/env python3
"""Unit tests for steamcmd/steam_store.py."""

from __future__ import annotations

import gzip
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import ssl
import sys
import threading
import unittest
from unittest.mock import MagicMock, patch

STEAMCMD_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(STEAMCMD_DIR))
import steam_store as ss


class TestSteamStore(unittest.TestCase):
    def test_search_results_parser_handles_free_paid_discounts_and_filters_bundles(self) -> None:
        html_snippet = """
        <a href="https://store.steampowered.com/app/570/" data-ds-appid="570" class="search_result_row ds_collapse_flag">
            <div class="col search_capsule"><img src="https://example.com/570.jpg"></div>
            <div class="responsive_search_name_combined">
                <div class="col search_name ellipsis"><span class="title">Dota 2 &amp; Knuckles</span></div>
                <div class="col search_released responsive_secondrow">9 Jul, 2013</div>
                <div class="col search_reviewscore responsive_secondrow">
                    <span class="search_review_summary positive" data-tooltip-html="Very Positive&lt;br&gt;82% of the 2,100,000 user reviews for this game are positive."></span>
                </div>
                <div class="col search_price_discount_combined responsive_secondrow" data-price-final="0">
                    <div class="col search_price responsive_secondrow">Free To Play</div>
                </div>
            </div>
        </a>
        <a href="https://store.steampowered.com/bundle/999/" data-ds-bundleid="999" data-ds-appid="730" class="search_result_row">
            <span class="title">Should Skip Bundle</span>
        </a>
        <a href="https://store.steampowered.com/sub/123/" data-ds-appid="10,20" class="search_result_row">
            <span class="title">Should Skip Multi-App Package</span>
        </a>
        <a href="https://store.steampowered.com/app/440/" data-ds-appid="440" class="search_result_row">
            <span class="title">Team Fortress 2</span>
            <div class="col search_released">10 Oct, 2007</div>
            <div class="col search_price_discount_combined" data-price-final="999">
                <div class="col search_price discounted">
                    <span class="discount_original_price">$19.99</span>
                    <span class="discount_final_price">$9.99</span>
                </div>
            </div>
        </a>
        <a href="https://store.steampowered.com/app/570/" data-ds-appid="570" class="search_result_row">
            <span class="title">Dota 2 Duplicate</span>
        </a>
        """
        parser = ss._SteamSearchResultsParser(default_free=True)
        parser.feed(html_snippet)
        parser.close()

        self.assertEqual(len(parser.items), 2)
        first, second = parser.items
        self.assertEqual(first["appid"], "570")
        self.assertEqual(first["name"], "Dota 2 & Knuckles")
        self.assertEqual(first["price"], "Free")
        self.assertTrue(first["is_free"])
        self.assertEqual(first["release_date"], "9 Jul, 2013")
        self.assertEqual(first["review_summary"], "Very Positive (82%)")

        self.assertEqual(second["appid"], "440")
        self.assertFalse(second["is_free"])
        self.assertEqual(second["price"], "$9.99")

    def test_browse_steam_games_filters_pagination_and_fallback(self) -> None:
        captured_urls: list[str] = []

        def fake_get(url: str, timeout_sec: int = 12):
            captured_urls.append(url)
            return {
                "success": 1,
                "total_count": 60,
                "results_html": (
                    '<a data-ds-appid="730" class="search_result_row">'
                    '<span class="title">Counter-Strike 2</span>'
                    '<div class="search_price" data-price-final="0">Free To Play</div></a>'
                    '<a data-ds-appid="9999" class="search_result_row">'
                    '<span class="title">Paid Leak</span>'
                    '<div class="search_price" data-price-final="1499">$14.99</div></a>'
                ),
            }

        with patch.object(ss, "_http_get_json", side_effect=fake_get):
            res = ss.browse_steam_games(
                query="counter",
                free_only=True,
                sort="reviews",
                tag="fps",
                start=25,
                count=25,
            )

        self.assertIn("maxprice=free", captured_urls[0])
        self.assertIn("sort_by=Reviews_DESC", captured_urls[0])
        self.assertIn("tags=1663", captured_urls[0])
        self.assertIn("start=25", captured_urls[0])
        self.assertIn("term=counter", captured_urls[0])
        self.assertEqual(len(res["items"]), 1)
        self.assertEqual(res["items"][0]["appid"], "730")
        self.assertEqual(res["total_count"], 60)
        self.assertTrue(res["has_more"])

        # Fallback to storesearch when /search/results fails for non-empty query
        with (
            patch.object(ss, "_http_get_json", side_effect=ss.SteamStoreError("HTTP 503")),
            patch.object(
                ss,
                "search_steam_store_simple",
                return_value=[
                    {"appid": "570", "name": "Dota 2", "price": "Free", "is_free": True},
                    {"appid": "10", "name": "Paid Game", "price": "9.99 USD", "is_free": False},
                ],
            ),
        ):
            fb = ss.browse_steam_games(query="dota", free_only=True)
        self.assertEqual([it["appid"] for it in fb["items"]], ["570"])
        self.assertFalse(fb["has_more"])

        # Empty browse query must propagate SteamStoreError without storesearch fallback
        with patch.object(ss, "_http_get_json", side_effect=ss.SteamStoreError("HTTP 429")):
            with self.assertRaises(ss.SteamStoreError):
                ss.browse_steam_games(query="", free_only=True)

        with self.assertRaises(ValueError):
            ss.browse_steam_games(sort="bogus")
        with self.assertRaises(ValueError):
            ss.browse_steam_games(tag="nonexistent_tag")

    def test_fetch_steam_game_dlcs_multi_source_accuracy(self) -> None:
        def fake_get(url: str, timeout_sec: int = 12):
            # Source 1: appdetails parent
            if "appids=570&l=english" in url:
                return {
                    "570": {
                        "success": True,
                        "data": {
                            "name": "Dota 2",
                            "dlc": [1001, 1002, 1003, 1004, 1005],
                        },
                    }
                }
            # Source 2: api.steamcmd.net parent (includes hidden optionaldlc 476580)
            if "api.steamcmd.net/v1/info/570" in url:
                return {
                    "data": {
                        "570": {
                            "common": {"name": "Dota 2"},
                            "extended": {"listofdlc": "1001,1002,1003,1004,1005,476580"},
                            "depots": {
                                "476581": {
                                    "dlcappid": "476580",
                                    "config": {"oslist": "windows"},
                                    "manifests": {"public": {"gid": "1"}},
                                },
                                "10021": {
                                    "dlcappid": "1002",
                                    "config": {"oslist": "windows"},
                                    "manifests": {"public": {"gid": "2"}},
                                },
                            },
                        }
                    }
                }
            # Source 3: Store DLC AJAX page
            if "ajaxgetfilteredrecommendations" in url:
                return {
                    "success": 1,
                    "total_count": 2,
                    "results_html": (
                        '<div class="recommendation" data-ds-appid="1001">'
                        '<a class="recommendation_link" title="Free Soundtrack"></a>'
                        '<div class="game_purchase_price" data-price-final="0">Free</div></div>'
                        '<div class="recommendation" data-ds-appid="1002">'
                        '<span class="recommendation_title">Paid Arcana Pack</span>'
                        '<div class="discount_block" data-price-final="2999">'
                        '<div class="discount_final_price">$29.99</div></div></div>'
                    ),
                }
            # Step 4: Batch filters=price_overview for unresolved candidates (1003, 1004, 1005, 476580)
            if "filters=price_overview" in url:
                return {
                    "1003": {"success": True, "data": {}},  # might be free -> needs basic
                    "1004": {"success": True, "data": {}},  # bundle-only paid -> must be rejected by basic!
                    "1005": {
                        "success": True,
                        "data": {
                            "price_overview": {
                                "currency": "USD",
                                "initial": 999,
                                "final": 999,
                                "final_formatted": "$9.99",
                            }
                        },
                    },
                    "476580": {"success": False},  # store missing -> needs api.steamcmd.net fallback
                }
            # Step 5: Single basic lookups
            if "appids=1003&filters=basic" in url:
                return {
                    "1003": {
                        "success": True,
                        "data": {
                            "name": "Free Linux Audio DLC",
                            "is_free": True,
                            "platforms": {"windows": False, "linux": True},
                        },
                    }
                }
            if "appids=1004&filters=basic" in url:
                return {
                    "1004": {
                        "success": True,
                        "data": {
                            "name": "Deluxe Edition Bonus (Bundle Only)",
                            "is_free": False,
                            "platforms": {"windows": True},
                        },
                    }
                }
            # Step 5 fallback: api.steamcmd.net for 476580
            if "api.steamcmd.net/v1/info/476580" in url:
                return {
                    "data": {
                        "476580": {
                            "common": {"name": "Dota 2 - Vulkan support", "oslist": "windows"},
                            "extended": {"optionaldlc": "1"},
                        }
                    }
                }
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(ss, "_http_get_json", side_effect=fake_get):
            res_free = ss.fetch_steam_game_dlcs(
                "570",
                free_only=True,
                installed_dlcs=["1001"],
            )

        self.assertEqual(res_free["game_name"], "Dota 2")
        self.assertEqual(res_free["total_dlc_count"], 6)
        self.assertEqual(res_free["free_dlc_count"], 3)
        self.assertEqual(res_free["paid_dlc_count"], 3)  # 1002, 1004, 1005
        # Sorted: compatible uninstalled free DLC (476580) first, non-Windows/no-depot free (1003) next, installed (1001) last
        self.assertEqual([d["appid"] for d in res_free["dlcs"]], ["476580", "1003", "1001"])
        d_vulkan = res_free["dlcs"][0]
        self.assertTrue(d_vulkan["is_optional_dlc"])
        self.assertTrue(d_vulkan["has_windows_depot"])
        self.assertFalse(d_vulkan["installed"])
        self.assertFalse(res_free["dlcs"][1]["windows_supported"])
        self.assertTrue(res_free["dlcs"][2]["installed"])

        # Showing paid DLCs includes 1002, 1004, 1005 too
        with patch.object(ss, "_http_get_json", side_effect=fake_get):
            res_all = ss.fetch_steam_game_dlcs("570", free_only=False)
        self.assertEqual(len(res_all["dlcs"]), 6)
        by_id = {d["appid"]: d for d in res_all["dlcs"]}
        self.assertEqual(by_id["1004"]["price"], "Paid / Bundle only")
        self.assertFalse(by_id["1004"]["is_free"])
        self.assertEqual(by_id["1005"]["price"], "$9.99")

    def test_fetch_steam_game_dlcs_truncation_and_total_failure(self) -> None:
        with patch.object(ss, "_http_get_json", side_effect=ss.SteamStoreError("offline")):
            with self.assertRaises(ss.SteamStoreError):
                ss.fetch_steam_game_dlcs("570")

        def fake_truncated(url: str, timeout_sec: int = 12):
            if "appids=730&l=english" in url:
                return {"730": {"success": True, "data": {"name": "CS2", "dlc": [10, 20, 30]}}}
            if "api.steamcmd.net/v1/info/730" in url:
                raise ss.SteamStoreError("mirror down")
            if "ajaxgetfilteredrecommendations" in url:
                return {"success": 1, "total_count": 0, "results_html": ""}
            if "filters=price_overview" in url:
                return {
                    "10": {"success": True, "data": {}},
                    "20": {"success": True, "data": {}},
                    "30": {"success": True, "data": {}},
                }
            if "filters=basic" in url:
                aid = url.split("appids=")[1].split("&")[0]
                return {"success": False} if aid == "999" else {
                    aid: {"success": True, "data": {"name": f"DLC {aid}", "is_free": True}}
                }
            raise AssertionError(url)

        with patch.object(ss, "_http_get_json", side_effect=fake_truncated):
            res = ss.fetch_steam_game_dlcs("730", free_only=True, max_detail_lookups=1)
        self.assertTrue(res["truncated_lookups"])
        self.assertEqual(len(res["dlcs"]), 1)
        self.assertEqual(res["dlcs"][0]["appid"], "10")

    def test_fetch_steam_game_dlcs_parallel_and_store_early_stop(self) -> None:
        active_lock = threading.Lock()
        active_now = 0
        max_concurrent = 0
        basic_calls: list[str] = []

        def fake_parallel(url: str, timeout_sec: int = 12):
            nonlocal active_now, max_concurrent
            with active_lock:
                active_now += 1
                max_concurrent = max(max_concurrent, active_now)
            try:
                # Hold briefly so concurrent calls overlap across threads.
                threading.Event().wait(0.03)
                if "appids=900&l=english" in url:
                    return {
                        "900": {
                            "success": True,
                            "data": {"name": "Big Game", "dlc": list(range(1, 61))},
                        }
                    }
                if "api.steamcmd.net/v1/info/900" in url:
                    return {
                        "data": {
                            "900": {
                                "common": {"name": "Big Game"},
                                "extended": {"listofdlc": "1,2,3,999"},
                                "depots": {
                                    "9991": {
                                        "dlcappid": "999",
                                        "config": {"oslist": "windows"},
                                        "manifests": {"public": {"gid": "1"}},
                                    }
                                },
                            }
                        }
                    }
                if "ajaxgetfilteredrecommendations" in url:
                    if "start=0" in url:
                        return {
                            "success": 1,
                            "total_count": 210,
                            "results_html": (
                                '<div class="recommendation" data-ds-appid="1">'
                                '<span class="recommendation_title">AJAX DLC 1</span>'
                                '<div class="price" data-price-final="0">Free</div></div>'
                            ),
                        }
                    if "start=100" in url:
                        return {
                            "success": 1,
                            "total_count": 210,
                            "results_html": (
                                '<div class="recommendation" data-ds-appid="2">'
                                '<span class="recommendation_title">AJAX DLC 2</span>'
                                '<div class="price" data-price-final="499">$4.99</div></div>'
                            ),
                        }
                    if "start=200" in url:
                        return {
                            "success": 1,
                            "total_count": 210,
                            "results_html": (
                                '<div class="recommendation" data-ds-appid="3">'
                                '<span class="recommendation_title">AJAX DLC 3</span>'
                                '<div class="price" data-price-final="0">Free</div></div>'
                            ),
                        }
                if "filters=price_overview" in url:
                    appids_csv = url.split("appids=")[1].split("&")[0]
                    out = {}
                    for aid in appids_csv.split(","):
                        if aid == "999":
                            out[aid] = {"success": False}
                        elif int(aid) <= 6:
                            out[aid] = {"success": True, "data": {}}
                        else:
                            out[aid] = {
                                "success": True,
                                "data": {
                                    "price_overview": {
                                        "currency": "USD",
                                        "final": 199,
                                        "final_formatted": "$1.99",
                                    }
                                },
                            }
                    return out
                if "filters=basic" in url:
                    aid = url.split("appids=")[1].split("&")[0]
                    with active_lock:
                        basic_calls.append(aid)
                    if aid == "4":
                        raise ss.SteamStoreError(
                            "Steam Store rate-limited the request (HTTP 429); wait a moment and try again."
                        )
                    return {
                        aid: {
                            "success": True,
                            "data": {
                                "name": f"Basic DLC {aid}",
                                "is_free": True,
                                "platforms": {"windows": True},
                            },
                        }
                    }
                if "api.steamcmd.net/v1/info/999" in url:
                    return {
                        "data": {
                            "999": {
                                "common": {"name": "Hidden Depot DLC", "oslist": "windows"},
                                "extended": {"optionaldlc": "1"},
                            }
                        }
                    }
                raise AssertionError(f"Unexpected URL: {url}")
            finally:
                with active_lock:
                    active_now -= 1

        with patch.object(ss, "_http_get_json", side_effect=fake_parallel):
            res = ss.fetch_steam_game_dlcs("900", free_only=False)

        self.assertGreaterEqual(max_concurrent, 2)
        self.assertEqual(res["total_dlc_count"], 61)
        by_id = {d["appid"]: d for d in res["dlcs"]}
        self.assertEqual(by_id["1"]["name"], "AJAX DLC 1")
        self.assertEqual(by_id["2"]["price"], "$4.99")
        self.assertEqual(by_id["3"]["name"], "AJAX DLC 3")
        # Even though Steam Store returned HTTP 429 on 4, store_missing SteamCMD item 999 still resolved.
        self.assertEqual(by_id["999"]["name"], "Hidden Depot DLC")
        self.assertTrue(by_id["999"]["is_free"])
        early_stop_warnings = [w for w in res["warnings"] if "stopped early" in w]
        self.assertEqual(len(early_stop_warnings), 1)
        self.assertIn("4", basic_calls)

    def test_http_get_json_keepalive_gzip_redirect_stale_retry_and_errors(self) -> None:
        ss._HTTP_POOL.close_all()
        self.addCleanup(ss._HTTP_POOL.close_all)

        req_lock = threading.Lock()
        state = {
            "accepted_sockets": set(),
            "stale_once_dropped": False,
        }

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                with req_lock:
                    state["accepted_sockets"].add(self.connection.fileno())
                if self.path == "/gzip":
                    payload = gzip.compress(json.dumps({"ok": True, "kind": "gzip"}).encode("utf-8"))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/target")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/target":
                    payload = json.dumps({"redirected": True}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if self.path == "/drop-next":
                    with req_lock:
                        if not state["stale_once_dropped"]:
                            state["stale_once_dropped"] = True
                            # Close connection silently without sending HTTP response to simulate idle server drop.
                            self.close_connection = True
                            return
                    payload = json.dumps({"recovered": True}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if self.path == "/rate-limit":
                    self.send_response(429)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        base = f"http://127.0.0.1:{server.server_port}"
        with patch.object(ss.urllib.request, "getproxies", return_value={}):
            r1 = ss._http_get_json(f"{base}/gzip", timeout_sec=5)
            r2 = ss._http_get_json(f"{base}/redirect", timeout_sec=5)
            self.assertEqual(r1, {"ok": True, "kind": "gzip"})
            self.assertEqual(r2, {"redirected": True})
            # Redirect responses are closed rather than pooled, so /target may use a
            # fresh socket while the pool still serves subsequent keep-alive requests.
            self.assertGreaterEqual(len(state["accepted_sockets"]), 1)

            # Server drops the pooled socket on first /drop-next; pool retries once transparently.
            r3 = ss._http_get_json(f"{base}/drop-next", timeout_sec=5)
            self.assertEqual(r3, {"recovered": True})

            with self.assertRaises(ss.SteamStoreError) as ctx_429:
                ss._http_get_json(f"{base}/rate-limit", timeout_sec=5)
            self.assertIn("429", str(ctx_429.exception))

            with self.assertRaises(ss.SteamStoreError) as ctx_500:
                ss._http_get_json(f"{base}/err", timeout_sec=5)
            self.assertIn("500", str(ctx_500.exception))

    def test_fetch_steam_game_dlcs_falls_back_to_steamcmd_when_store_times_out(self) -> None:
        batch_called = False

        def fake_store_down(url: str, timeout_sec: int = 12):
            nonlocal batch_called
            if "store.steampowered.com" in url:
                if "filters=price_overview" in url:
                    batch_called = True
                raise ss.SteamStoreError(
                    "Steam Store request failed: The handshake operation timed out"
                )
            if "api.steamcmd.net/v1/info/570" in url:
                return {
                    "data": {
                        "570": {
                            "common": {"name": "Dota 2"},
                            "extended": {"listofdlc": "476580,9999"},
                            "depots": {
                                "476581": {
                                    "dlcappid": "476580",
                                    "config": {"oslist": "windows"},
                                    "manifests": {"public": {"gid": "1"}},
                                }
                            },
                        }
                    }
                }
            if "api.steamcmd.net/v1/info/476580" in url:
                return {
                    "data": {
                        "476580": {
                            "common": {"name": "Dota 2 - Vulkan support", "oslist": "windows"},
                            "extended": {"optionaldlc": "1"},
                        }
                    }
                }
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(ss, "_http_get_json", side_effect=fake_store_down):
            res = ss.fetch_steam_game_dlcs("570", free_only=True)

        self.assertFalse(batch_called)
        self.assertEqual(res["game_name"], "Dota 2")
        self.assertEqual([d["appid"] for d in res["dlcs"]], ["476580"])
        self.assertTrue(res["dlcs"][0]["is_free"])
        self.assertEqual(len(res["warnings"]), 2)

        # Also verify fallback if only batch price_overview fails after partial discovery.
        def fake_batch_fails(url: str, timeout_sec: int = 12):
            if "appids=570&l=english" in url:
                raise ss.SteamStoreError("timeout")
            if "ajaxgetfilteredrecommendations" in url:
                return {"success": 1, "total_count": 0, "results_html": ""}
            if "filters=price_overview" in url:
                raise ss.SteamStoreError("timeout")
            return fake_store_down(url, timeout_sec=timeout_sec)

        with patch.object(ss, "_http_get_json", side_effect=fake_batch_fails):
            res2 = ss.fetch_steam_game_dlcs("570", free_only=True)

        self.assertEqual([d["appid"] for d in res2["dlcs"]], ["476580"])
        self.assertTrue(any("batch check incomplete" in w for w in res2["warnings"]))

    def test_pooled_https_connection_falls_back_to_ipv4_on_tls_handshake_timeout(self) -> None:
        fake_addrs = [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ]
        attempts: list[tuple[int, float]] = []
        mock_v4_sock = MagicMock()

        def fake_wrap(info, timeout, _src, _ctx, _host):
            attempts.append((info[0], float(timeout)))
            if info[0] == socket.AF_INET6:
                raise TimeoutError("_ssl.c:1109: The handshake operation timed out")
            return mock_v4_sock

        conn = ss._PooledHTTPSConnection("store.steampowered.com", 443, timeout=12)
        with (
            patch.object(ss.socket, "getaddrinfo", return_value=fake_addrs),
            patch.object(ss, "_connect_and_wrap_tls", side_effect=fake_wrap),
        ):
            conn.connect()

        self.assertIs(conn.sock, mock_v4_sock)
        self.assertEqual(attempts[0], (socket.AF_INET6, 2.0))
        self.assertEqual(attempts[1][0], socket.AF_INET)
        self.assertGreater(attempts[1][1], 0.0)
        self.assertLessEqual(attempts[1][1], 4.0)
        mock_v4_sock.settimeout.assert_called_with(12)

        # Real certificate verification error must not be swallowed for IPv4 fallback.
        conn2 = ss._PooledHTTPSConnection("store.steampowered.com", 443, timeout=12)
        with (
            patch.object(ss.socket, "getaddrinfo", return_value=fake_addrs),
            patch.object(
                ss,
                "_connect_and_wrap_tls",
                side_effect=ssl.SSLCertVerificationError("bad cert"),
            ),
        ):
            with self.assertRaises(ssl.SSLCertVerificationError):
                conn2.connect()

    def test_create_https_ssl_context_sets_alpn_http11(self) -> None:
        with patch.object(ss.ssl, "create_default_context", return_value=MagicMock()) as mock_mk:
            with patch.object(ss.ssl, "HAS_ALPN", True, create=True):
                ctx = ss._create_https_ssl_context()
        mock_mk.assert_called_once()
        ctx.set_alpn_protocols.assert_called_once_with(["http/1.1"])

    def test_fetch_steam_game_branches_sorting_dlc_redirect_and_errors(self) -> None:
        with self.assertRaises(ValueError):
            ss.fetch_steam_game_branches("abc")

        def fake_get(url: str, timeout_sec: int = 12):
            if "api.steamcmd.net/v1/info/570" in url:
                return {
                    "data": {
                        "570": {
                            "common": {"name": "Dota 2", "type": "Game"},
                            "depots": {
                                "branches": {
                                    "legacy": {
                                        "buildid": 20000000,
                                        "description": "Legacy build",
                                        "pwdrequired": "1",
                                        "timeupdated": "1700000000",
                                    },
                                    "beta": {
                                        "buildid": "27219000",
                                        "description": "Public Beta",
                                        "timeupdated": "1760100000",
                                    },
                                    "public": {
                                        "buildid": "27217480",
                                        "timeupdated": "1760000000",
                                    },
                                }
                            },
                        }
                    }
                }
            if "api.steamcmd.net/v1/info/476580" in url:
                return {
                    "data": {
                        "476580": {
                            "common": {"name": "Dota 2 - Vulkan support", "type": "DLC", "parent": "570"},
                            "extended": {"dlcforappid": "570", "optionaldlc": "1"},
                        }
                    }
                }
            if "api.steamcmd.net/v1/info/999999" in url:
                return {"data": {}}
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.object(ss, "_http_get_json", side_effect=fake_get):
            res = ss.fetch_steam_game_branches("570")
        self.assertEqual(res["appid"], "570")
        self.assertEqual(res["resolved_appid"], "570")
        self.assertEqual(res["game_name"], "Dota 2")
        self.assertEqual([b["name"] for b in res["branches"]], ["public", "beta", "legacy"])
        self.assertEqual(res["branches"][0]["buildid"], "27217480")
        self.assertIn("UTC", res["branches"][0]["updated_utc"])
        self.assertTrue(res["branches"][2]["pwdrequired"])
        self.assertEqual(res["warnings"], [])

        # DLC AppID transparently resolves parent AppID branches
        with patch.object(ss, "_http_get_json", side_effect=fake_get):
            dlc_res = ss.fetch_steam_game_branches("476580")
        self.assertEqual(dlc_res["appid"], "476580")
        self.assertEqual(dlc_res["resolved_appid"], "570")
        self.assertEqual(dlc_res["game_name"], "Dota 2")
        self.assertEqual([b["name"] for b in dlc_res["branches"]], ["public", "beta", "legacy"])
        self.assertTrue(any("parent AppID 570" in w for w in dlc_res["warnings"]))

        with patch.object(ss, "_http_get_json", side_effect=fake_get):
            with self.assertRaises(ss.SteamStoreError):
                ss.fetch_steam_game_branches("999999")

    def test_fetch_steam_game_branches_extracts_language_requirements(self) -> None:
        def fake_get(url: str, timeout_sec: int = 12):
            if "4125930" in url:
                return {
                    "data": {
                        "4125930": {
                            "common": {
                                "name": "Punishing: Gray Raven",
                                "oslist": "windows",
                                "baselanguages": "english,koreana,tchinese,japanese",
                            },
                            "depots": {
                                "branches": {"public": {"buildid": "26260993"}},
                                "4125931": {"config": {"oslist": "windows", "language": "english"}},
                                "4125932": {"config": {"oslist": "windows", "language": "tchinese"}},
                            },
                        }
                    }
                }
            raise AssertionError(url)

        with patch.object(ss, "_http_get_json", side_effect=fake_get):
            res = ss.fetch_steam_game_branches("4125930")
        self.assertTrue(res["requires_language"])
        self.assertEqual(res["languages"], ["english", "tchinese", "koreana", "japanese"])

    def test_http_get_json_via_urllib_wraps_http_exception(self) -> None:
        with patch.object(
            ss.urllib.request,
            "urlopen",
            side_effect=http.client.IncompleteRead(b"partial"),
        ):
            with self.assertRaises(ss.SteamStoreError):
                ss._http_get_json_via_urllib(
                    "https://store.steampowered.com/api/appdetails?appids=570",
                    timeout_sec=5,
                )

    def test_browse_steam_games_unsuccessful_payload_raises_or_falls_back(self) -> None:
        with patch.object(ss, "_http_get_json", return_value={"success": False}):
            with self.assertRaises(ss.SteamStoreError):
                ss.browse_steam_games(query="")

        with (
            patch.object(ss, "_http_get_json", return_value={"success": 0}),
            patch.object(
                ss,
                "search_steam_store_simple",
                return_value=[{"appid": "570", "name": "Dota 2", "price": "Free", "is_free": True}],
            ) as mock_simple,
        ):
            res = ss.browse_steam_games(query="dota")
        mock_simple.assert_called_once()
        self.assertEqual(len(res["items"]), 1)
        self.assertEqual(res["items"][0]["appid"], "570")

    def test_lookup_single_dlc_detail_non_dict_data_falls_back_to_steamcmd(self) -> None:
        def fake_get(url: str, timeout_sec: int = 12):
            if "store.steampowered.com" in url:
                return {"12345": {"success": True, "data": []}}
            if "api.steamcmd.net" in url:
                return {
                    "data": {
                        "12345": {
                            "common": {"name": "Fallback DLC", "oslist": "windows", "isfreeapp": "1"}
                        }
                    }
                }
            raise AssertionError(url)

        with patch.object(ss, "_http_get_json", side_effect=fake_get):
            updates, store_err, steamcmd_err = ss._lookup_single_dlc_detail(
                "12345",
                store_missing=False,
                has_windows_depot=True,
                current_name="",
                current_is_free=None,
                target_os="windows",
                timeout_sec=5,
                store_stop_event=threading.Event(),
                store_sem=threading.Semaphore(1),
            )
        self.assertIsNone(store_err)
        self.assertIsNone(steamcmd_err)
        self.assertTrue(updates.get("store_missing"))
        self.assertEqual(updates.get("name"), "Fallback DLC")
        self.assertTrue(updates.get("is_free"))

    def test_redirect_closes_unclosed_response_instead_of_pooling(self) -> None:
        redirect_resp = MagicMock()
        redirect_resp.status = 302
        redirect_resp.will_close = False
        redirect_resp.isclosed.return_value = False
        redirect_resp.getheader.side_effect = lambda name, default=None: (
            "https://store.steampowered.com/final" if name == "Location" else ""
        )
        redirect_resp.read.return_value = b"x" * 65536

        ok_resp = MagicMock()
        ok_resp.status = 200
        ok_resp.will_close = False
        ok_resp.isclosed.return_value = True
        ok_resp.getheader.return_value = ""
        ok_resp.read.return_value = b'{"ok": true}'

        conn1 = MagicMock()
        conn1.getresponse.return_value = redirect_resp
        conn2 = MagicMock()
        conn2.getresponse.return_value = ok_resp

        with (
            patch.object(ss, "_get_proxies_cached", return_value={}),
            patch.object(
                ss._HTTP_POOL,
                "acquire",
                side_effect=[(conn1, False), (conn2, False)],
            ),
            patch.object(ss._HTTP_POOL, "release") as mock_release,
            patch.object(ss, "_close_quietly") as mock_close,
        ):
            out = ss._http_get_json("https://store.steampowered.com/start")

        self.assertEqual(out, {"ok": True})
        mock_close.assert_any_call(conn1)
        released_conns = [call.args[3] for call in mock_release.call_args_list]
        self.assertNotIn(conn1, released_conns)
        self.assertIn(conn2, released_conns)

    def test_non_integer_final_price_handled_gracefully(self) -> None:
        with patch.object(
            ss,
            "_http_get_json",
            return_value={
                "items": [{"id": 570, "name": "Dota 2", "price": {"final": "N/A", "currency": "USD"}}]
            },
        ):
            items = ss.search_steam_store_simple("dota")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["price"], "Free / Unknown")
        self.assertIsNone(items[0]["is_free"])

        candidates = ss._ensure_dlc_candidate({}, "999")
        cands = {"999": candidates}
        ss._apply_batch_price_payload(
            cands,
            ["999"],
            {"999": {"success": True, "data": {"price_overview": {"final": "bad"}}}},
        )
        self.assertTrue(cands["999"]["needs_basic"])

    def test_fetch_parent_steamcmd_info_non_english_windows_dlc(self) -> None:
        payload = {
            "data": {
                "730": {
                    "common": {"name": "Base Game"},
                    "extended": {"listofdlc": "7301"},
                    "depots": {
                        "1001": {
                            "dlcappid": "7301",
                            "config": {"oslist": "windows", "language": "japanese"},
                            "manifests": {"public": {"gid": "1"}},
                        }
                    },
                }
            }
        }
        with patch.object(ss, "_http_get_json", return_value=payload):
            info = ss._fetch_parent_steamcmd_info("730", "windows", 10)
        self.assertTrue(info["depots_known"])
        self.assertEqual(info["dlc_depots"], {"7301": frozenset({"1001"})})


    def test_fetch_store_dlc_ajax_paginates_past_300_entries(self) -> None:
        offsets: list[int] = []

        def fake_page(base: str, offset: int, timeout_sec: int):
            offsets.append(offset)
            return {str(offset): {"name": f"dlc-{offset}"}}, 350, True

        with patch.object(ss, "_fetch_store_dlc_ajax_page", side_effect=fake_page):
            res = ss._fetch_store_dlc_ajax("730", 5)
        self.assertEqual(sorted(offsets), [0, 100, 200, 300])
        self.assertEqual(len(res["page_items"]), 4)
        self.assertEqual(res["warnings"], [])


if __name__ == "__main__":
    unittest.main()
