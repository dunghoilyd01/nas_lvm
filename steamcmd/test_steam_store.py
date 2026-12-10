#!/usr/bin/env python3
"""Unit tests for steamcmd/steam_store.py."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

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


if __name__ == "__main__":
    unittest.main()
