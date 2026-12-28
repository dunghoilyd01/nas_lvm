#!/usr/bin/env python3
"""Unit & regression tests for nas_updater memory optimizations."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent
for _p in (REPO_DIR, REPO_DIR / "cockpit", REPO_DIR / "steamcmd", REPO_DIR / "hoyo_sophon"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import ai_advisor as aia
import merge_clone_changes as mcc
import nas_common as nc
import watch_clones as wc


SAMPLE_YAML = """\
Wuthering Waves:
  files:
    "<base>/Client/Saved/Config/WindowsNoEditor":
      tags:
        - config
  steam:
    id: 3513350
Custom Indie Game:
  files:
    "<base>/UserSettings":
      tags:
        - config
"""


class MemoryOptimizationTests(unittest.TestCase):
    def test_ludusavi_sqlite_sidecar_and_legacy_json_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = aia.cache_dir(base)
            cdir.mkdir(parents=True, exist_ok=True)

            # Seed stale legacy JSON to verify sync cleans it up
            legacy_idx = cdir / aia.LUDUSAVI_INDEX_FILENAME
            legacy_idx.write_text('{"version":1,"game_count":0,"by_name":{},"by_steam":{}}', encoding="utf-8")

            res = aia.sync_ludusavi_manifest(
                {"ludusavi_url": "https://example.invalid/manifest.yaml"},
                base,
                fetch_fn=lambda _u, _t: SAMPLE_YAML.encode("utf-8"),
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["game_count"], 2)
            self.assertEqual(res["steam_index_count"], 1)
            self.assertTrue((cdir / aia.LUDUSAVI_DB_FILENAME).is_file())
            self.assertTrue((cdir / aia.LUDUSAVI_META_FILENAME).is_file())
            self.assertFalse(legacy_idx.exists())

            # ludusavi_cache_status reads tiny sidecar only (no sqlite open)
            with mock.patch.object(aia, "_read_ludusavi_sqlite_meta", side_effect=AssertionError("should use meta sidecar")):
                st = aia.ludusavi_cache_status(base)
            self.assertTrue(st["cached"])
            self.assertEqual(st["game_count"], 2)
            self.assertEqual(st["steam_index_count"], 1)

            # SQLite lookups: Steam AppID, exact name, fuzzy name
            h_steam = aia.lookup_ludusavi("Wrong Alias", appid="3513350", base=base)
            self.assertTrue(h_steam["matched"])
            self.assertEqual(h_steam["source"], "ludusavi:steam_appid:3513350")
            self.assertEqual(h_steam["game_name"], "Wuthering Waves")

            h_exact = aia.lookup_ludusavi("Custom Indie Game", base=base)
            self.assertTrue(h_exact["matched"])
            self.assertEqual(h_exact["source"], "ludusavi:exact_name")

            h_fuzzy = aia.lookup_ludusavi("Custom Indie", base=base)
            self.assertTrue(h_fuzzy["matched"])
            self.assertEqual(h_fuzzy["source"], "ludusavi:fuzzy_name")

            # Legacy JSON-only fallback generates sidecar once on status poll
            (cdir / aia.LUDUSAVI_DB_FILENAME).unlink()
            (cdir / aia.LUDUSAVI_META_FILENAME).unlink()
            parsed = aia.parse_ludusavi_manifest_text(SAMPLE_YAML)
            parsed["synced_at"] = 1700000000.0
            parsed["source_url"] = "https://example.invalid/manifest.yaml"
            legacy_idx.write_text(json.dumps(parsed), encoding="utf-8")

            st_leg = aia.ludusavi_cache_status(base)
            self.assertTrue(st_leg["cached"])
            self.assertEqual(st_leg["game_count"], 2)
            self.assertTrue((cdir / aia.LUDUSAVI_META_FILENAME).is_file())

    def test_externalized_merged_files_keeps_decisions_json_small_and_reverts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            master = Path(tmp) / "master"
            master.mkdir()
            rel = "hoyo/TestGame/data/voice_01.pck"
            (master / rel).parent.mkdir(parents=True, exist_ok=True)
            (master / rel).write_bytes(b"VOICE_DATA")

            dec = aia.record_decision(
                {
                    "mode": "on",
                    "status": "applied",
                    "applied": True,
                    "action": "merge_once",
                    "category": "shared_game_asset",
                    "target_path": "hoyo/TestGame/data",
                    "game_scope": "hoyo/TestGame",
                    "game_name": "TestGame",
                    "reason": "Voice pack",
                },
                base=base,
            )
            dec_id = dec["id"]
            import hashlib

            sha = hashlib.sha256(b"VOICE_DATA").hexdigest()
            updated = aia.attach_merged_files_to_decisions(
                [{"path": rel, "overwritten": False, "sha256": sha, "size": 10, "backup_rel_path": ""}],
                {rel: dec_id},
                base=base,
            )
            self.assertEqual(updated, 1)

            # Inline merged_files list must NOT bloat ai_decisions.json
            raw_dec = json.loads(aia.decisions_path(base).read_text(encoding="utf-8"))
            stored = raw_dec["decisions"][0]
            self.assertNotIn("merged_files", stored)
            self.assertEqual(stored["merged_file_count"], 1)
            self.assertEqual(stored["merged_added_count"], 1)
            self.assertEqual(stored["merged_overwritten_count"], 0)
            self.assertTrue(aia.decision_has_merged_files(stored, base))

            manifest_file = aia.merged_files_dir(base) / f"{dec_id}.json"
            self.assertTrue(manifest_file.is_file())
            loaded_files = aia.get_decision_merged_files(stored, base)
            self.assertEqual(len(loaded_files), 1)
            self.assertEqual(loaded_files[0]["path"], rel)

            # Revert rolls back file and cleans up external manifest
            reverted = aia.revert_decision_by_id(dec_id, base, master_mount_root=master)
            self.assertEqual(reverted["status"], "reverted")
            self.assertEqual(reverted["revert_details"]["deleted_added"], 1)
            self.assertFalse((master / rel).exists())
            self.assertFalse(manifest_file.exists())

    def test_unload_llm_before_vm_start_unloads_all_running_models_via_api_ps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            aia.set_config({"provider": "ollama", "model": "qwen3.5:2b", "llm_url": "http://127.0.0.1:11434"}, base)
            ps_responses = iter(
                [
                    {"models": [{"name": "qwen3.5:2b"}, {"name": "other-model:1b"}]},
                    {"models": [{"name": "other-model:1b"}]},
                    {"models": []},
                ]
            )
            unloaded_calls: list[str] = []

            def fake_http(url: str, *, method: str = "GET", payload=None, **_kw):
                if url.endswith("/api/ps") and method == "GET":
                    return next(ps_responses)
                if url.endswith("/api/chat") and method == "POST":
                    assert isinstance(payload, dict)
                    assert payload.get("keep_alive") == 0
                    unloaded_calls.append(str(payload.get("model")))
                    return {"done": True}
                raise AssertionError(f"Unexpected call: {method} {url}")

            with mock.patch.object(aia.time, "sleep", return_value=None):
                res = aia.unload_llm_before_vm_start(base, wait_sec=5.0, http_json_fn=fake_http)

            self.assertTrue(res["ok"])
            self.assertTrue(res["unloaded"])
            self.assertTrue(res["verified_empty"])
            self.assertEqual(unloaded_calls, ["qwen3.5:2b", "other-model:1b"])

    def test_streaming_thin_delta_xml_parser_uses_bounded_memory(self) -> None:
        # Warm xml.etree.ElementTree import before measuring streaming parse memory
        self.assertEqual(nc.parse_thin_delta_changed_blocks("<diff/>"), 0)

        with tempfile.TemporaryDirectory() as tmp:
            xml_path = Path(tmp) / "delta.xml"
            with xml_path.open("w", encoding="utf-8") as fp:
                fp.write('<superblock uuid="" time="0" transaction="1" data_block_size="128">')
                fp.write('<diff left="1" right="2">')
                for i in range(50000):
                    fp.write(f'<same begin="{i * 10}" length="5"/>')
                    fp.write(f'<different begin="{i * 10 + 5}" length="2"/>')
                fp.write('<left_only begin="999999" length="7"/>')
                fp.write('<right_only begin="1000006" length="3"/>')
                fp.write("</diff></superblock>")

            self.assertGreater(xml_path.stat().st_size, 3 * 1024 * 1024)
            tracemalloc.start()
            try:
                with xml_path.open("rb") as stream:
                    changed = nc._parse_thin_delta_stream(stream)
                _cur, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()

        self.assertEqual(changed, 50000 * 2 + 7 + 3)
        # Streaming 3.5+ MiB / 100,000 XML elements must stay O(1) well under 512 KiB
        self.assertLess(peak, 512 * 1024)

    def test_watcher_child_streaming_keeps_only_tail_lines(self) -> None:
        code = (
            "for i in range(5000):\n"
            "    print(f'line-{i}')\n"
            "print('Skipping overlapping run notice')\n"
            "for i in range(5000, 5005):\n"
            "    print(f'tail-{i}')\n"
        )
        rc, overlapping, tail = wc._run_watcher_child(
            [sys.executable, "-c", code],
            timeout=15,
            tail_lines=6,
        )
        self.assertEqual(rc, 0)
        self.assertTrue(overlapping)
        tail_lines = tail.splitlines()
        self.assertEqual(len(tail_lines), 6)
        self.assertEqual(tail_lines[0], "Skipping overlapping run notice")
        self.assertEqual(tail_lines[-1], "tail-5004")

    def test_dir_case_cache_caps_huge_directories_and_still_detects_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            for i in range(10):
                (parent / f"Asset_{i}.pak").write_bytes(b"x")
            cache: dict[Path, dict[str, str] | None] = {}
            with mock.patch.object(mcc, "_DIR_CASE_CACHE_MAX_DIR_ENTRIES", 5):
                # Must detect case-only conflict even while aborting cache population
                conflict = mcc._case_insensitive_conflict(parent, "asset_7.pak", dir_case_cache=cache)
                self.assertEqual(conflict, "Asset_7.pak")
                self.assertIn(parent, cache)
                self.assertIsNone(cache[parent])
                # Subsequent lookup uses streaming fallback and still detects conflict
                conflict2 = mcc._case_insensitive_conflict(parent, "ASSET_2.PAK", dir_case_cache=cache)
                self.assertEqual(conflict2, "Asset_2.pak")
                self.assertIsNone(mcc._case_insensitive_conflict(parent, "Asset_2.pak", dir_case_cache=cache))

    def test_append_history_caps_embedded_file_lists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            big_merged = [{"path": f"hoyo/g/f_{i}.pak", "size": 10} for i in range(500)]
            mcc.append_history(
                "lv_game_pc1",
                {"merged_count": 500, "failed_count": 0, "merged": big_merged, "failed": []},
                base=base,
            )
            hist_path = mcc._clone_path(base, "lv_game_pc1", "history")
            line = hist_path.read_text(encoding="utf-8").strip()
            entry = json.loads(line)
            self.assertEqual(entry["merged_count"], 500)
            self.assertTrue(entry["merged_truncated"])
            self.assertEqual(len(entry["merged"]), mcc._HISTORY_MAX_ITEMS_PER_ENTRY)

    def test_storage_status_include_health_avoids_duplicate_inventory_scan(self) -> None:
        import nas_cockpit_api as api

        fake_inv = {
            "disks": [],
            "pvs": [],
            "vgs": [],
            "lvs": [],
            "md_arrays": [],
            "paths": {},
        }
        fake_health = {
            "overall_raid_status": "none",
            "overall_raid_label": "No RAID Arrays",
            "raid_arrays": [],
            "disk_health": [],
            "smart_cache": {},
        }
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"NAS_CLONE_STATE_DIR": tmp}, clear=False):
                paths = api.ApiPaths.from_env()
            with (
                mock.patch.object(api.sm, "collect_storage_inventory", return_value=fake_inv) as mock_inv,
                mock.patch.object(api.sm, "collect_storage_health", return_value=fake_health) as mock_health,
                mock.patch.object(api.cs, "get_clone_serving_statuses", return_value={}),
                mock.patch.object(api.cs, "get_master_iscsi_status", return_value={}),
            ):
                out = api.cmd_storage_status(paths, include_health=True)
            self.assertTrue(out["ok"])
            self.assertEqual(mock_inv.call_count, 1)
            self.assertEqual(mock_health.call_count, 1)
            self.assertEqual(out["health"]["overall_raid_status"], "none")

    def test_build_user_command_forwards_sophon_tuning_env_vars(self) -> None:
        with (
            mock.patch.object(os, "geteuid", return_value=0),
            mock.patch.object(nc, "lookup_user_info", return_value=(1000, 1000, "/home/nasuser")),
            mock.patch.dict(
                os.environ,
                {
                    "HOYO_THREADS": "4",
                    "DOTNET_gcServer": "0",
                    "DOTNET_GCHeapHardLimit": "0x18000000",
                    "MALLOC_ARENA_MAX": "2",
                },
                clear=False,
            ),
        ):
            wrapped, _env = nc.build_user_command(["echo", "hi"], "nasuser")
        self.assertIn("HOYO_THREADS=4", wrapped)
        self.assertIn("DOTNET_gcServer=0", wrapped)
        self.assertIn("DOTNET_GCHeapHardLimit=0x18000000", wrapped)
        self.assertIn("MALLOC_ARENA_MAX=2", wrapped)

    def test_systemd_installers_include_cgroup_limits_and_hoyo_stagger(self) -> None:
        env = {**os.environ, "RUN_AS_USER": "nasuser"}
        res_w = subprocess.run(
            ["bash", str(REPO_DIR / "install_watcher.sh"), "--print"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        for token in (
            "StartLimitIntervalSec=120",
            "StartLimitBurst=5",
            'Environment="MALLOC_ARENA_MAX=2"',
            "MemoryHigh=256M",
            "MemoryMax=512M",
            "MemorySwapMax=128M",
            "OOMPolicy=kill",
            "TasksMax=64",
        ):
            self.assertIn(token, res_w.stdout)

        res_s = subprocess.run(
            ["bash", str(REPO_DIR / "install_schedule.sh"), "--print"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        for token in (
            'Environment="MALLOC_ARENA_MAX=2"',
            "MemoryMax=512M",
            "MemoryMax=1536M",
            "MemoryMax=1024M",
            "OOMPolicy=kill",
            "TimeoutStopSec=120",
            "RandomizedDelaySec=45s",
        ):
            self.assertIn(token, res_s.stdout)

        ai_svc, _ai_tmr = aia.render_ai_systemd_units("03:15", run_as_user="nasuser")
        self.assertIn("MemoryHigh=256M", ai_svc)
        self.assertIn("MemoryMax=512M", ai_svc)
        self.assertIn("Environment=MALLOC_ARENA_MAX=2", ai_svc)


if __name__ == "__main__":
    unittest.main()
