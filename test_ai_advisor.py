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
            self.assertEqual(cfg["keep_alive"], "-1")
            self.assertTrue(cfg["enable_fast_rules"])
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
        self.assertEqual(sent["keep_alive"], -1)
        self.assertIsInstance(sent["keep_alive"], int)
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
            aia.set_config({"mode": "advisory", "skip_when_vm_running": False}, base)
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
            aia.set_config({"mode": "advisory", "skip_when_vm_running": False}, base)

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
            aia.set_config({"mode": "advisory", "skip_when_vm_running": False}, base)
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
            aia.set_config({"mode": "advisory", "skip_when_vm_running": False}, base)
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
            aia.set_config({"mode": "advisory", "skip_when_vm_running": False}, base)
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
            aia.set_config({"mode": "advisory", "skip_when_vm_running": False}, base)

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

            # 1) Ludusavi index is parsed from disk once and reused in memory
            orig_read_json = aia._read_json
            ludu_reads = 0

            def counting_read_json(p: Path):
                nonlocal ludu_reads
                if p.name == aia.LUDUSAVI_INDEX_FILENAME:
                    ludu_reads += 1
                return orig_read_json(p)

            with mock.patch.object(aia, "_read_json", side_effect=counting_read_json):
                h1 = aia.lookup_ludusavi("Wuthering Waves", appid="3513350", base=base)
                h2 = aia.lookup_ludusavi("Wuthering Waves", appid="3513350", base=base)
                h3 = aia.lookup_ludusavi("Elden Ring", appid="1245620", base=base)
            self.assertTrue(h1["matched"] and h2["matched"] and h3["matched"])
            self.assertEqual(ludu_reads, 1)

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
            self.assertEqual(warm["keep_alive"], "-1")
            self.assertEqual(warm["prompt_eval_count"], 370)
            self.assertEqual(len(seen_payloads), 2)
            self.assertFalse(seen_payloads[0]["think"])
            self.assertNotIn("think", seen_payloads[1])
            self.assertEqual(seen_payloads[0]["keep_alive"], -1)
            self.assertIsInstance(seen_payloads[0]["keep_alive"], int)
            self.assertEqual(seen_payloads[0]["options"]["num_predict"], 1)
            self.assertEqual(seen_payloads[0]["messages"][0]["content"], aia._SYSTEM_PROMPT)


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
            self.assertEqual(st["config"]["keep_alive"], "-1")
            self.assertTrue(st["config"]["enable_fast_rules"])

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


if __name__ == "__main__":
    unittest.main()
