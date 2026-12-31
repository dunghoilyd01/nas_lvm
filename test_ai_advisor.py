#!/usr/bin/env python3
"""Unit and integration tests for `ai_advisor.py` and Cockpit AI Mode endpoints."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent
for _p in (REPO_DIR, REPO_DIR / "cockpit"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import ai_advisor as aia
import merge_clone_changes as mcc
import nas_cockpit_api as api
import win_redirects as wr


SAMPLE_LUDUSAVI_YAML = """\
---
"Wuthering Waves":
  files:
    "<base>/Client/Saved/Config":
      tags:
        - config
    "<winLocalAppData>/WutheringWaves/Saved":
      tags:
        - save
  steam:
    id: 3513350
"Elden Ring":
  files:
    "<winAppData>/EldenRing":
      tags:
        - save
  steam:
    id: 1245620
"Custom Indie":
  files:
    "<game>/UserConfig":
      tags: [config, save]
"""


class AiConfigAndGroundingTests(unittest.TestCase):
    def test_defaults_and_dynamic_model_switching(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg = aia.get_config(base)
            self.assertEqual(cfg["mode"], "off")
            self.assertEqual(cfg["model"], "qwen3.5:2b")
            self.assertEqual(cfg["provider"], "ollama")
            self.assertEqual(cfg["keep_alive"], "5m")
            self.assertTrue(cfg["enable_fast_rules"])
            self.assertFalse(cfg["defer_llm_to_schedule"])
            self.assertEqual(cfg["schedule_times"], "03:15")
            self.assertEqual(cfg["vm_schedule_guard_minutes"], 30)
            self.assertTrue(cfg["unload_after_batch"])
            self.assertEqual(cfg["num_thread"], 3)
            self.assertEqual(cfg["num_ctx"], 2048)
            self.assertEqual(cfg["num_batch"], 128)
            self.assertEqual(cfg["num_predict"], 256)
            self.assertEqual(cfg["llm_timeout_sec"], 180.0)
            self.assertFalse(aia.is_ai_active(base))

            updated = aia.set_config(
                {"mode": "advisory", "model": "qwen3:4b", "min_confidence": 0.9},
                base,
            )
            self.assertEqual(updated["mode"], "advisory")
            self.assertEqual(updated["model"], "qwen3:4b")
            self.assertEqual(updated["min_confidence"], 0.9)
            self.assertTrue(aia.is_ai_active(base))

            reloaded = aia.get_config(base)
            self.assertEqual(reloaded["model"], "qwen3:4b")
            self.assertEqual(reloaded["mode"], "advisory")
            self.assertEqual(reloaded["source"], "custom")

            # Switch dynamically to another provider/model
            updated2 = aia.set_config(
                {"mode": "on", "provider": "openai_compatible", "model": "phi4-mini"},
                base,
            )
            self.assertEqual(updated2["mode"], "on")
            self.assertEqual(updated2["provider"], "openai_compatible")
            self.assertEqual(updated2["model"], "phi4-mini")

    def test_config_validation_rejects_bad_urls_modes_and_models(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            with self.assertRaises(aia.AiAdvisorError):
                aia.set_config({"mode": "turbo"}, base)
            with self.assertRaises(aia.AiAdvisorError):
                aia.set_config({"model": "bad model; rm -rf /"}, base)
            with self.assertRaises(aia.AiAdvisorError):
                aia.set_config({"llm_url": "file:///etc/passwd"}, base)
            with self.assertRaises(aia.AiAdvisorError):
                aia.set_config({"llm_url": "http://user:pass@127.0.0.1:11434"}, base)
            with self.assertRaises(aia.AiAdvisorError):
                aia.set_config({"searxng_url": "ftp://127.0.0.1:8080"}, base)
            with self.assertRaises(aia.AiAdvisorError):
                aia.set_config({"min_confidence": 0.2}, base)
            with self.assertRaises(aia.AiAdvisorError):
                aia.set_config({"keep_alive": "forever"}, base)
            with self.assertRaises(aia.AiAdvisorError):
                aia.set_config({"llm_timeout_sec": 2.0}, base)
            with self.assertRaises(aia.AiAdvisorError):
                aia.set_config({"num_batch": 8}, base)
            with self.assertRaises(aia.AiAdvisorError):
                aia.set_config({"num_predict": 32}, base)

    def test_ludusavi_yaml_parser_and_lookup_filters_install_vs_client_local(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            res = aia.sync_ludusavi_manifest(
                {"ludusavi_url": "https://example.invalid/manifest.yaml"},
                base,
                fetch_fn=lambda _url, _t: SAMPLE_LUDUSAVI_YAML.encode("utf-8"),
            )
            self.assertEqual(res["game_count"], 3)
            self.assertEqual(res["steam_index_count"], 2)

            hit = aia.lookup_ludusavi("Wuthering Waves", appid="3513350", base=base)
            self.assertTrue(hit["matched"])
            self.assertEqual(hit["source"], "ludusavi:steam_appid:3513350")
            self.assertEqual(hit["install_dir_paths"][0]["path"], "Client/Saved/Config")
            self.assertEqual(hit["install_dir_paths"][0]["tags"], ["config"])
            self.assertTrue(
                any("<winLocalAppData>" in p["path"] for p in hit["client_local_paths"])
            )

            # Inline YAML tags syntax + name lookup
            indie = aia.lookup_ludusavi("Custom Indie", base=base)
            self.assertTrue(indie["matched"])
            self.assertEqual(indie["install_dir_paths"][0]["path"], "UserConfig")
            self.assertEqual(indie["install_dir_paths"][0]["tags"], ["config", "save"])

    def test_searxng_query_caching_and_offline_degradation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            calls: list[str] = []

            def fake_http(url: str, **_kwargs):
                calls.append(url)
                return {
                    "results": [
                        {
                            "title": "PCGamingWiki - NewGame",
                            "url": "https://www.pcgamingwiki.com/wiki/NewGame",
                            "content": "Shader cache is stored in Saved/PSO inside the install directory.",
                        }
                    ]
                }

            cfg = aia.get_config(base)
            q = aia.build_game_search_query("NewGame", "PSO")
            r1 = aia.query_searxng(q, cfg, base, http_json_fn=fake_http)
            self.assertTrue(r1["ok"])
            self.assertFalse(r1["cached"])
            self.assertEqual(len(r1["results"]), 1)
            self.assertEqual(len(calls), 1)

            # Second identical query uses disk cache
            r2 = aia.query_searxng(q, cfg, base, http_json_fn=fake_http)
            self.assertTrue(r2["ok"])
            self.assertTrue(r2["cached"])
            self.assertEqual(len(calls), 1)

            # Offline SearXNG degrades cleanly without raising
            def fail_http(_url: str, **_kwargs):
                raise OSError("Connection refused")

            r3 = aia.query_searxng("another query", cfg, base, http_json_fn=fail_http)
            self.assertFalse(r3["ok"])
            self.assertIn("Connection refused", r3["error"])

    def test_ollama_and_openai_payload_and_model_listing(self) -> None:
        captured: dict[str, object] = {}

        def fake_ollama(url: str, *, method: str = "GET", payload=None, **_kwargs):
            captured["url"] = url
            captured["method"] = method
            captured["payload"] = payload
            if url.endswith("/api/tags"):
                return {"models": [{"name": "qwen3.5:2b", "size": 2700000000}, {"name": "qwen3:4b"}]}
            return {
                "message": {
                    "content": json.dumps(
                        {
                            "category": "shader_cache",
                            "action": "add_win_redirect",
                            "confidence": 0.93,
                            "redirect_kind": "shader_cache",
                            "reason": "PSO files are GPU-specific compiled shaders.",
                        }
                    )
                }
            }

        cfg = aia.default_config()
        models = aia.list_available_models(cfg, http_json_fn=fake_ollama)
        self.assertTrue(models["ok"])
        self.assertEqual([m["name"] for m in models["models"]], ["qwen3.5:2b", "qwen3:4b"])

        verdict = aia.query_llm_decision("sys", "usr", cfg, http_json_fn=fake_ollama)
        self.assertEqual(verdict["category"], "shader_cache")
        self.assertEqual(verdict["action"], "add_win_redirect")
        self.assertAlmostEqual(verdict["confidence"], 0.93)
        sent = captured["payload"]
        assert isinstance(sent, dict)
        self.assertEqual(sent["model"], "qwen3.5:2b")
        self.assertFalse(sent["think"])
        self.assertEqual(sent["keep_alive"], "5m")
        self.assertEqual(aia._ollama_keep_alive_value("-1"), -1)
        self.assertIsInstance(aia._ollama_keep_alive_value("-1"), int)
        self.assertEqual(aia._ollama_keep_alive_value("0"), 0)
        self.assertEqual(aia._ollama_keep_alive_value("2m"), "2m")
        self.assertEqual(sent["options"]["num_thread"], 3)
        self.assertEqual(sent["options"]["num_ctx"], 2048)
        self.assertEqual(sent["options"]["num_batch"], 128)
        self.assertEqual(sent["options"]["num_predict"], 256)


class AiModesAndSecurityTests(unittest.TestCase):
    def _fake_searxng(self, query: str, _cfg, _base):
        return {
            "ok": True,
            "cached": False,
            "query": query,
            "results": [
                {
                    "title": "PCGamingWiki",
                    "url": "https://www.pcgamingwiki.com/wiki/TestGame",
                    "snippet": "TestGame stores shaders in Saved/PSO and voice packs in Resources/Voice.",
                }
            ],
            "error": None,
        }

    def test_advisory_mode_logs_decisions_only_without_disk_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            aia.set_config(
                {"mode": "advisory", "skip_when_vm_running": False, "defer_llm_to_schedule": False},
                base,
            )
            wl_before = mcc.get_whitelist(base)["entries"]
            wr_before = wr.get_redirects(base)["entries"]

            def fake_llm(_sys: str, user: str, _cfg):
                if "PSO" in user:
                    return {
                        "category": "shader_cache",
                        "action": "add_win_redirect",
                        "confidence": 0.95,
                        "redirect_kind": "shader_cache",
                        "reason": "DirectX shader pipeline cache.",
                    }
                return {
                    "category": "shared_game_asset",
                    "action": "merge_and_whitelist",
                    "confidence": 0.94,
                    "redirect_kind": "none",
                    "reason": "Shared voice pack assets.",
                }

            records = [
                {
                    "path": "SteamLibrary/steamapps/common/NewRPG/Saved/PSO/dx12.upipelinecache",
                    "status": "eligible",
                    "size": 1024,
                    "game_scope": "steam:newrpg",
                },
                {
                    "path": "SteamLibrary/steamapps/common/NewRPG/Resources/Voice/jp_01.pak",
                    "status": "eligible",
                    "size": 4096,
                    "game_scope": "steam:newrpg",
                },
            ]
            res = aia.evaluate_clone_changes(
                records,
                clone_lv="lv_game_pc1",
                trigger="auto_merge",
                base=base,
                llm_fn=fake_llm,
                searxng_fn=self._fake_searxng,
            )

            self.assertEqual(res["mode"], "advisory")
            self.assertEqual(len(res["decisions"]), 2)
            # ADVISORY mode NEVER mutates whitelist, redirects, or merge approvals
            self.assertEqual(res["merge_approved_paths"], [])
            self.assertEqual(res["exclude_from_merge_paths"], [])
            self.assertEqual(res["redirects_added"], [])
            self.assertEqual(res["whitelisted_added"], [])
            self.assertEqual(mcc.get_whitelist(base)["entries"], wl_before)
            self.assertEqual(wr.get_redirects(base)["entries"], wr_before)

            logged = aia.get_decisions(base)
            self.assertEqual(len(logged), 2)
            self.assertTrue(all(d["status"] == "advisory_logged" and not d["applied"] for d in logged))

            # Operator can manually Approve & Apply an advisory decision from the log
            shader_dec = next(d for d in logged if d["category"] == "shader_cache")
            approved = aia.approve_decision_by_id(shader_dec["id"], base)
            self.assertEqual(approved["status"], "approved_by_user")
            self.assertTrue(approved["applied"])
            self.assertTrue(
                any(
                    e["master_rel_path"] == "SteamLibrary/steamapps/common/NewRPG/Saved/PSO"
                    for e in wr.get_redirects(base)["entries"]
                )
            )

    def test_on_mode_applies_high_confidence_and_blocks_binaries_and_low_conf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            aia.set_config(
                {"mode": "on", "min_confidence": 0.85, "skip_when_vm_running": False},
                base,
            )

            def fake_llm(_sys: str, user: str, _cfg):
                if "Resources/Hotfix" in user:
                    return {
                        "category": "shared_game_asset",
                        "action": "merge_and_whitelist",
                        "confidence": 0.96,
                        "redirect_kind": "none",
                        "reason": "Hotfix .pak data safe for all PCs.",
                    }
                if "Saved/ShaderCache" in user:
                    return {
                        "category": "shader_cache",
                        "action": "add_win_redirect",
                        "confidence": 0.92,
                        "redirect_kind": "shader_cache",
                        "reason": "GPU shader cache should redirect to local C:.",
                    }
                if "Binaries" in user:
                    return {
                        "category": "shared_game_asset",
                        "action": "merge_and_whitelist",
                        "confidence": 0.99,
                        "redirect_kind": "none",
                        "reason": "Even if model tries to approve binaries, security must block.",
                    }
                return {
                    "category": "shared_game_asset",
                    "action": "merge_and_whitelist",
                    "confidence": 0.62,
                    "redirect_kind": "none",
                    "reason": "Uncertain folder.",
                }

            records = [
                {
                    "path": "SteamLibrary/steamapps/common/StarGame/Resources/Hotfix/patch_01.pak",
                    "status": "eligible",
                    "size": 8192,
                    "game_scope": "steam:stargame",
                },
                {
                    "path": "SteamLibrary/steamapps/common/StarGame/Saved/ShaderCache/gpu.cache",
                    "status": "eligible",
                    "size": 2048,
                    "game_scope": "steam:stargame",
                },
                {
                    "path": "SteamLibrary/steamapps/common/StarGame/Binaries/game.exe",
                    "status": "blocked",
                    "reason": "blocked executable extension .exe",
                    "size": 4096,
                    "game_scope": "steam:stargame",
                },
                {
                    "path": "SteamLibrary/steamapps/common/StarGame/Mystery/blob.dat",
                    "status": "eligible",
                    "size": 512,
                    "game_scope": "steam:stargame",
                },
            ]

            res = aia.evaluate_clone_changes(
                records,
                clone_lv="lv_game_pc2",
                trigger="auto_merge",
                base=base,
                llm_fn=fake_llm,
                searxng_fn=self._fake_searxng,
            )

            self.assertEqual(
                res["merge_approved_paths"],
                ["SteamLibrary/steamapps/common/StarGame/Resources/Hotfix/patch_01.pak"],
            )
            self.assertEqual(
                res["exclude_from_merge_paths"],
                ["SteamLibrary/steamapps/common/StarGame/Saved/ShaderCache/gpu.cache"],
            )
            self.assertIn(
                "SteamLibrary/steamapps/common/StarGame/Resources/Hotfix",
                mcc.get_whitelist(base)["entries"],
            )
            self.assertTrue(
                any(
                    e["master_rel_path"] == "SteamLibrary/steamapps/common/StarGame/Saved/ShaderCache"
                    and e["kind"] == "shader_cache"
                    for e in wr.get_redirects(base)["entries"]
                )
            )

            by_path = {d["target_path"]: d for d in aia.get_decisions(base)}
            self.assertEqual(
                by_path["SteamLibrary/steamapps/common/StarGame/Resources/Hotfix"]["status"],
                "applied",
            )
            self.assertEqual(
                by_path["SteamLibrary/steamapps/common/StarGame/Saved/ShaderCache"]["status"],
                "applied",
            )
            self.assertEqual(
                by_path["SteamLibrary/steamapps/common/StarGame/Binaries"]["status"],
                "blocked_by_policy",
            )
            self.assertEqual(
                by_path["SteamLibrary/steamapps/common/StarGame/Mystery"]["status"],
                "skipped_low_confidence",
            )

    def test_new_game_detection_uses_manifests_and_arms_first_play_watch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "state"
            mnt = Path(tmp) / "mnt_master"
            # Seed Steam manifest + shallow config dir + HoYo game + blocked Windows system dir
            steamapps = mnt / "SteamLibrary" / "steamapps"
            (steamapps / "common" / "Wuthering Waves" / "Client" / "Saved" / "Config").mkdir(
                parents=True
            )
            (steamapps / "appmanifest_3513350.acf").write_text(
                '"AppState"\n{\n  "appid" "3513350"\n  "name" "Wuthering Waves"\n  "installdir" "Wuthering Waves"\n}\n',
                encoding="utf-8",
            )
            (mnt / "hoyo" / "ZenlessZoneZero").mkdir(parents=True)
            (mnt / "Windows" / "System32").mkdir(parents=True)

            aia.sync_ludusavi_manifest(
                {"ludusavi_url": "https://example.invalid/manifest.yaml"},
                base,
                fetch_fn=lambda _u, _t: SAMPLE_LUDUSAVI_YAML.encode("utf-8"),
            )
            aia.set_config(
                {"mode": "advisory", "skip_when_vm_running": False, "defer_llm_to_schedule": False},
                base,
            )

            def fake_llm(_sys: str, _usr: str, _cfg):
                return {
                    "category": "user_config",
                    "action": "add_win_redirect",
                    "confidence": 0.91,
                    "redirect_kind": "config",
                    "reason": "Matched Ludusavi install-dir config path.",
                }

            res = aia.detect_new_games_on_mount(
                mnt,
                trigger="new_game_install",
                base=base,
                llm_fn=fake_llm,
                searxng_fn=self._fake_searxng,
            )
            self.assertEqual(len(res["new_games"]), 2)
            known = aia.get_known_games(base)
            self.assertIn("steam:wuthering waves", known)
            self.assertIn("hoyo:zenlesszonezero", known)
            self.assertNotIn("path:windows", known)
            self.assertEqual(known["steam:wuthering waves"]["status"], "awaiting_first_play")
            self.assertTrue(aia.should_run_disconnect_triage(base))

            # Second pass sees no new games (idempotent, zero redundant LLM calls)
            res2 = aia.detect_new_games_on_mount(
                mnt,
                trigger="new_game_install",
                base=base,
                llm_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not call LLM")),
                searxng_fn=self._fake_searxng,
            )
            self.assertEqual(res2["new_games"], [])

            # In advisory mode with default flags, disconnect triage stays enabled
            self.assertTrue(aia.should_run_disconnect_triage(base))

            # When resource merge & redirect automation are off, only awaiting_first_play arms triage
            aia.set_config(
                {"enable_resource_merge": False, "enable_local_folder_redirects": False},
                base,
            )
            self.assertTrue(aia.should_run_disconnect_triage(base))
            aia.mark_games_first_play_reviewed(["steam:wuthering waves", "hoyo:zenlesszonezero"], base)
            self.assertFalse(aia.should_run_disconnect_triage(base))

    def test_vm_running_guard_skips_local_ollama_on_8gb_nas(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            aia.set_config({"mode": "on", "skip_when_vm_running": True}, base)
            with mock.patch("nas_common.get_incus_vm_state", return_value="RUNNING"):
                # Ambiguous folder requires local LLM -> skipped while VM is running
                res = aia.classify_folder_with_ai(
                    game_name="TestGame",
                    game_scope="steam:testgame",
                    target_path="SteamLibrary/steamapps/common/TestGame/CustomData/Unknown",
                    extensions=[".dat"],
                    sample_files=["chunk_01.dat"],
                    base=base,
                    searxng_fn=self._fake_searxng,
                )
                # Stage 1 fast-path folder still resolves cleanly with 0 RAM/CPU impact
                fast_res = aia.classify_folder_with_ai(
                    game_name="TestGame",
                    game_scope="steam:testgame",
                    target_path="SteamLibrary/steamapps/common/TestGame/Saved/PSO",
                    extensions=[".upipelinecache"],
                    sample_files=["dx12.upipelinecache"],
                    base=base,
                )
            self.assertIsNotNone(res["error"])
            self.assertIn("8 GB RAM protection", res["error"])
            self.assertEqual(res["verdict"]["action"], "manual_review")
            self.assertIsNone(fast_res["error"])
            self.assertEqual(fast_res["verdict"]["category"], "shader_cache")
            self.assertTrue(fast_res["grounding"]["fast_rule"])

    def test_folder_decision_cache_reuses_success_invalidates_on_change_and_never_caches_errors(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            aia.set_config(
                {"mode": "advisory", "skip_when_vm_running": False, "defer_llm_to_schedule": False},
                base,
            )
            calls: list[str] = []

            def flaky_then_ok(_sys: str, user: str, _cfg):
                calls.append(user)
                if len(calls) == 1:
                    raise TimeoutError("timed out")
                return {
                    "category": "shared_game_asset",
                    "action": "merge_and_whitelist",
                    "confidence": 0.92,
                    "redirect_kind": "none",
                    "reason": "Shared game asset pack.",
                }

            # 1) First call times out -> NOT cached
            r_err = aia.classify_folder_with_ai(
                game_name="Star Rail Games",
                game_scope="hoyo:star rail games",
                target_path="hoyo/Star Rail Games/StarRail_Data/Persistent/CustomPack",
                extensions=[".dat"],
                sample_files=["pack_01.dat"],
                base=base,
                llm_fn=flaky_then_ok,
                searxng_fn=self._fake_searxng,
            )
            self.assertIsNotNone(r_err["error"])
            self.assertEqual(len(calls), 1)

            # 2) Retry succeeds and writes folder_decisions.json cache
            r_ok = aia.classify_folder_with_ai(
                game_name="Star Rail Games",
                game_scope="hoyo:star rail games",
                target_path="hoyo/Star Rail Games/StarRail_Data/Persistent/CustomPack",
                extensions=[".dat"],
                sample_files=["pack_01.dat"],
                base=base,
                llm_fn=flaky_then_ok,
                searxng_fn=self._fake_searxng,
            )
            self.assertIsNone(r_ok["error"])
            self.assertFalse(r_ok["grounding"].get("llm_cached"))
            self.assertEqual(len(calls), 2)

            # 3) Identical lookup hits disk cache without calling LLM
            r_hit = aia.classify_folder_with_ai(
                game_name="Star Rail Games",
                game_scope="hoyo:star rail games",
                target_path="hoyo/Star Rail Games/StarRail_Data/Persistent/CustomPack",
                extensions=[".dat"],
                sample_files=["pack_01.dat"],
                base=base,
                llm_fn=flaky_then_ok,
                searxng_fn=self._fake_searxng,
            )
            self.assertIsNone(r_hit["error"])
            self.assertTrue(r_hit["grounding"].get("llm_cached"))
            self.assertEqual(r_hit["verdict"]["category"], "shared_game_asset")
            self.assertEqual(len(calls), 2)

            # 4) Extension change (.block appears) busts cache and re-queries LLM
            r_ext = aia.classify_folder_with_ai(
                game_name="Star Rail Games",
                game_scope="hoyo:star rail games",
                target_path="hoyo/Star Rail Games/StarRail_Data/Persistent/CustomPack",
                extensions=[".dat", ".block"],
                sample_files=["pack_01.dat", "patch_02.block"],
                base=base,
                llm_fn=flaky_then_ok,
                searxng_fn=self._fake_searxng,
            )
            self.assertFalse(r_ext["grounding"].get("llm_cached"))
            self.assertEqual(len(calls), 3)

            # 5) Switching model busts cache
            aia.set_config({"model": "qwen3.5:0.8b"}, base)
            r_mod = aia.classify_folder_with_ai(
                game_name="Star Rail Games",
                game_scope="hoyo:star rail games",
                target_path="hoyo/Star Rail Games/StarRail_Data/Persistent/CustomPack",
                extensions=[".dat"],
                sample_files=["pack_01.dat"],
                base=base,
                llm_fn=flaky_then_ok,
                searxng_fn=self._fake_searxng,
            )
            self.assertFalse(r_mod["grounding"].get("llm_cached"))
            self.assertEqual(len(calls), 4)

            # 6) clear_decisions also clears folder_decisions.json cache
            aia.clear_decisions(base)
            r_after_clear = aia.classify_folder_with_ai(
                game_name="Star Rail Games",
                game_scope="hoyo:star rail games",
                target_path="hoyo/Star Rail Games/StarRail_Data/Persistent/CustomPack",
                extensions=[".dat"],
                sample_files=["pack_01.dat"],
                base=base,
                llm_fn=flaky_then_ok,
                searxng_fn=self._fake_searxng,
            )
            self.assertFalse(r_after_clear["grounding"].get("llm_cached"))
            self.assertEqual(len(calls), 5)

    def test_deferred_advisory_triage_payload_and_background_spawn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            aia.set_config(
                {"mode": "advisory", "skip_when_vm_running": False, "defer_llm_to_schedule": False},
                base,
            )
            records = [
                {
                    "path": "hoyo/Star Rail Games/StarRail_Data/Persistent/Asb/Windows/a.block",
                    "status": "eligible",
                    "size": 4096,
                    "game_scope": "hoyo:star rail games",
                }
            ]

            with mock.patch("subprocess.Popen") as popen_mock:
                payload_path = aia.spawn_background_advisory_triage(
                    records,
                    clone_lv="lv_game_pc1",
                    trigger="auto_merge",
                    awaiting_scopes=["hoyo:star rail games"],
                    base=base,
                )
            self.assertIsNotNone(payload_path)
            assert payload_path is not None
            self.assertTrue(payload_path.exists())
            popen_mock.assert_called_once()
            _, kw = popen_mock.call_args
            self.assertTrue(kw["close_fds"])
            self.assertTrue(kw["start_new_session"])

            res = aia.triage_payload_file(
                payload_path,
                base=base,
                delete_payload=True,
                llm_fn=lambda _s, _u, _c: {
                    "category": "shared_game_asset",
                    "action": "merge_and_whitelist",
                    "confidence": 0.91,
                    "redirect_kind": "none",
                    "reason": "Shared game asset block.",
                },
                searxng_fn=self._fake_searxng,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["decisions_logged"], 1)
            self.assertFalse(payload_path.exists())
            decs = aia.get_decisions(base)
            self.assertEqual(len(decs), 1)
            self.assertEqual(decs[0]["status"], "advisory_logged")

    def test_merge_cli_spawns_advisory_triage_only_after_lock_released(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            events: list[str] = []

            def fake_run_with_lock(_cfg, _cmd, _clone, _logger, operation):
                events.append("lock_acquired")
                ok = operation()
                events.append("lock_released")
                return 0 if ok else 1

            def fake_auto_merge(_cfg, _clone, _logger, *, defer_advisory_ai: bool = False):
                self.assertTrue(defer_advisory_ai)
                events.append("auto_merge")
                return {
                    "failed": [],
                    "pending_advisory_ai": {
                        "records": [{"path": "hoyo/Star Rail Games/a.bytes", "status": "eligible"}],
                        "trigger": "auto_merge",
                        "awaiting_scopes": [],
                    },
                }

            def fake_spawn(records, **_kwargs):
                events.append(f"spawn:{len(records)}")
                return root / "payload.json"

            with (
                mock.patch("os.geteuid", return_value=0),
                mock.patch.object(mcc, "_run_with_lock", side_effect=fake_run_with_lock),
                mock.patch.object(mcc, "auto_merge_clone", side_effect=fake_auto_merge),
                mock.patch.object(aia, "spawn_background_advisory_triage", side_effect=fake_spawn),
            ):
                rc = mcc.main(
                    [
                        "--state-dir",
                        str(root / "state"),
                        "--log-dir",
                        str(root / "logs"),
                        "--lock-file",
                        str(root / "updater.lock"),
                        "auto-merge",
                        "--clone",
                        "lv_game_pc1",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(events, ["lock_acquired", "auto_merge", "lock_released", "spawn:1"])

    def test_reevaluate_error_decision_updates_in_place_in_advisory_and_on_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # 1) Legacy timed-out error record for an ambiguous folder (no stored `extensions` field)
            err_dec = aia.record_decision(
                {
                    "mode": "advisory",
                    "trigger": "auto_merge",
                    "clone": "lv_game_pc1",
                    "game_scope": "hoyo:star rail games",
                    "game_name": "Star Rail Games",
                    "target_path": "hoyo/Star Rail Games/StarRail_Data/Persistent/CustomPack",
                    "file_count": 2,
                    "total_bytes": 102400,
                    "sample_files": ["pack_01.dat", "pack_02.dat"],
                    "category": "suspicious_review",
                    "action": "manual_review",
                    "confidence": 0.0,
                    "redirect_kind": "none",
                    "reason": "LLM unavailable (timed out); failing closed to manual review.",
                    "status": "error",
                    "applied": False,
                    "applied_summary": "AI unavailable: timed out",
                },
                base,
            )

            # Refused while AI Mode is OFF
            with self.assertRaises(aia.AiAdvisorError):
                aia.reevaluate_decision_by_id(err_dec["id"], base)

            # 2) Re-evaluate in ADVISORY mode -> updated in place (count remains 1)
            aia.set_config(
                {"mode": "advisory", "skip_when_vm_running": False, "defer_llm_to_schedule": False},
                base,
            )
            seen_prompts: list[str] = []

            def fake_llm(_sys: str, user: str, _cfg):
                seen_prompts.append(user)
                return {
                    "category": "shared_game_asset",
                    "action": "merge_and_whitelist",
                    "confidence": 0.95,
                    "redirect_kind": "none",
                    "reason": "Shared game asset pack.",
                }

            updated = aia.reevaluate_decision_by_id(
                err_dec["id"],
                base,
                llm_fn=fake_llm,
                searxng_fn=self._fake_searxng,
            )
            self.assertEqual(updated["id"], err_dec["id"])
            self.assertEqual(updated["status"], "advisory_logged")
            self.assertEqual(updated["category"], "shared_game_asset")
            self.assertEqual(updated["action"], "merge_and_whitelist")
            self.assertEqual(updated["extensions"], [".dat"])
            self.assertIsNotNone(updated.get("reevaluated_at"))
            self.assertEqual(len(aia.get_decisions(base)), 1)
            self.assertEqual(aia.decision_stats(base)["error"], 0)
            self.assertIn(".dat", seen_prompts[0])

            # 3) Re-evaluate in ON mode -> Stage 1 fast-path applies PSO redirect with 0 LLM calls
            aia.set_config({"mode": "on", "skip_when_vm_running": False}, base)
            pso_err = aia.record_decision(
                {
                    "mode": "on",
                    "trigger": "auto_merge",
                    "game_scope": "steam:newrpg",
                    "game_name": "NewRPG",
                    "target_path": "SteamLibrary/steamapps/common/NewRPG/Saved/PSO",
                    "sample_files": ["dx12.upipelinecache"],
                    "category": "suspicious_review",
                    "action": "manual_review",
                    "confidence": 0.0,
                    "status": "error",
                    "applied": False,
                },
                base,
            )
            pso_updated = aia.reevaluate_decision_by_id(
                pso_err["id"],
                base,
                llm_fn=fake_llm,
                searxng_fn=self._fake_searxng,
            )
            self.assertEqual(pso_updated["status"], "applied")
            self.assertTrue(pso_updated["applied"])
            self.assertTrue(pso_updated["grounding"].get("fast_rule"))
            self.assertEqual(len(seen_prompts), 1)
            self.assertTrue(
                any(
                    e["master_rel_path"] == "SteamLibrary/steamapps/common/NewRPG/Saved/PSO"
                    for e in wr.get_redirects(base)["entries"]
                )
            )
            with self.assertRaises(aia.AiAdvisorError):
                aia.reevaluate_decision_by_id(pso_err["id"], base, llm_fn=fake_llm)

            # 4) Binary security guard still blocks executables during re-evaluation
            bin_err = aia.record_decision(
                {
                    "mode": "on",
                    "trigger": "auto_merge",
                    "game_scope": "steam:newrpg",
                    "game_name": "NewRPG",
                    "target_path": "SteamLibrary/steamapps/common/NewRPG/Binaries",
                    "sample_files": ["game.exe"],
                    "category": "suspicious_review",
                    "action": "manual_review",
                    "confidence": 0.0,
                    "status": "error",
                    "applied": False,
                },
                base,
            )
            bin_updated = aia.reevaluate_decision_by_id(
                bin_err["id"],
                base,
                llm_fn=fake_llm,
                searxng_fn=self._fake_searxng,
            )
            self.assertEqual(bin_updated["status"], "blocked_by_policy")
            self.assertFalse(bin_updated["applied"])

    def test_stage1_fast_rules_resolve_obvious_folders_with_zero_llm_or_searxng_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            aia.sync_ludusavi_manifest(
                {"ludusavi_url": "https://example.invalid/manifest.yaml"},
                base,
                fetch_fn=lambda _u, _t: SAMPLE_LUDUSAVI_YAML.encode("utf-8"),
            )
            aia.set_config(
                {"mode": "advisory", "skip_when_vm_running": False, "defer_llm_to_schedule": False},
                base,
            )

            def fail_llm(*_a, **_kw):
                raise AssertionError("Stage 1 fast-path should NOT call LLM")

            def fail_searx(*_a, **_kw):
                raise AssertionError("Stage 1 fast-path should NOT call SearXNG")

            records = [
                # 1. Blocked executable -> blocked_by_policy
                {
                    "path": "SteamLibrary/steamapps/common/Wuthering Waves/Client/Binaries/Win64/Client-Win64-Shipping.exe",
                    "status": "blocked",
                    "reason": "blocked executable extension .exe",
                    "size": 100_000_000,
                    "game_scope": "steam:wuthering waves",
                },
                # 2. Shader cache -> shader_cache / add_win_redirect
                {
                    "path": "SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/PSO/dx12.upipelinecache",
                    "status": "eligible",
                    "size": 15_000_000,
                    "game_scope": "steam:wuthering waves",
                },
                # 3. Ludusavi exact install-dir config -> user_config / add_win_redirect
                {
                    "path": "SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/Config/WindowsNoEditor/GameUserSettings.ini",
                    "status": "eligible",
                    "size": 4096,
                    "game_scope": "steam:wuthering waves",
                },
                # 4. Ephemeral telemetry & HoYoPass -> ephemeral_junk / ignore
                {
                    "path": "hoyo/Star Rail Games/StarRail_Data/SDKCaches/telemetry/KibanaService.db",
                    "status": "eligible",
                    "size": 32768,
                    "game_scope": "hoyo:star rail games",
                },
                {
                    "path": "hoyo/Star Rail Games/StarRail_Data/Persistent/HoYoPass/cookie.dat",
                    "status": "eligible",
                    "size": 4096,
                    "game_scope": "hoyo:star rail games",
                },
                # 5. Generic in-folder user config (not in Ludusavi) -> user_config / add_win_redirect
                {
                    "path": "SteamLibrary/steamapps/common/UnlistedRPG/Saved/Config/WindowsClient/settings.ini",
                    "status": "eligible",
                    "size": 2048,
                    "game_scope": "steam:unlistedrpg",
                },
            ]

            res = aia.evaluate_clone_changes(
                records,
                clone_lv="lv_game_pc1",
                trigger="auto_merge",
                base=base,
                llm_fn=fail_llm,
                searxng_fn=fail_searx,
            )
            by_path = {d["target_path"]: d for d in res["decisions"]}
            self.assertEqual(len(by_path), 6)
            for dec in by_path.values():
                self.assertEqual(dec["model"], "fast-rule")
                self.assertTrue(dec["grounding"]["fast_rule"])

            bin_dec = by_path["SteamLibrary/steamapps/common/Wuthering Waves/Client/Binaries/Win64"]
            self.assertEqual(bin_dec["status"], "blocked_by_policy")
            self.assertEqual(bin_dec["category"], "suspicious_review")
            self.assertEqual(bin_dec["grounding"]["decision_source"], "deterministic_rule:blocked_binary")

            pso_dec = by_path["SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/PSO"]
            self.assertEqual(pso_dec["category"], "shader_cache")
            self.assertEqual(pso_dec["action"], "add_win_redirect")

            ludu_dec = by_path["SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/Config"]
            self.assertEqual(ludu_dec["category"], "user_config")
            self.assertEqual(ludu_dec["action"], "add_win_redirect")
            self.assertEqual(ludu_dec["grounding"]["decision_source"], "deterministic_rule:ludusavi_config")
            self.assertTrue(ludu_dec["grounding"]["ludusavi_matched"])

            tel_dec = by_path["hoyo/Star Rail Games/StarRail_Data/SDKCaches/telemetry"]
            self.assertEqual(tel_dec["category"], "ephemeral_junk")
            self.assertEqual(tel_dec["action"], "ignore")

            hp_dec = by_path["hoyo/Star Rail Games/StarRail_Data/Persistent/HoYoPass"]
            self.assertEqual(hp_dec["category"], "ephemeral_junk")
            self.assertEqual(hp_dec["action"], "ignore")

            cfg_dec = by_path["SteamLibrary/steamapps/common/UnlistedRPG/Saved/Config/WindowsClient"]
            self.assertEqual(cfg_dec["category"], "user_config")
            self.assertEqual(cfg_dec["grounding"]["decision_source"], "deterministic_rule:user_config")

            # Shared game assets fall through to Stage 2 LLM
            llm_hits: list[str] = []

            def track_llm(_s: str, user: str, _c):
                llm_hits.append(user)
                return {
                    "category": "shared_game_asset",
                    "action": "merge_and_whitelist",
                    "confidence": 0.94,
                    "redirect_kind": "none",
                    "reason": "Shared game asset block.",
                }

            asset_res = aia.classify_folder_with_ai(
                game_name="Star Rail Games",
                game_scope="hoyo:star rail games",
                target_path="hoyo/Star Rail Games/StarRail_Data/Persistent/Asb/Windows",
                extensions=[".block"],
                sample_files=["asb_01.block"],
                base=base,
                llm_fn=track_llm,
                searxng_fn=self._fake_searxng,
            )
            self.assertEqual(len(llm_hits), 1)
            self.assertFalse(asset_res["grounding"]["fast_rule"])

            # Disabling enable_fast_rules forces even Saved/PSO through Stage 2 LLM
            aia.set_config({"enable_fast_rules": False}, base)
            pso_llm = aia.classify_folder_with_ai(
                game_name="Wuthering Waves",
                game_scope="steam:wuthering waves",
                target_path="SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/PSO",
                extensions=[".upipelinecache"],
                sample_files=["dx12.upipelinecache"],
                base=base,
                llm_fn=track_llm,
                searxng_fn=self._fake_searxng,
            )
            self.assertEqual(len(llm_hits), 2)
            self.assertFalse(pso_llm["grounding"]["fast_rule"])

    def test_ludusavi_in_memory_cache_and_parallel_prefetch_and_vm_batch_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            aia.sync_ludusavi_manifest(
                {"ludusavi_url": "https://example.invalid/manifest.yaml"},
                base,
                fetch_fn=lambda _u, _t: SAMPLE_LUDUSAVI_YAML.encode("utf-8"),
            )

            # 1) Ludusavi index is backed by SQLite (zero monolithic JSON reads) and
            #    repeated lookups hit the bounded in-memory lookup cache
            orig_read_json = aia._read_json
            orig_sqlite_lookup = aia._lookup_ludusavi_sqlite
            ludu_json_reads = 0
            sqlite_queries = 0

            def counting_read_json(p: Path):
                nonlocal ludu_json_reads
                if p.name == aia.LUDUSAVI_INDEX_FILENAME:
                    ludu_json_reads += 1
                return orig_read_json(p)

            def counting_sqlite_lookup(*args, **kwargs):
                nonlocal sqlite_queries
                sqlite_queries += 1
                return orig_sqlite_lookup(*args, **kwargs)

            with (
                mock.patch.object(aia, "_read_json", side_effect=counting_read_json),
                mock.patch.object(aia, "_lookup_ludusavi_sqlite", side_effect=counting_sqlite_lookup),
            ):
                h1 = aia.lookup_ludusavi("Wuthering Waves", appid="3513350", base=base)
                h2 = aia.lookup_ludusavi("Wuthering Waves", appid="3513350", base=base)
                h3 = aia.lookup_ludusavi("Elden Ring", appid="1245620", base=base)
            self.assertTrue(h1["matched"] and h2["matched"] and h3["matched"])
            self.assertEqual(ludu_json_reads, 0)
            self.assertEqual(sqlite_queries, 2)

            # 2) Parallel SearXNG pre-fetch skips fast-rule folders, runs once per ambiguous
            #    folder, and batches the Incus VM state check to a single call
            aia.set_config({"mode": "advisory", "skip_when_vm_running": True}, base)
            searx_queries: list[str] = []

            def track_searx(query: str, _cfg, _base):
                searx_queries.append(query)
                return self._fake_searxng(query, _cfg, _base)

            def ok_llm(_s: str, _u: str, _c):
                return {
                    "category": "shared_game_asset",
                    "action": "merge_and_whitelist",
                    "confidence": 0.93,
                    "redirect_kind": "none",
                    "reason": "Shared game asset.",
                }

            records = [
                # 2 fast-path folders (should NOT trigger SearXNG)
                {
                    "path": "SteamLibrary/steamapps/common/GameA/Saved/PSO/s.upipelinecache",
                    "status": "eligible",
                    "size": 1000,
                    "game_scope": "steam:gamea",
                },
                {
                    "path": "SteamLibrary/steamapps/common/GameA/Saved/Logs/run.log",
                    "status": "eligible",
                    "size": 500,
                    "game_scope": "steam:gamea",
                },
                # 3 ambiguous asset folders (SHOULD trigger parallel SearXNG pre-fetch once each)
                {
                    "path": "hoyo/Star Rail Games/StarRail_Data/Persistent/Asb/Windows/a.block",
                    "status": "eligible",
                    "size": 4000,
                    "game_scope": "hoyo:star rail games",
                },
                {
                    "path": "hoyo/Star Rail Games/StarRail_Data/Persistent/IFix/patch.bytes",
                    "status": "eligible",
                    "size": 3000,
                    "game_scope": "hoyo:star rail games",
                },
                {
                    "path": "hoyo/Star Rail Games/StarRail_Data/Persistent/Audio/jp.pck",
                    "status": "eligible",
                    "size": 2000,
                    "game_scope": "hoyo:star rail games",
                },
            ]

            with mock.patch("nas_common.get_incus_vm_state", return_value="STOPPED") as vm_mock:
                res = aia.evaluate_clone_changes(
                    records,
                    clone_lv="lv_game_pc1",
                    trigger="auto_merge",
                    base=base,
                    llm_fn=ok_llm,
                    searxng_fn=track_searx,
                )
            self.assertEqual(len(res["decisions"]), 5)
            self.assertEqual(len(searx_queries), 3)
            self.assertEqual(vm_mock.call_count, 1)

    def test_warmup_llm_primes_system_prompt_retries_think_and_respects_vm_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            aia.set_config({"mode": "advisory", "skip_when_vm_running": True}, base)

            # 1) Skips cleanly when tiny10 VM is running
            with mock.patch("nas_common.get_incus_vm_state", return_value="RUNNING"):
                skipped = aia.warmup_llm(base=base)
            self.assertFalse(skipped["ok"])
            self.assertTrue(skipped["skipped"])
            self.assertIn("8 GB RAM protection", skipped["error"])

            # 2) Sends _SYSTEM_PROMPT + keep_alive='-1' + num_predict=1 and retries without think on HTTP 400
            seen_payloads: list[dict[str, object]] = []

            def fake_http(_url: str, *, payload=None, **_kwargs):
                assert isinstance(payload, dict)
                seen_payloads.append(dict(payload))
                if len(seen_payloads) == 1:
                    raise aia.AiAdvisorError("HTTP 400: model does not support think")
                return {"prompt_eval_count": 370, "load_duration": 1_250_000_000}

            with mock.patch("nas_common.get_incus_vm_state", return_value="STOPPED"):
                warm = aia.warmup_llm(base=base, http_json_fn=fake_http)
            self.assertTrue(warm["ok"])
            self.assertFalse(warm["skipped"])
            self.assertEqual(warm["model"], "qwen3.5:2b")
            self.assertEqual(warm["keep_alive"], "5m")
            self.assertEqual(warm["prompt_eval_count"], 370)
            self.assertEqual(len(seen_payloads), 2)
            self.assertFalse(seen_payloads[0]["think"])
            self.assertNotIn("think", seen_payloads[1])
            self.assertEqual(seen_payloads[0]["keep_alive"], "5m")
            self.assertEqual(seen_payloads[0]["options"]["num_predict"], 1)
            self.assertEqual(seen_payloads[0]["messages"][0]["content"], aia._SYSTEM_PROMPT)

    def test_revert_merged_files_deletes_added_restores_overwritten_and_suppresses_reapply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "state"
            clone_root = root / "clone"
            master_root = root / "master"
            asb_rel = "hoyo/Star Rail Games/StarRail_Data/Persistent/Asb"
            (clone_root / asb_rel).mkdir(parents=True)
            (master_root / asb_rel).mkdir(parents=True)

            # 1) Existing master file that will be overwritten (backed up to .nas_ai_backups/<id>/...)
            f_existing_rel = f"{asb_rel}/existing.block"
            (master_root / f_existing_rel).write_bytes(b"OLD_MASTER_DATA_V1")
            (clone_root / f_existing_rel).write_bytes(b"NEW_CLONE_DATA_V2")

            # 2) Brand-new file that did not exist on master before merge (deleted on revert)
            f_added_rel = f"{asb_rel}/sub_new/new_file.block"
            (clone_root / f_added_rel).parent.mkdir(parents=True)
            (clone_root / f_added_rel).write_bytes(b"BRAND_NEW_ASSET_DATA")

            # 3) Brand-new file that will later be modified by an official patch (protected on revert)
            f_patched_rel = f"{asb_rel}/patched_later.block"
            (clone_root / f_patched_rel).write_bytes(b"AI_MERGED_V1")

            aia.set_config(
                {"mode": "on", "skip_when_vm_running": False, "defer_llm_to_schedule": False},
                base,
            )

            def fake_llm(_s: str, _u: str, _c):
                return {
                    "category": "shared_game_asset",
                    "action": "merge_and_whitelist",
                    "confidence": 0.96,
                    "redirect_kind": "none",
                    "reason": "Shared HoYo asset blocks.",
                }

            records = []
            for rel in (f_existing_rel, f_added_rel, f_patched_rel):
                st = (clone_root / rel).stat()
                records.append(
                    {
                        "path": rel,
                        "status": "eligible",
                        "size": st.st_size,
                        "mtime_ns": st.st_mtime_ns,
                        "game_scope": "hoyo:star rail games",
                    }
                )

            ai_res = aia.evaluate_clone_changes(
                records,
                clone_lv="lv_game_pc1",
                trigger="auto_merge",
                base=base,
                llm_fn=fake_llm,
                searxng_fn=self._fake_searxng,
            )
            dec = ai_res["decisions"][0]
            dec_id = dec["id"]
            self.assertEqual(dec["status"], "applied")
            self.assertIn(asb_rel, mcc.get_whitelist(base)["entries"])
            self.assertEqual(set(ai_res["merge_decision_id_by_path"].keys()), {f_existing_rel, f_added_rel, f_patched_rel})

            # Run real _merge_mounted_selection with .nas_ai_backups/<dec_id> backup map
            class _QuietLog:
                def log(self, _msg: str) -> None:
                    pass

            backup_map = {
                p: (master_root / aia.AI_BACKUP_DIR_NAME / did, f"{aia.AI_BACKUP_DIR_NAME}/{did}")
                for p, did in ai_res["merge_decision_id_by_path"].items()
            }
            compiled_wl = mcc._compile_whitelist(mcc.get_whitelist(base)["entries"])
            merged, failed = mcc._merge_mounted_selection(
                clone_root,
                master_root,
                records,
                _QuietLog(),
                compiled_whitelist=compiled_wl,
                vendor_hashes={},
                allow_overwrite=True,
                backup_root_by_path=backup_map,
            )
            self.assertEqual(failed, [])
            self.assertEqual(len(merged), 3)
            aia.attach_merged_files_to_decisions(merged, ai_res["merge_decision_id_by_path"], base=base)

            # Verify overwrite backup exists with exact old bytes and master has new bytes
            backup_existing = master_root / aia.AI_BACKUP_DIR_NAME / dec_id / f_existing_rel
            self.assertTrue(backup_existing.is_file())
            self.assertEqual(backup_existing.read_bytes(), b"OLD_MASTER_DATA_V1")
            self.assertEqual((master_root / f_existing_rel).read_bytes(), b"NEW_CLONE_DATA_V2")
            self.assertEqual((master_root / f_added_rel).read_bytes(), b"BRAND_NEW_ASSET_DATA")

            # Simulate official patch updating patched_later.block after AI merge
            (master_root / f_patched_rel).write_bytes(b"OFFICIAL_HOYO_PATCH_V3")

            # Revert without master_mount_root refuses when merged_files exist
            with self.assertRaises(aia.AiAdvisorError):
                aia.revert_decision_by_id(dec_id, base)

            # Revert with master_mount_root rolls back files & whitelist cleanly
            reverted = aia.revert_decision_by_id(dec_id, base, master_mount_root=master_root)
            self.assertEqual(reverted["status"], "reverted")
            self.assertFalse(reverted["applied"])
            self.assertEqual(reverted["revert_details"]["deleted_added"], 1)
            self.assertEqual(reverted["revert_details"]["restored_overwritten"], 1)
            self.assertEqual(len(reverted["revert_details"]["skipped_modified"]), 1)

            # Newly added file & its empty subdir deleted; overwritten file restored to V1; patched file preserved!
            self.assertFalse((master_root / f_added_rel).exists())
            self.assertFalse((master_root / asb_rel / "sub_new").exists())
            self.assertEqual((master_root / f_existing_rel).read_bytes(), b"OLD_MASTER_DATA_V1")
            self.assertEqual((master_root / f_patched_rel).read_bytes(), b"OFFICIAL_HOYO_PATCH_V3")
            self.assertNotIn(asb_rel, mcc.get_whitelist(base)["entries"])

            # Revert suppression guard: next ON-mode evaluation does NOT auto-apply same folder/action
            self.assertTrue(aia.is_action_reverted_suppressed(asb_rel, "merge_and_whitelist", base))
            next_res = aia.evaluate_clone_changes(
                records[:1],
                clone_lv="lv_game_pc2",
                trigger="auto_merge",
                base=base,
                llm_fn=fake_llm,
                searxng_fn=self._fake_searxng,
            )
            self.assertEqual(next_res["decisions"][0]["status"], "advisory_logged")
            self.assertFalse(next_res["decisions"][0]["applied"])
            self.assertEqual(next_res["merge_approved_paths"], [])
            self.assertNotIn(asb_rel, mcc.get_whitelist(base)["entries"])

            # Manual Approve & Apply clears the suppression guard and re-applies cleanly
            approved = aia.approve_decision_by_id(next_res["decisions"][0]["id"], base)
            self.assertEqual(approved["status"], "approved_by_user")
            self.assertFalse(aia.is_action_reverted_suppressed(asb_rel, "merge_and_whitelist", base))
            self.assertIn(asb_rel, mcc.get_whitelist(base)["entries"])

    def test_revert_win_redirect_removes_ai_entry_and_preserves_preexisting_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "state"
            master_root = root / "master"
            master_root.mkdir()
            aia.set_config({"mode": "on", "skip_when_vm_running": False}, base)

            # 1) AI creates a brand-new shader redirect for NewRPG/Saved/PSO
            res = aia.evaluate_clone_changes(
                [
                    {
                        "path": "SteamLibrary/steamapps/common/NewRPG/Saved/PSO/dx12.upipelinecache",
                        "status": "eligible",
                        "size": 2048,
                        "game_scope": "steam:newrpg",
                    }
                ],
                clone_lv="lv_game_pc1",
                base=base,
            )
            dec = res["decisions"][0]
            self.assertEqual(dec["status"], "applied")
            self.assertTrue(
                any(
                    e["master_rel_path"] == "SteamLibrary/steamapps/common/NewRPG/Saved/PSO"
                    for e in wr.get_redirects(base)["entries"]
                )
            )

            # Revert removes AI-created redirect and syncs /.nas_client_local_paths.txt
            reverted = aia.revert_decision_by_id(dec["id"], base, master_mount_root=master_root)
            self.assertEqual(reverted["status"], "reverted")
            self.assertFalse(
                any(
                    e["master_rel_path"] == "SteamLibrary/steamapps/common/NewRPG/Saved/PSO"
                    for e in wr.get_redirects(base)["entries"]
                )
            )
            self.assertTrue((master_root / wr.MASTER_CLIENT_LOCAL_FILENAME).is_file())
            self.assertNotIn(
                "NewRPG/Saved/PSO",
                (master_root / wr.MASTER_CLIENT_LOCAL_FILENAME).read_text(encoding="utf-8"),
            )

            # 2) Pre-existing default redirect (wuwa_pso) is NEVER deleted on revert
            res2 = aia.evaluate_clone_changes(
                [
                    {
                        "path": "SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/PSO/s.upipelinecache",
                        "status": "eligible",
                        "size": 2048,
                        "game_scope": "steam:wuthering waves",
                    }
                ],
                clone_lv="lv_game_pc1",
                base=base,
            )
            dec2 = res2["decisions"][0]
            self.assertFalse(dec2["applied_effect"]["created"])
            aia.revert_decision_by_id(dec2["id"], base)
            self.assertTrue(
                any(e["id"] == "wuwa_pso" for e in wr.get_redirects(base)["entries"])
            )

    def test_nightly_deferral_dedup_process_pending_unload_and_schedule_units(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "state"
            sysd = root / "systemd"
            aia.set_config(
                {
                    "mode": "on",
                    "skip_when_vm_running": True,
                    "defer_llm_to_schedule": True,
                    "schedule_times": "03:15",
                    "unload_after_batch": True,
                },
                base,
            )

            def fail_llm(*_a, **_kw):
                raise AssertionError("Daytime deferral should NOT call LLM")

            def fail_searx(*_a, **_kw):
                raise AssertionError("Daytime deferral should NOT call SearXNG")

            records = [
                # Fast-path folder resolves immediately even during daytime deferral
                {
                    "path": "SteamLibrary/steamapps/common/NewGame/Saved/PSO/dx12.upipelinecache",
                    "status": "eligible",
                    "size": 4096,
                    "game_scope": "steam:newgame",
                },
                # 2 unknown folders deferred to nightly batch
                {
                    "path": "hoyo/Star Rail Games/StarRail_Data/Persistent/Asb/Windows/a.block",
                    "status": "eligible",
                    "size": 8192,
                    "game_scope": "hoyo:star rail games",
                },
                {
                    "path": "hoyo/Star Rail Games/StarRail_Data/Persistent/IFix/p.bytes",
                    "status": "eligible",
                    "size": 4096,
                    "game_scope": "hoyo:star rail games",
                },
            ]

            res1 = aia.evaluate_clone_changes(
                records,
                clone_lv="lv_game_pc1",
                base=base,
                allow_defer=True,
                llm_fn=fail_llm,
                searxng_fn=fail_searx,
            )
            self.assertEqual(res1["deferred_count"], 2)
            self.assertEqual(aia.decision_stats(base)["pending_llm"], 2)
            self.assertEqual(aia.decision_stats(base)["applied"], 1)

            # Repeat disconnect deduplicates pending_llm entries instead of duplicating rows
            aia.evaluate_clone_changes(
                records[1:2],
                clone_lv="lv_game_pc2",
                base=base,
                allow_defer=True,
                llm_fn=fail_llm,
                searxng_fn=fail_searx,
            )
            self.assertEqual(aia.decision_stats(base)["pending_llm"], 2)

            # Nightly batch processes both pending folders, applies whitelist, and unloads Ollama (keep_alive=0)
            unload_payloads: list[dict[str, object]] = []
            synced_master = []

            def ok_llm(_s: str, user: str, _c):
                if "IFix" in user:
                    return {
                        "category": "shader_cache",
                        "action": "add_win_redirect",
                        "confidence": 0.94,
                        "redirect_kind": "shader_cache",
                        "reason": "Test redirect from nightly batch.",
                    }
                return {
                    "category": "shared_game_asset",
                    "action": "merge_and_whitelist",
                    "confidence": 0.95,
                    "redirect_kind": "none",
                    "reason": "Shared HoYo asset pack.",
                }

            def fake_unload_http(url: str, *, payload=None, **_kw):
                assert url.endswith("/api/chat")
                assert isinstance(payload, dict)
                unload_payloads.append(dict(payload))
                return {"done": True, "done_reason": "unload"}

            with mock.patch("nas_common.get_incus_vm_state", return_value="STOPPED"):
                batch = aia.process_pending_decisions(
                    base,
                    sync_master_fn=lambda: synced_master.append(True),
                    llm_fn=ok_llm,
                    searxng_fn=self._fake_searxng,
                    http_json_fn=fake_unload_http,
                )
            self.assertTrue(batch["ok"])
            self.assertEqual(batch["processed"], 2)
            self.assertEqual(batch["succeeded"], 2)
            self.assertTrue(batch["unloaded"])
            self.assertEqual(len(unload_payloads), 1)
            self.assertEqual(unload_payloads[0]["keep_alive"], 0)
            self.assertEqual(len(synced_master), 1)
            self.assertEqual(aia.decision_stats(base)["pending_llm"], 0)

            # Second run with 0 pending exits cleanly without calling Ollama
            empty_batch = aia.process_pending_decisions(base, http_json_fn=fake_unload_http)
            self.assertEqual(empty_batch["processed"], 0)
            self.assertFalse(empty_batch["unloaded"])
            self.assertEqual(len(unload_payloads), 1)

            # Pre-VM-start unload hook sends keep_alive=0
            vm_unload = aia.unload_llm_before_vm_start(base, http_json_fn=fake_unload_http)
            self.assertTrue(vm_unload["unloaded"])
            self.assertEqual(len(unload_payloads), 2)

            # Systemd timer generator & installer
            cmds: list[list[str]] = []

            def fake_run(cmd: list[str]):
                cmds.append(cmd)
                return (0, "", "")

            sched_res = aia.manage_ai_schedule(
                "install",
                times="03:15,05:15",
                systemd_dir=sysd,
                base=base,
                run_as_user="nasuser",
                run_cmd_fn=fake_run,
            )
            self.assertTrue(sched_res["ok"])
            self.assertEqual(sched_res["times"], "03:15,05:15")
            timer_txt = (sysd / aia.AI_TIMER_UNIT).read_text(encoding="utf-8")
            svc_txt = (sysd / aia.AI_SERVICE_UNIT).read_text(encoding="utf-8")
            self.assertIn("OnCalendar=*-*-* 03,05:15:00", timer_txt)
            self.assertIn("process-pending", svc_txt)
            self.assertIn(["systemctl", "daemon-reload"], cmds)
            self.assertIn(["systemctl", "enable", "--now", aia.AI_TIMER_UNIT], cmds)

    def test_immediate_disconnect_triage_manifest_recognition_and_30min_vm_schedule_guard(self) -> None:
        from datetime import datetime

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "state"
            sched_cfg = root / "nas-game-updater.env"
            sysd = root / "systemd"
            sysd.mkdir()

            manifest_yaml = (
                SAMPLE_LUDUSAVI_YAML
                + '\n"Untagged Game":\n  files:\n    "<base>/SaveSlot": {}\n'
                + '\n"Deep Platform Game":\n  files:\n    "<base>/Client/Saved/Settings/WindowsNoEditor/user.ini":\n      tags:\n        - config\n'
            )
            aia.sync_ludusavi_manifest(
                {"ludusavi_url": "https://example.invalid/manifest.yaml"},
                base,
                fetch_fn=lambda _u, _t: manifest_yaml.encode("utf-8"),
            )
            # Also add a custom win_redirects.json entry (synced to /.nas_redirects.json)
            existing_reds = list(wr.get_redirects(base)["entries"])
            existing_reds.append(
                {
                    "id": "custom_manifest_dir",
                    "kind": "config",
                    "master_rel_path": "SteamLibrary/steamapps/common/MyApp/ProfileStore",
                    "windows_target": r"C:\GameData\MyApp\ProfileStore",
                    "seed_defaults": True,
                    "enabled": True,
                }
            )
            wr.set_redirects(existing_reds, base)
            aia.set_config({"mode": "advisory", "skip_when_vm_running": False}, base)

            # 1) All changed files recognized by Ludusavi manifest JSON or win_redirects manifest
            #    -> resolve_fast_and_cached_advisory returns 0 unrecognized records (no LLM worker needed!)
            recognized_records = [
                {
                    "path": "SteamLibrary/steamapps/common/Untagged Game/SaveSlot/slot1.sav",
                    "status": "eligible",
                    "size": 2048,
                    "game_scope": "steam:untagged game",
                },
                {
                    "path": "SteamLibrary/steamapps/common/Deep Platform Game/Client/Saved/Settings/WindowsNoEditor/user.ini",
                    "status": "eligible",
                    "size": 1024,
                    "game_scope": "steam:deep platform game",
                },
                {
                    "path": "SteamLibrary/steamapps/common/MyApp/ProfileStore/profile.bin",
                    "status": "eligible",
                    "size": 4096,
                    "game_scope": "steam:myapp",
                },
            ]
            fast_only = aia.resolve_fast_and_cached_advisory(
                recognized_records,
                clone_lv="lv_game_pc1",
                trigger="auto_merge",
                base=base,
            )
            self.assertEqual(fast_only["unrecognized_records"], [])
            self.assertEqual(len(fast_only["resolved_decisions"]), 3)
            sources = {
                d["target_path"]: d["grounding"]["decision_source"]
                for d in fast_only["resolved_decisions"]
            }
            self.assertEqual(
                sources["SteamLibrary/steamapps/common/Untagged Game/SaveSlot"],
                "deterministic_rule:ludusavi_config",
            )
            self.assertEqual(
                sources["SteamLibrary/steamapps/common/Deep Platform Game/Client/Saved/Settings"],
                "deterministic_rule:ludusavi_config",
            )
            self.assertEqual(
                sources["SteamLibrary/steamapps/common/MyApp/ProfileStore"],
                "deterministic_rule:win_redirects_manifest",
            )

            # 2) Unrecognized file mixed with recognized file -> ONLY unrecognized file sent to LLM
            unknown_rec = {
                "path": "hoyo/Star Rail Games/StarRail_Data/Persistent/MysteryPack/p01.block",
                "status": "eligible",
                "size": 16384,
                "game_scope": "hoyo:star rail games",
            }
            mixed = aia.resolve_fast_and_cached_advisory(
                [*recognized_records[:1], unknown_rec],
                clone_lv="lv_game_pc1",
                trigger="auto_merge",
                base=base,
            )
            self.assertEqual(len(mixed["unrecognized_records"]), 1)
            self.assertEqual(mixed["unrecognized_records"][0]["path"], unknown_rec["path"])

            # 3) By default (defer_llm_to_schedule=False), allow_defer=True still runs LLM immediately!
            llm_calls: list[str] = []

            def ok_llm(_s: str, user: str, _c):
                llm_calls.append(user)
                return {
                    "category": "shared_game_asset",
                    "action": "merge_and_whitelist",
                    "confidence": 0.94,
                    "redirect_kind": "none",
                    "reason": "Shared HoYo asset pack.",
                }

            with mock.patch.object(aia, "check_vm_schedule_blocks_ai", return_value=None):
                eval_res = aia.evaluate_clone_changes(
                    mixed["unrecognized_records"],
                    clone_lv="lv_game_pc1",
                    base=base,
                    allow_defer=True,
                    llm_fn=ok_llm,
                    searxng_fn=self._fake_searxng,
                )
            self.assertEqual(eval_res["deferred_count"], 0)
            self.assertEqual(len(llm_calls), 1)
            self.assertEqual(eval_res["decisions"][0]["status"], "advisory_logged")

            # 4) 30-minute VM update schedule guard boundary checks (config file)
            sched_cfg.write_text("VM_UPDATE_TIMES=04:00,06:00,08:00\n", encoding="utf-8")

            def _local_ts(hour: int, minute: int, second: int = 0) -> float:
                return datetime(2026, 12, 26, hour, minute, second).astimezone().timestamp()

            # 03:29:59 -> 30m01s before 04:00 -> ALLOWED
            self.assertIsNone(
                aia.check_vm_schedule_blocks_ai(
                    base=base,
                    now_ts=_local_ts(3, 29, 59),
                    schedule_config=sched_cfg,
                    systemd_dir=sysd,
                )
            )
            # 03:30:00 -> exactly 30m before 04:00 -> BLOCKED
            blk_30 = aia.check_vm_schedule_blocks_ai(
                base=base,
                now_ts=_local_ts(3, 30, 0),
                schedule_config=sched_cfg,
                systemd_dir=sysd,
            )
            self.assertIsNotNone(blk_30)
            self.assertIn("04:00", blk_30)
            # 03:45:00 -> 15m before 04:00 -> BLOCKED
            blk_15 = aia.check_vm_schedule_blocks_ai(
                base=base,
                now_ts=_local_ts(3, 45, 0),
                schedule_config=sched_cfg,
                systemd_dir=sysd,
            )
            self.assertIsNotNone(blk_15)
            # 04:00:00 -> 0m before 04:00 -> BLOCKED
            self.assertIsNotNone(
                aia.check_vm_schedule_blocks_ai(
                    base=base,
                    now_ts=_local_ts(4, 0, 0),
                    schedule_config=sched_cfg,
                    systemd_dir=sysd,
                )
            )
            # 04:05:00 -> next is 06:00 (115m away) -> ALLOWED
            self.assertIsNone(
                aia.check_vm_schedule_blocks_ai(
                    base=base,
                    now_ts=_local_ts(4, 5, 0),
                    schedule_config=sched_cfg,
                    systemd_dir=sysd,
                )
            )
            # Midnight wrap-around: VM_UPDATE_TIMES=00:15 at 23:50:00 -> 25m away -> BLOCKED
            sched_cfg.write_text("VM_UPDATE_TIMES=00:15\n", encoding="utf-8")
            blk_midnight = aia.check_vm_schedule_blocks_ai(
                base=base,
                now_ts=_local_ts(23, 50, 0),
                schedule_config=sched_cfg,
                systemd_dir=sysd,
            )
            self.assertIsNotNone(blk_midnight)
            self.assertIn("00:15", blk_midnight)

            # 5) Systemd timer checks (active within 30m -> BLOCKED; active >30m -> ALLOWED; disabled -> ALLOWED)
            now_fixed = _local_ts(12, 0, 0)
            blk_sd = aia.check_vm_schedule_blocks_ai(
                base=base,
                now_ts=now_fixed,
                schedule_config=sched_cfg,
                systemd_dir=sysd,
                query_timer_fn=lambda u: (
                    {
                        "LoadState": "loaded",
                        "ActiveState": "active",
                        "UnitFileState": "enabled",
                        "NextElapseUSecRealtime": f"@{now_fixed + 15 * 60:.6f}",
                    }
                    if u == "nas-game-updater-vm.timer"
                    else {"LoadState": "not-found", "ActiveState": "inactive"}
                ),
            )
            self.assertIsNotNone(blk_sd)

            ok_sd_far = aia.check_vm_schedule_blocks_ai(
                base=base,
                now_ts=now_fixed,
                schedule_config=sched_cfg,
                systemd_dir=sysd,
                query_timer_fn=lambda u: (
                    {
                        "LoadState": "loaded",
                        "ActiveState": "active",
                        "UnitFileState": "enabled",
                        "NextElapseUSecRealtime": f"@{now_fixed + 45 * 60:.6f}",
                    }
                    if u == "nas-game-updater-vm.timer"
                    else {"LoadState": "not-found", "ActiveState": "inactive"}
                ),
            )
            self.assertIsNone(ok_sd_far)

            # Installed & disabled timer must NOT fall back to stale config times
            sched_cfg.write_text("VM_UPDATE_TIMES=12:10\n", encoding="utf-8")
            ok_sd_disabled = aia.check_vm_schedule_blocks_ai(
                base=base,
                now_ts=now_fixed,
                schedule_config=sched_cfg,
                systemd_dir=sysd,
                query_timer_fn=lambda u: (
                    {
                        "LoadState": "loaded",
                        "ActiveState": "inactive",
                        "UnitFileState": "disabled",
                        "NextElapseUSecRealtime": "n/a",
                    }
                    if u == "nas-game-updater-vm.timer"
                    else {"LoadState": "not-found", "ActiveState": "inactive"}
                ),
            )
            self.assertIsNone(ok_sd_disabled)

            # 6) When VM update is within 30m, ALL AI triage entry points refuse to start SearXNG/LLM
            def fail_never(*_a, **_kw):
                raise AssertionError("AI triage must NOT start within 30m of a scheduled VM update")

            self.assertFalse(
                aia.should_run_disconnect_triage(
                    base,
                    now_ts=_local_ts(12, 0, 0),
                    schedule_config=sched_cfg,
                    systemd_dir=sysd,
                )
            )
            with mock.patch.object(
                aia,
                "check_vm_schedule_blocks_ai",
                return_value="Skipped AI triage: VM update scheduled at 12:10 (in 10m, within 30m guard window).",
            ):
                cls_res = aia.classify_folder_with_ai(
                    game_name="UnknownGame",
                    game_scope="steam:unknowngame",
                    target_path="SteamLibrary/steamapps/common/UnknownGame/UnseenDir",
                    extensions=[".dat"],
                    sample_files=["x.dat"],
                    base=base,
                    llm_fn=fail_never,
                    searxng_fn=fail_never,
                )
                self.assertIsNotNone(cls_res["error"])
                self.assertEqual(cls_res["grounding"]["decision_source"], "vm_schedule_guard")

                # Warmup skips cleanly without touching Ollama
                warm_res = aia.warmup_llm(base=base, http_json_fn=fail_never)
                self.assertTrue(warm_res["skipped"])

                # Detached payload worker skips cleanly without calling LLM
                payload_p = root / "p.json"
                payload_p.write_text(
                    json.dumps(
                        {
                            "clone_lv": "lv_game_pc1",
                            "trigger": "auto_merge",
                            "expected_mode": "advisory",
                            "records": [unknown_rec],
                        }
                    ),
                    encoding="utf-8",
                )
                tp_res = aia.triage_payload_file(
                    payload_p,
                    base=base,
                    llm_fn=fail_never,
                    searxng_fn=fail_never,
                )
                self.assertTrue(tp_res["skipped"])
                self.assertEqual(tp_res["decisions_logged"], 0)

                # ai_triage_clone skips immediately without mounting
                class _SilentLog:
                    def log(self, _m: str) -> None:
                        pass

                triage_cfg = mcc.CloneChangeConfig(
                    state_dir_path=base,
                    log_dir=root / "logs",
                    lock_file=root / "lock",
                )
                t_res = mcc.ai_triage_clone(triage_cfg, "lv_game_pc1", _SilentLog())
                self.assertTrue(t_res["skipped"])
                self.assertIn("VM update scheduled", t_res["reason"])


class CockpitAiApiTests(unittest.TestCase):
    def _make_paths(self, tmp: Path) -> api.ApiPaths:
        return api.ApiPaths(
            repo_dir=REPO_DIR,
            schedule_config=tmp / "sched.env",
            watcher_config=tmp / "watch.env",
            systemd_dir=tmp / "systemd",
            log_dir=tmp / "logs",
            lock_file=tmp / "updater.lock",
            vg="vg_raid0",
            master_lv="lv_game_master",
            thinpool_lv="thinpool_game",
            vm_name="tiny10",
            mount_dir=tmp / "mnt",
            run_as_user="nasuser",
            python_bin=sys.executable,
            env_file=tmp / ".env",
            master_lio_backup=tmp / "lio.json",
            vm_status_log=tmp / "fco.log",
            clone_state_dir=tmp / "state",
            maintenance_state_dir=tmp / "maint",
        )

    def test_cockpit_ai_endpoints_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._make_paths(Path(tmp))

            st = api.cmd_ai_status(paths, argparse.Namespace(limit=50))
            self.assertTrue(st["ok"])
            self.assertEqual(st["config"]["mode"], "off")
            self.assertEqual(st["config"]["model"], "qwen3.5:2b")
            self.assertEqual(st["config"]["keep_alive"], "5m")
            self.assertTrue(st["config"]["enable_fast_rules"])
            self.assertFalse(st["config"]["defer_llm_to_schedule"])
            self.assertEqual(st["config"]["vm_schedule_guard_minutes"], 30)
            self.assertEqual(st["ai_schedule"]["times"], "03:15")

            with mock.patch.object(api, "require_privileged", return_value=None):
                payload_in = json.dumps(
                    {"mode": "advisory", "model": "qwen3:4b", "searxng_url": "http://127.0.0.1:8080"}
                )
                with mock.patch.object(sys, "stdin", io.StringIO(payload_in)):
                    saved = api.cmd_ai_set_config(
                        paths,
                        argparse.Namespace(config_stdin=True, mode=None, model=None),
                    )
                self.assertTrue(saved["ok"])
                self.assertEqual(saved["config"]["mode"], "advisory")
                self.assertEqual(saved["config"]["model"], "qwen3:4b")

                # Record a decision, approve it, then clear log
                dec = aia.record_decision(
                    {
                        "mode": "advisory",
                        "trigger": "manual_scan_triage",
                        "game_scope": "steam:mygame",
                        "game_name": "MyGame",
                        "target_path": "SteamLibrary/steamapps/common/MyGame/Resources",
                        "category": "shared_game_asset",
                        "action": "merge_and_whitelist",
                        "confidence": 0.95,
                        "reason": "Voice packs",
                    },
                    paths.clone_state_dir,
                )
                decs = api.cmd_ai_decisions(
                    paths,
                    argparse.Namespace(mode="advisory", status=None, category=None, limit=50),
                )
                self.assertEqual(len(decs["decisions"]), 1)

                acted = api.cmd_ai_decision_action(
                    paths,
                    argparse.Namespace(id=dec["id"], action="approve"),
                )
                self.assertTrue(acted["ok"])
                self.assertEqual(acted["decision"]["status"], "approved_by_user")
                self.assertIn(
                    "SteamLibrary/steamapps/common/MyGame/Resources",
                    mcc.get_whitelist(paths.clone_state_dir)["entries"],
                )

                # Revert approved decision via Cockpit API -> removes whitelist entry
                reverted = api.cmd_ai_decision_action(
                    paths,
                    argparse.Namespace(id=dec["id"], action="revert", force_files=False),
                )
                self.assertTrue(reverted["ok"])
                self.assertEqual(reverted["decision"]["status"], "reverted")
                self.assertNotIn(
                    "SteamLibrary/steamapps/common/MyGame/Resources",
                    mcc.get_whitelist(paths.clone_state_dir)["entries"],
                )

                # Nightly AI schedule & process-pending Cockpit API endpoints
                sched_out = api.cmd_ai_schedule(
                    paths,
                    argparse.Namespace(action="save", times="03:30"),
                )
                self.assertTrue(sched_out["ok"])
                self.assertEqual(sched_out["times"], "03:30")
                pending_out = api.cmd_ai_process_pending(
                    paths,
                    argparse.Namespace(include_errors=False, no_unload=False),
                )
                self.assertTrue(pending_out["ok"])
                self.assertEqual(pending_out["processed"], 0)

                # Re-evaluate an AI error decision via Cockpit API
                err_dec = aia.record_decision(
                    {
                        "mode": "advisory",
                        "trigger": "auto_merge",
                        "game_scope": "steam:mygame",
                        "game_name": "MyGame",
                        "target_path": "SteamLibrary/steamapps/common/MyGame/Logs",
                        "sample_files": ["crash.log"],
                        "category": "suspicious_review",
                        "action": "manual_review",
                        "confidence": 0.0,
                        "reason": "LLM unavailable (timed out)",
                        "status": "error",
                        "applied": False,
                    },
                    paths.clone_state_dir,
                )
                with mock.patch.object(
                    aia,
                    "classify_folder_with_ai",
                    return_value={
                        "verdict": {
                            "category": "ephemeral_junk",
                            "action": "ignore",
                            "confidence": 0.93,
                            "redirect_kind": "none",
                            "reason": "Crash log files.",
                        },
                        "grounding": {"ludusavi_matched": False, "searxng_ok": False, "searxng_hits": []},
                        "error": None,
                    },
                ):
                    reeval = api.cmd_ai_decision_action(
                        paths,
                        argparse.Namespace(id=err_dec["id"], action="reevaluate"),
                    )
                self.assertTrue(reeval["ok"])
                self.assertEqual(reeval["decision"]["id"], err_dec["id"])
                self.assertEqual(reeval["decision"]["status"], "advisory_logged")
                self.assertEqual(reeval["decision"]["category"], "ephemeral_junk")
                self.assertEqual(reeval["stats"]["error"], 0)

                cleared = api.cmd_ai_clear_decisions(paths, argparse.Namespace())
                self.assertEqual(cleared["cleared"], 2)

                # Plain-text client_local_paths.txt Cockpit endpoints
                txt_in = "shader_cache | SteamLibrary/steamapps/common/MyGame/Saved/PSO\n"
                with mock.patch.object(sys, "stdin", io.StringIO(txt_in)):
                    saved_txt = api.cmd_ai_save_client_paths(
                        paths, argparse.Namespace(text_stdin=True)
                    )
                self.assertTrue(saved_txt["ok"])
                self.assertEqual(len(saved_txt["client_local_paths"]["entries"]), 1)
                fetched_txt = api.cmd_ai_client_paths(paths, argparse.Namespace())
                self.assertIn("MyGame/Saved/PSO", fetched_txt["client_local_paths"]["text"])

                # Warm-up endpoint passes normalized config to warmup_llm
                with mock.patch.object(
                    aia,
                    "warmup_llm",
                    return_value={
                        "ok": True,
                        "model": "qwen3.5:2b",
                        "keep_alive": "-1",
                        "elapsed_sec": 1.2,
                        "message": "Warmed up 'qwen3.5:2b' in 1.2s.",
                    },
                ) as warm_mock:
                    with mock.patch.object(
                        sys, "stdin", io.StringIO(json.dumps({"model": "qwen3.5:2b", "keep_alive": "-1"}))
                    ):
                        warm_res = api.cmd_ai_warmup(paths, argparse.Namespace(config_stdin=True))
                self.assertTrue(warm_res["ok"])
                self.assertEqual(warm_res["model"], "qwen3.5:2b")
                warm_mock.assert_called_once()

    def test_manual_local_folder_and_merge_decision_buttons(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._make_paths(Path(tmp))
            dec_local = aia.record_decision(
                {
                    "mode": "advisory",
                    "trigger": "manual_scan_triage",
                    "game_scope": "steam:mygame",
                    "game_name": "MyGame",
                    "target_path": "SteamLibrary/steamapps/common/MyGame/Saved/Config",
                    "category": "shared_game_asset",
                    "action": "manual_review",
                    "confidence": 0.5,
                    "reason": "Manual review",
                },
                paths.clone_state_dir,
            )
            dec_merge = aia.record_decision(
                {
                    "mode": "advisory",
                    "trigger": "manual_scan_triage",
                    "game_scope": "steam:mygame",
                    "game_name": "MyGame",
                    "target_path": "SteamLibrary/steamapps/common/MyGame/Content/Pak",
                    "category": "manual_review",
                    "action": "manual_review",
                    "confidence": 0.5,
                    "reason": "Manual review",
                },
                paths.clone_state_dir,
            )

            with mock.patch.object(api, "require_privileged", return_value=None):
                local_res = api.cmd_ai_decision_action(
                    paths, argparse.Namespace(id=dec_local["id"], action="local_folder")
                )
            self.assertTrue(local_res["ok"])
            self.assertEqual(local_res["decision"]["status"], "approved_by_user")
            self.assertTrue(local_res["decision"]["applied"])
            self.assertEqual(local_res["decision"]["action"], "add_win_redirect")
            self.assertEqual(local_res["decision"]["manual_choice"], "local_folder")
            redirects = wr.get_redirects(paths.clone_state_dir)["entries"]
            match = [e for e in redirects if e["master_rel_path"].endswith("MyGame/Saved/Config")]
            self.assertEqual(len(match), 1)
            self.assertEqual(match[0]["kind"], "client_only")
            self.assertTrue(match[0]["windows_target"].startswith("C:\\GameData\\"))
            self.assertIn(
                "MyGame/Saved/Config",
                wr.get_client_local_paths_text(paths.clone_state_dir)["text"],
            )

            with mock.patch.object(api, "require_privileged", return_value=None):
                reverted_local = api.cmd_ai_decision_action(
                    paths, argparse.Namespace(id=dec_local["id"], action="revert", force_files=False)
                )
            self.assertTrue(reverted_local["ok"])
            self.assertFalse(
                any(
                    e["master_rel_path"].endswith("MyGame/Saved/Config")
                    for e in wr.get_redirects(paths.clone_state_dir)["entries"]
                )
            )

            with mock.patch.object(api, "require_privileged", return_value=None):
                merge_res = api.cmd_ai_decision_action(
                    paths, argparse.Namespace(id=dec_merge["id"], action="merge")
                )
            self.assertTrue(merge_res["ok"])
            self.assertEqual(merge_res["decision"]["status"], "approved_by_user")
            self.assertEqual(merge_res["decision"]["action"], "merge_and_whitelist")
            self.assertEqual(merge_res["decision"]["manual_choice"], "merge")
            self.assertIn(
                "SteamLibrary/steamapps/common/MyGame/Content/Pak",
                mcc.get_whitelist(paths.clone_state_dir)["entries"],
            )

            with mock.patch.object(api, "require_privileged", return_value=None):
                reverted_merge = api.cmd_ai_decision_action(
                    paths, argparse.Namespace(id=dec_merge["id"], action="revert", force_files=False)
                )
            self.assertTrue(reverted_merge["ok"])
            self.assertNotIn(
                "SteamLibrary/steamapps/common/MyGame/Content/Pak",
                mcc.get_whitelist(paths.clone_state_dir)["entries"],
            )

    def test_pull_ollama_model_and_cockpit_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._make_paths(Path(tmp))
            captured: dict[str, object] = {}
            progress_lines: list[str] = []

            class FakeProc:
                def __init__(self, output_bytes: bytes, returncode: int = 0) -> None:
                    self.stdout = io.BytesIO(output_bytes)
                    self._rc = returncode
                    self._polled: int | None = None

                def poll(self) -> int | None:
                    return self._polled

                def wait(self, timeout=None) -> int:
                    self._polled = self._rc
                    return self._rc

                def terminate(self) -> None:
                    self._polled = -15

                def kill(self) -> None:
                    self._polled = -9

            def fake_popen(cmd, **kwargs):
                captured["cmd"] = cmd
                captured["env"] = kwargs.get("env") or {}
                return FakeProc(
                    b"\x1b[?25lpulling manifest \r"
                    b"pulling abc123...  50% 250 MB/500 MB\r"
                    b"verifying sha256 digest\n"
                    b"writing manifest\n"
                    b"success\n",
                    returncode=0,
                )

            def fake_http(url: str, **_kwargs):
                self.assertTrue(url.endswith("/api/tags"))
                return {
                    "models": [
                        {"name": "qwen3:0.6b", "size": 548405248},
                        {"name": "qwen3:1.7b", "size": 1400000000},
                    ]
                }

            res = aia.pull_ollama_model(
                "qwen3:0.6b",
                {"provider": "ollama", "llm_url": "http://127.0.0.1:11434/api/chat"},
                paths.clone_state_dir,
                progress_cb=progress_lines.append,
                ollama_bin="/usr/local/bin/ollama",
                popen_fn=fake_popen,
                http_json_fn=fake_http,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["model"], "qwen3:0.6b")
            self.assertEqual(captured["cmd"], ["/usr/local/bin/ollama", "pull", "qwen3:0.6b"])
            self.assertEqual(captured["env"]["OLLAMA_HOST"], "http://127.0.0.1:11434")
            self.assertEqual(len(res["models"]), 2)
            self.assertTrue(any("pulling manifest" in line for line in progress_lines))
            self.assertTrue(any("success" in line for line in progress_lines))

            # Reject bad model name & non-ollama provider
            with self.assertRaises(aia.AiAdvisorError):
                aia.pull_ollama_model("bad; rm -rf /", {"provider": "ollama"}, paths.clone_state_dir)
            with self.assertRaises(aia.AiAdvisorError):
                aia.pull_ollama_model(
                    "qwen3:0.6b", {"provider": "openai_compatible"}, paths.clone_state_dir
                )

            # Non-zero exit raises AiAdvisorError with error tail
            def fail_popen(_cmd, **_kwargs):
                return FakeProc(b"Error: pull model manifest: file does not exist\n", returncode=1)

            with self.assertRaises(aia.AiAdvisorError) as ctx:
                aia.pull_ollama_model(
                    "nonexistent:latest",
                    {"provider": "ollama", "llm_url": "http://127.0.0.1:11434"},
                    paths.clone_state_dir,
                    ollama_bin="/usr/local/bin/ollama",
                    popen_fn=fail_popen,
                )
            self.assertIn("file does not exist", str(ctx.exception))

            # Cockpit API endpoint (non-stream + stream)
            with mock.patch.object(api, "require_privileged", return_value=None):
                with mock.patch.object(aia, "pull_ollama_model") as mock_pull:
                    def fake_pull_side_effect(model, cfg, base, progress_cb=None, **_kw):
                        if progress_cb:
                            progress_cb("pulling manifest")
                            progress_cb("success")
                        return {
                            "ok": True,
                            "model": model,
                            "command": f"ollama pull {model}",
                            "ollama_host": "http://127.0.0.1:11434",
                            "models": [{"name": model, "size_bytes": 548405248}],
                            "models_connected": True,
                            "output_tail": ["success"],
                        }

                    mock_pull.side_effect = fake_pull_side_effect

                    out = api.cmd_ai_pull_model(
                        paths,
                        argparse.Namespace(
                            model="qwen3:0.6b",
                            provider="ollama",
                            llm_url="http://127.0.0.1:11434",
                            stream=False,
                        ),
                    )
                    assert out is not None
                    self.assertTrue(out["ok"])
                    self.assertEqual(out["model"], "qwen3:0.6b")
                    self.assertIn("Pulled Ollama model 'qwen3:0.6b'", out["message"])

                    buf = io.StringIO()
                    with mock.patch.object(sys, "stdout", buf):
                        ret = api.cmd_ai_pull_model(
                            paths,
                            argparse.Namespace(
                                model="gemma3:1b",
                                provider="ollama",
                                llm_url="http://127.0.0.1:11434",
                                stream=True,
                            ),
                        )
                    self.assertIsNone(ret)
                    events = [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]
                    self.assertEqual([e["event"] for e in events], ["start", "progress", "progress", "done"])
                    self.assertEqual(events[-1]["model"], "gemma3:1b")

                with self.assertRaises(api.ApiError) as err_ctx:
                    api.cmd_ai_pull_model(
                        paths,
                        argparse.Namespace(
                            model="qwen3:0.6b",
                            provider="openai_compatible",
                            llm_url="http://127.0.0.1:11434",
                            stream=False,
                        ),
                    )
                self.assertEqual(err_ctx.exception.code, "VALIDATION_ERROR")

    def test_state_dir_reads_dotenv_and_env_override(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text("NAS_CLONE_STATE_DIR=/tmp/dotenv_ai_state\n", encoding="utf-8")
            with (
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch.object(aia.nc, "get_dotenv_path", return_value=env_path),
            ):
                os.environ.pop("NAS_CLONE_STATE_DIR", None)
                self.assertEqual(aia.state_dir(), Path("/tmp/dotenv_ai_state"))
                self.assertEqual(aia.state_dir("/tmp/explicit_ai"), Path("/tmp/explicit_ai"))

                os.environ["NAS_CLONE_STATE_DIR"] = "/tmp/env_ai_state"
                self.assertEqual(aia.state_dir(), Path("/tmp/env_ai_state"))

                os.environ.pop("NAS_CLONE_STATE_DIR", None)
                env_path.write_text("", encoding="utf-8")
                self.assertEqual(aia.state_dir(), aia.DEFAULT_STATE_DIR)

    def test_get_next_vm_update_schedule_picks_earliest_active_timer(self) -> None:
        now = 1700000000.0
        t_later = now + 7200.0
        t_earlier = now + 1800.0
        props_map = {
            "later.timer": {
                "LoadState": "loaded",
                "ActiveState": "active",
                "NextElapseUSecRealtime": str(int(t_later * 1_000_000)),
            },
            "earlier.timer": {
                "LoadState": "loaded",
                "ActiveState": "active",
                "NextElapseUSecRealtime": str(int(t_earlier * 1_000_000)),
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            res = aia.get_next_vm_update_schedule(
                now_ts=now,
                systemd_dir=Path(tmp),
                schedule_config=Path(tmp) / "missing.conf",
                timer_units=("later.timer", "earlier.timer"),
                query_timer_fn=lambda u: props_map[u],
            )
        self.assertTrue(res["scheduled"])
        self.assertEqual(res["timer_unit"], "earlier.timer")
        self.assertAlmostEqual(res["next_ts"], t_earlier, places=2)

    def test_evaluate_clone_changes_requires_created_true_for_redirects_added(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            aia._atomic_write_json(aia.config_path(root), {"mode": "on"})
            report = {
                "clone": "lv_game_pc1",
                "files": [
                    {"path": "GameA/Config/cfg.ini", "size": 100, "status": "eligible", "reason": "ok"},
                    {"path": "GameB/Config/cfg.ini", "size": 100, "status": "eligible", "reason": "ok"},
                ],
            }
            fake_recs = [
                {
                    "id": "dec1",
                    "status": "applied",
                    "applied": True,
                    "action": "add_win_redirect",
                    "category": "per_pc_config",
                    "applied_effect": {"type": "win_redirect", "created": False},
                },
                {
                    "id": "dec2",
                    "status": "applied",
                    "applied": True,
                    "action": "add_win_redirect",
                    "category": "per_pc_config",
                    "applied_effect": {"type": "win_redirect", "created": True},
                },
            ]
            with (
                mock.patch.object(aia, "classify_folder_with_ai", return_value={"category": "per_pc_config", "action": "add_win_redirect", "confidence": 0.95, "reason": "cfg"}),
                mock.patch.object(aia, "_finalize_and_log_decision", side_effect=fake_recs),
            ):
                out = aia.evaluate_clone_changes(report["files"], clone_lv="lv_game_pc1", base=root)
        self.assertEqual(out["redirects_added"], ["GameB/Config"])

    def test_process_pending_decisions_skips_sync_when_not_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            aia._atomic_write_json(aia.config_path(root), {"mode": "on"})
            aia._atomic_write_json(
                aia.decisions_path(root),
                {
                    "version": 1,
                    "decisions": [
                        {
                            "id": "dec_pend",
                            "status": "pending_llm",
                            "target_path": "GameA/Config",
                            "sample_files": ["GameA/Config/cfg.ini"],
                            "extensions": [".ini"],
                            "file_count": 1,
                            "total_bytes": 100,
                            "has_blocked_binaries": False,
                            "clone": "lv_game_pc1",
                        }
                    ],
                },
            )
            fake_cls = {
                "category": "per_pc_config",
                "action": "add_win_redirect",
                "confidence": 0.95,
                "reason": "config",
                "source": "llm",
            }
            fake_outcome = {
                "status": "applied",
                "category": "per_pc_config",
                "action": "add_win_redirect",
                "redirect_kind": "config",
                "reason": "config",
                "confidence": 0.95,
                "grounding": {"fast_rule": False},
                "applied": True,
                "applied_summary": "already present",
                "applied_effect": {"type": "win_redirect", "created": False},
            }
            sync_mock = mock.MagicMock()
            with (
                mock.patch.object(aia, "classify_folder_with_ai", return_value=fake_cls),
                mock.patch.object(aia, "_compute_decision_outcome", return_value=fake_outcome),
            ):
                res = aia.process_pending_decisions(base=root, sync_master_fn=sync_mock)
        self.assertEqual(res["redirects_added"], [])
        sync_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
