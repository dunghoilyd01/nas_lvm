#!/usr/bin/env python3
"""Unit tests for merge_clone_changes.py (hold state, scan policy, safe merge)."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import merge_clone_changes as mcc
import nas_common as nc


class _SilentLogger(nc.RunLogger):
    def __init__(self, tmp_dir: Path) -> None:
        super().__init__(tmp_dir, file_prefix="clone-test")
        self.lines: list[str] = []

    def log(self, message: str) -> None:
        self.lines.append(str(message))


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class HoldStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_protection_toggle_persists_and_clears_hold(self) -> None:
        self.assertFalse(mcc.protection_enabled("lv_game_pc1", self.base))
        with mock.patch.object(mcc, "_now", self.clock):
            self.assertTrue(
                mcc.set_protection("lv_game_pc1", True, self.base)["enabled"]
            )
            self.assertTrue(mcc.protection_enabled("lv_game_pc1", self.base))
            self.assertTrue(
                mcc.ensure_hold("lv_game_pc1", 1800.0, base=self.base)["active"]
            )
            self.assertTrue(mcc.set_protection("lv_game_pc1", False, self.base) is not None)

        self.assertFalse(mcc.protection_enabled("lv_game_pc1", self.base))
        hold = mcc.get_hold("lv_game_pc1", self.base, now=self.clock.now)
        self.assertFalse(hold["exists"])
        self.assertFalse(hold["active"])

    def test_hold_lifecycle_expiry_and_extension(self) -> None:
        with mock.patch.object(mcc, "_now", self.clock):
            first = mcc.ensure_hold("lv_game_pc1", 1800.0, base=self.base)
            self.assertTrue(first["active"])
            self.assertAlmostEqual(first["remaining_sec"], 1800.0, delta=1.0)

            # ensure_hold must not shorten or restart an existing hold.
            self.clock.advance(600.0)
            second = mcc.ensure_hold("lv_game_pc1", 60.0, base=self.base)
            self.assertAlmostEqual(
                float(second["hold_until"]), float(first["hold_until"]), delta=0.001
            )

            # A completed scan re-arms the full review window from "now".
            extended = mcc.extend_hold("lv_game_pc1", 1800.0, base=self.base)
            self.assertGreater(float(extended["hold_until"]), float(second["hold_until"]))

            self.clock.advance(1800.0)
            expired = mcc.get_hold("lv_game_pc1", self.base, now=self.clock.now)
            self.assertTrue(expired["exists"])
            self.assertFalse(expired["active"])
            self.assertTrue(expired["expired"])

        self.assertTrue(mcc.clear_hold("lv_game_pc1", self.base))
        self.assertFalse(mcc.clear_hold("lv_game_pc1", self.base))

    def test_collect_states_uses_cached_summary_and_falls_back_when_stale(self) -> None:
        mcc.save_report(
            "lv_game_pc1",
            {
                "scanned_at": self.clock.now,
                "files": [
                    {"path": "a.pak", "status": "eligible", "size": 10},
                    {"path": "b.exe", "status": "blocked", "size": 20},
                ],
            },
            self.base,
        )
        with mock.patch.object(
            mcc, "load_report", side_effect=AssertionError("summary cache was ignored")
        ):
            states = mcc.collect_states(["lv_game_pc1"], self.base)
        self.assertEqual(states[0]["report"]["file_count"], 2)
        self.assertEqual(states[0]["report"]["eligible_count"], 1)

        # Rewrite the report without updating the sidecar: the stale cache must
        # be ignored and the full report parsed instead.
        mcc._atomic_write_json(
            mcc._clone_path(self.base, "lv_game_pc1", "changes"),
            {
                "scanned_at": self.clock.now,
                "files": [{"path": "only.pak", "status": "eligible", "size": 3}],
            },
        )
        states = mcc.collect_states(["lv_game_pc1"], self.base)
        self.assertEqual(states[0]["report"]["file_count"], 1)
        self.assertEqual(states[0]["report"]["eligible_count"], 1)

    def test_state_paths_reject_unsafe_clone_names(self) -> None:
        for name in ("../escape", "a/b", "", "-leading"):
            with self.subTest(name=name):
                with self.assertRaises(mcc.CloneChangesError):
                    mcc.get_hold(name, self.base)

    def test_collect_states_includes_protection_hold_and_report_summary(self) -> None:
        with mock.patch.object(mcc, "_now", self.clock):
            mcc.set_protection("lv_game_pc1", True, self.base)
            mcc.ensure_hold("lv_game_pc1", 1800.0, base=self.base)
        mcc.save_report(
            "lv_game_pc1",
            {
                "scanned_at": self.clock.now,
                "last_merge_at": self.clock.now,
                "files": [
                    {"path": "a.pak", "status": "eligible", "size": 10},
                    {"path": "b.exe", "status": "blocked", "size": 20},
                ],
            },
            self.base,
        )
        with mock.patch.object(mcc, "_now", self.clock):
            states = mcc.collect_states(["lv_game_pc1"], self.base)
        self.assertEqual(len(states), 1)
        self.assertTrue(states[0]["protection"]["enabled"])
        self.assertTrue(states[0]["hold"]["active"])
        self.assertEqual(states[0]["report"]["file_count"], 2)
        self.assertEqual(states[0]["report"]["eligible_count"], 1)
        self.assertEqual(states[0]["report"]["blocked_count"], 1)
        self.assertEqual(states[0]["report"]["total_bytes"], 30)
        self.assertEqual(states[0]["report"]["last_merge_at"], self.clock.now)


class WhitelistAndAutoMergeStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_default_whitelist_is_seeded_when_nothing_persisted(self) -> None:
        whitelist = mcc.get_whitelist(self.base)
        self.assertEqual(whitelist["entries"], list(mcc.DEFAULT_WHITELIST))
        self.assertEqual(whitelist["source"], "default")
        self.assertFalse(mcc.whitelist_path(self.base).exists())

    def test_set_whitelist_validates_deduplicates_and_persists(self) -> None:
        result = mcc.set_whitelist(
            [" Data/Mods ", "Data/Mods", "hoyo", "./Data/Other"],
            self.base,
        )
        self.assertEqual(result["entries"], ["Data/Mods", "hoyo", "Data/Other"])
        self.assertEqual(result["source"], "custom")
        self.assertEqual(
            mcc.whitelist_entries(self.base), ["Data/Mods", "hoyo", "Data/Other"]
        )
        with self.assertRaises(mcc.CloneChangesError):
            mcc.set_whitelist(["../escape"], self.base)
        self.assertEqual(
            mcc.whitelist_entries(self.base), ["Data/Mods", "hoyo", "Data/Other"]
        )

    def test_empty_whitelist_is_preserved_and_means_merge_nothing(self) -> None:
        mcc.set_whitelist([], self.base)
        self.assertEqual(mcc.whitelist_entries(self.base), [])
        self.assertEqual(mcc.get_whitelist(self.base)["source"], "custom")

    def test_is_whitelisted_matches_exact_path_and_children(self) -> None:
        entries = ["Data/Mods", "hoyo"]
        self.assertTrue(mcc.is_whitelisted("Data/Mods", entries))
        self.assertTrue(mcc.is_whitelisted("Data/Mods/sub/a.pak", entries))
        self.assertTrue(mcc.is_whitelisted("hoyo/a.pak", entries))
        self.assertTrue(mcc.is_whitelisted("data/mods/a.pak", entries))
        self.assertFalse(mcc.is_whitelisted("Data/ModsX/a.pak", entries))
        self.assertFalse(mcc.is_whitelisted("Data/Other/a.pak", entries))
        self.assertFalse(mcc.is_whitelisted("../escape/a.pak", entries))

    def test_auto_merge_switch_defaults_off_and_persists(self) -> None:
        self.assertFalse(mcc.get_auto_merge("lv_game_pc1", self.base)["enabled"])
        self.assertFalse(mcc.auto_merge_enabled("lv_game_pc1", self.base))
        mcc.set_auto_merge("lv_game_pc1", True, self.base)
        self.assertTrue(mcc.auto_merge_enabled("lv_game_pc1", self.base))
        states = mcc.collect_states(["lv_game_pc1"], self.base)
        self.assertTrue(states[0]["auto_merge"]["enabled"])

    def test_resolve_scan_roots_defaults_to_whole_volume_without_widening_explicit_roots(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Data").mkdir()
            self.assertEqual(mcc.resolve_scan_roots(root, ()), [""])
            self.assertEqual(mcc.resolve_scan_roots(root, ("Data",)), ["Data"])
            self.assertEqual(mcc.resolve_scan_roots(root, ("Missing",)), [])
            self.assertEqual(mcc.resolve_scan_roots(root, ("",)), [""])

    def test_classify_candidate_allows_explicit_overwrite_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            asset = Path(tmp) / "voice.pak"
            asset.write_bytes(b"client replacement")
            status, reason = mcc.classify_candidate(
                "Data/voice.pak",
                asset,
                exists_in_master=True,
                verified_hash=False,
                allow_overwrite=True,
            )
            self.assertEqual((status, reason), ("eligible", ""))
            exe = Path(tmp) / "payload.pak"
            exe.write_bytes(b"MZ\x90\x00executable")
            status, reason = mcc.classify_candidate(
                "Data/payload.pak",
                exe,
                exists_in_master=True,
                allow_overwrite=True,
            )
            self.assertEqual(status, "blocked")
            self.assertIn("executable", reason)

    def test_scan_cancel_token_round_trip(self) -> None:
        self.assertFalse(mcc.request_scan_cancel("lv_game_pc1", self.base))
        with mcc.scan_run("lv_game_pc1", self.base) as token:
            self.assertFalse(mcc.scan_cancel_requested("lv_game_pc1", token, self.base))
            self.assertTrue(mcc.request_scan_cancel("lv_game_pc1", self.base))
            self.assertTrue(mcc.scan_cancel_requested("lv_game_pc1", token, self.base))
        # The run token and any pending cancel marker are cleaned up.
        self.assertFalse(mcc.request_scan_cancel("lv_game_pc1", self.base))

    def test_iter_files_stops_when_cancel_check_trips(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("a.pak", "b.pak", "c.pak"):
                (root / name).write_bytes(b"x")
            seen = list(mcc._iter_files(root, cancel_check=lambda: True))
            self.assertEqual(seen, [])

    def test_auto_merge_clone_refuses_empty_whitelist_and_cancelled_scan(self) -> None:
        logger = _SilentLogger(self.base / "logs")
        cfg = mcc.CloneChangeConfig(state_dir_path=self.base / "state")
        mcc.set_whitelist([], self.base / "state")
        with mock.patch.object(mcc, "scan_clone") as scan:
            with self.assertRaises(mcc.CloneChangesError):
                mcc.auto_merge_clone(cfg, "lv_game_pc1", logger)
        scan.assert_not_called()

        mcc.set_whitelist(["Data"], self.base / "state")
        with mock.patch.object(
            mcc, "scan_clone", return_value={"files": [], "cancelled": True}
        ), mock.patch.object(mcc, "merge_selection") as merge:
            with self.assertRaises(mcc.CloneChangesError):
                mcc.auto_merge_clone(cfg, "lv_game_pc1", logger)
        merge.assert_not_called()

    def test_auto_merge_clone_merges_eligible_whitelist_files(self) -> None:
        logger = _SilentLogger(self.base / "logs")
        cfg = mcc.CloneChangeConfig(state_dir_path=self.base / "state")
        mcc.set_whitelist(["Data"], self.base / "state")
        with mock.patch.object(
            mcc, "scan_clone", return_value={"files": [], "cancelled": False}
        ), mock.patch.object(mcc, "merge_selection") as merge:
            result = mcc.auto_merge_clone(cfg, "lv_game_pc1", logger)
        merge.assert_not_called()
        self.assertTrue(result["skipped"])
        self.assertEqual(result["reason"], "no eligible whitelist changes")

        with mock.patch.object(
            mcc,
            "scan_clone",
            return_value={
                "files": [{"path": "Data/a.pak", "status": "eligible"}],
                "cancelled": False,
            },
        ), mock.patch.object(
            mcc, "merge_selection", return_value={"merged": ["Data/a.pak"], "failed": []}
        ) as merge:
            result = mcc.auto_merge_clone(cfg, "lv_game_pc1", logger)
        self.assertFalse(result["skipped"])
        merge.assert_called_once()
        self.assertTrue(merge.call_args.kwargs["allow_overwrite"])


class PathAndPolicyTests(unittest.TestCase):
    def test_normalize_rel_path_accepts_safe_paths(self) -> None:
        self.assertEqual(
            mcc.normalize_rel_path("SteamLibrary/steamapps/common/Game/Data/a.pak"),
            "SteamLibrary/steamapps/common/Game/Data/a.pak",
        )
        self.assertEqual(mcc.normalize_rel_path("./a//b.pak"), "a/b.pak")

    def test_normalize_rel_path_rejects_unsafe_paths(self) -> None:
        bad = [
            "",
            "../secret.pak",
            "a/../../secret.pak",
            "/etc/passwd",
            "C:/Windows/system32/x.dll",
            "C:\\Windows\\x.dll",
            "a\\b.pak",
            "a:b.pak",
            "file.pak:stream",
            "CON",
            "folder/NUL.txt",
            "trailing./file.pak",
            "trailing /file.pak",
            "bad\x01name.pak",
            "Windows/System32/x.pak",
            "Program Files Old/x.pak",
            "$Recycle.Bin/x.pak",
            "System Volume Information/x.pak",
        ]
        for raw in bad:
            with self.subTest(raw=raw):
                with self.assertRaises(mcc.CloneChangesError):
                    mcc.normalize_rel_path(raw)

    def test_iter_files_skips_blocked_top_level_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Data").mkdir()
            (root / "Data" / "a.pak").write_bytes(b"x")
            (root / "Windows").mkdir()
            (root / "Windows" / "system.pak").write_bytes(b"x")
            (root / "System Volume Information").mkdir()
            (root / "System Volume Information" / "x.pak").write_bytes(b"x")
            (root / "Program Files Old").mkdir()
            (root / "Program Files Old" / "y.pak").write_bytes(b"x")

            seen = [
                rel
                for rel, _path in mcc._iter_files(
                    root, skip_top_level=mcc.BLOCKED_TOP_LEVEL
                )
            ]
            self.assertEqual(seen, ["Data/a.pak"])

    def test_classify_candidate_enforces_allowlist_magic_and_overwrite_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            asset = root / "voice.pak"
            asset.write_bytes(b"game asset data")
            status, reason = mcc.classify_candidate("Data/voice.pak", asset, exists_in_master=False)
            self.assertEqual((status, reason), ("eligible", ""))

            status, reason = mcc.classify_candidate(
                "Data/voice.pak", asset, exists_in_master=True, verified_hash=False
            )
            self.assertEqual(status, "blocked")
            self.assertIn("add-only", reason)

            status, _ = mcc.classify_candidate(
                "Data/voice.pak", asset, exists_in_master=True, verified_hash=True
            )
            self.assertEqual(status, "eligible")

            exe = root / "payload.pak"
            exe.write_bytes(b"MZ\x90\x00executable")
            status, reason = mcc.classify_candidate("Data/payload.pak", exe, exists_in_master=False)
            self.assertEqual(status, "blocked")
            self.assertIn("executable", reason)

            script = root / "readme.txt"
            script.write_bytes(b"#!/bin/sh\necho pwned\n")
            status, reason = mcc.classify_candidate("Data/readme.txt", script, exists_in_master=False)
            self.assertEqual(status, "blocked")
            self.assertIn("script", reason)

            blocked_ext = root / "module.dll"
            blocked_ext.write_bytes(b"not really a dll")
            status, _ = mcc.classify_candidate("Data/module.dll", blocked_ext, exists_in_master=False)
            self.assertEqual(status, "blocked")

            # Non-executable data extensions (e.g. .block, .hash, extensionless) are eligible.
            block_asset = root / "16ffd81c.block"
            block_asset.write_bytes(b"unity asset bundle data")
            status, reason = mcc.classify_candidate("Data/16ffd81c.block", block_asset, exists_in_master=False)
            self.assertEqual((status, reason), ("eligible", ""))

            hash_marker = root / "patch.hash"
            hash_marker.write_bytes(b"")
            status, reason = mcc.classify_candidate("Data/patch.hash", hash_marker, exists_in_master=False)
            self.assertEqual((status, reason), ("eligible", ""))

            no_ext = root / ".version"
            no_ext.write_bytes(b"4.8.0")
            status, reason = mcc.classify_candidate("Data/.version", no_ext, exists_in_master=False)
            self.assertEqual((status, reason), ("eligible", ""))

            # Even unknown/custom extensions with executable magic bytes remain blocked.
            disguised_exe = root / "sneaky.block"
            disguised_exe.write_bytes(b"MZ\x90\x00disguised")
            status, reason = mcc.classify_candidate("Data/sneaky.block", disguised_exe, exists_in_master=False)
            self.assertEqual(status, "blocked")
            self.assertIn("executable", reason)

            target = root / "target.pak"
            target.write_bytes(b"data")
            link = root / "link.pak"
            link.symlink_to(target)
            status, reason = mcc.classify_candidate("Data/link.pak", link, exists_in_master=False)
            self.assertEqual(status, "blocked")
            self.assertIn("symbolic link", reason)

    def test_load_vendor_hashes_normalizes_and_validates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            digest = "a" * 64
            (base / "vendor_hashes.json").write_text(
                json.dumps(
                    {
                        "files": {
                            "Data/a.pak": digest,
                            "Data/b.pak": {"sha256": "B" * 64},
                            "../evil.pak": "c" * 64,
                            "Data/weird.pak": "not-a-hash",
                        }
                    }
                ),
                encoding="utf-8",
            )
            hashes = mcc._load_vendor_hashes(base)
        self.assertEqual(hashes, {"Data/a.pak": digest, "Data/b.pak": "b" * 64})


class MergeSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.logger = _SilentLogger(self.base / "logs")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _report(self, files: list[dict]) -> dict:
        return {
            "version": 1,
            "clone": "lv_game_pc1",
            "scanned_at": time.time(),
            "files": files,
            "roots": ["Data"],
        }

    def test_expand_selection_revalidates_paths_and_blocks_unsafe_entries(self) -> None:
        report = self._report(
            [
                {"path": "Data/a.pak", "status": "eligible", "size": 1},
                {"path": "Data/a.exe", "status": "blocked", "size": 1, "reason": "exe"},
                {"path": "Data/sub/b.pak", "status": "eligible", "size": 1},
            ]
        )
        chosen = mcc._expand_selection(report, ["Data"])
        self.assertEqual([item["path"] for item in chosen], ["Data/a.pak", "Data/sub/b.pak"])

        with self.assertRaises(mcc.CloneChangesError):
            mcc._expand_selection(report, ["Data/a.exe"])
        with self.assertRaises(mcc.CloneChangesError):
            mcc._expand_selection(report, ["Data/missing.pak"])
        with self.assertRaises(mcc.CloneChangesError):
            mcc._expand_selection(report, ["../Data/a.pak"])
        with self.assertRaises(mcc.CloneChangesError):
            mcc._expand_selection(report, [])

    def test_expand_selection_rejects_case_insensitive_duplicates(self) -> None:
        report = self._report(
            [
                {"path": "Data/Voice.pak", "status": "eligible", "size": 1},
                {"path": "Data/voice.pak", "status": "eligible", "size": 1},
            ]
        )
        with self.assertRaises(mcc.CloneChangesError):
            mcc._expand_selection(report, ["Data"])

    def test_copy_to_master_is_atomic_and_verifies_hash(self) -> None:
        source = self.base / "source.pak"
        source.write_bytes(b"payload-123")
        destination = self.base / "out" / "dest.pak"
        destination.parent.mkdir()
        digest = mcc._copy_to_master(source, destination)
        self.assertEqual(destination.read_bytes(), b"payload-123")
        self.assertEqual(digest, mcc._sha256_file(source))
        self.assertEqual(int(destination.stat().st_mtime_ns), int(source.stat().st_mtime_ns))
        self.assertEqual([p.name for p in destination.parent.iterdir()], ["dest.pak"])

        destination2 = destination.parent / "dest2.pak"
        with self.assertRaises(mcc.CloneChangesError):
            mcc._copy_to_master(source, destination2, expected_sha256="0" * 64)
        self.assertFalse(destination2.exists())
        self.assertFalse(any(p.name.endswith(".part") for p in destination.parent.iterdir()))

    def test_source_open_refuses_symlinked_parent_and_final_link(self) -> None:
        real_dir = self.base / "real"
        real_dir.mkdir()
        real_file = real_dir / "a.pak"
        real_file.write_bytes(b"x")
        linked_dir = self.base / "linked"
        linked_dir.symlink_to(real_dir, target_is_directory=True)
        with self.assertRaises(mcc.CloneChangesError):
            mcc._safe_source_open(linked_dir / "a.pak")

        final_link = self.base / "final.pak"
        final_link.symlink_to(real_file)
        with self.assertRaises((mcc.CloneChangesError, OSError)):
            mcc._safe_source_open(final_link)

    def test_merge_selection_copies_only_selected_new_asset_into_master(self) -> None:
        clone_root = self.base / "clone-root"
        master_root = self.base / "master-root"
        (clone_root / "Data").mkdir(parents=True)
        master_root.mkdir()
        source = clone_root / "Data" / "voice.pak"
        source.write_bytes(b"new voice pack")
        st = source.stat()

        mcc.save_report(
            "lv_game_pc1",
            self._report(
                [
                    {
                        "path": "Data/voice.pak",
                        "size": st.st_size,
                        "mtime_ns": st.st_mtime_ns,
                        "change": "new",
                        "exists_in_master": False,
                        "verified": False,
                        "status": "eligible",
                        "reason": "",
                    },
                    {
                        "path": "Data/malware.exe",
                        "size": 1,
                        "mtime_ns": 1,
                        "change": "new",
                        "exists_in_master": False,
                        "verified": False,
                        "status": "blocked",
                        "reason": "blocked file type .exe",
                    },
                ]
            ),
            self.base / "state",
        )

        class FakeMount:
            def __init__(self, cfg, logger, read_only=False) -> None:
                self.cfg = cfg

            def __enter__(self) -> Path:
                if self.cfg.master_lv == "lv_game_pc1":
                    return clone_root
                return master_root

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

        class FakeMasterIscsi:
            has_detached = False

            def __init__(self, *args, **kwargs) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

            def mark_lio_save_needed(self) -> None:
                pass

        class FakeLease:
            skipped_reason = None
            restore_errors: list[str] = []

            def __init__(self, *args, **kwargs) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

        cfg = mcc.CloneChangeConfig(
            state_dir_path=self.base / "state",
            scan_work_dir=self.base / "scan-work",
            merge_work_dir=self.base / "merge-work",
        )
        with (
            mock.patch.object(mcc.cs, "verify_master_quiescent"),
            mock.patch.object(mcc.cs, "MasterIscsiQuiesce", FakeMasterIscsi),
            mock.patch.object(mcc.cs, "CloneServingQuiesce", FakeLease),
            mock.patch.object(mcc.cs, "_import_rtslib", return_value=object()),
            mock.patch.object(mcc, "_import_mount_class", return_value=FakeMount),
        ):
            result = mcc.merge_selection(
                cfg, "lv_game_pc1", ["Data/voice.pak"], self.logger
            )

        self.assertEqual(len(result["merged"]), 1)
        self.assertEqual(result["failed"], [])
        merged_file = master_root / "Data" / "voice.pak"
        self.assertEqual(merged_file.read_bytes(), b"new voice pack")
        self.assertFalse((master_root / "Data" / "malware.exe").exists())
        self.assertEqual(result["report"]["files"][0]["status"], "merged")

    def test_merge_dry_run_plans_without_copying_or_mounting(self) -> None:
        state = self.base / "state"
        cfg = mcc.CloneChangeConfig(
            state_dir_path=state,
            scan_work_dir=self.base / "scan-work",
            merge_work_dir=self.base / "merge-work",
            dry_run=True,
        )
        mcc.save_report(
            "lv_game_pc1",
            self._report(
                [
                    {"path": "Data/a.pak", "status": "eligible", "size": 1},
                    {"path": "Data/b.pak", "status": "eligible", "size": 1},
                ]
            ),
            state,
        )
        with mock.patch.object(mcc, "_import_mount_class") as mount_cls:
            result = mcc.merge_selection(cfg, "lv_game_pc1", ["Data"], self.logger)
        mount_cls.assert_not_called()
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["merged"], [])
        self.assertEqual(result["planned"], ["Data/a.pak", "Data/b.pak"])

    def test_merge_selection_blocks_unverified_overwrite(self) -> None:
        clone_root = self.base / "clone-root"
        master_root = self.base / "master-root"
        (clone_root / "Data").mkdir(parents=True)
        (master_root / "Data").mkdir(parents=True)
        source = clone_root / "Data" / "voice.pak"
        source.write_bytes(b"client replacement")
        master_file = master_root / "Data" / "voice.pak"
        master_file.write_bytes(b"original master")
        st = source.stat()

        mcc.save_report(
            "lv_game_pc1",
            self._report(
                [
                    {
                        "path": "Data/voice.pak",
                        "size": st.st_size,
                        "mtime_ns": st.st_mtime_ns,
                        "change": "modified",
                        "exists_in_master": True,
                        "verified": False,
                        "status": "blocked",
                        "reason": "unverified overwrite",
                    }
                ]
            ),
            self.base / "state",
        )

        cfg = mcc.CloneChangeConfig(
            state_dir_path=self.base / "state",
            scan_work_dir=self.base / "scan-work",
            merge_work_dir=self.base / "merge-work",
        )
        with self.assertRaises(mcc.CloneChangesError):
            mcc.merge_selection(cfg, "lv_game_pc1", ["Data/voice.pak"], self.logger)
        self.assertEqual(master_file.read_bytes(), b"original master")

    def test_merge_selection_allows_whitelisted_overwrite_of_existing_asset(self) -> None:
        clone_root = self.base / "wl-clone-root"
        master_root = self.base / "wl-master-root"
        (clone_root / "Data").mkdir(parents=True)
        (master_root / "Data").mkdir(parents=True)
        source = clone_root / "Data" / "voice.pak"
        source.write_bytes(b"client replacement")
        master_file = master_root / "Data" / "voice.pak"
        master_file.write_bytes(b"original master")
        st = source.stat()
        state = self.base / "wl-state"
        mcc.set_whitelist(["Data"], state)

        mcc.save_report(
            "lv_game_pc1",
            self._report(
                [
                    {
                        "path": "Data/voice.pak",
                        "size": st.st_size,
                        "mtime_ns": st.st_mtime_ns,
                        "change": "modified",
                        "exists_in_master": True,
                        "verified": False,
                        "whitelisted": True,
                        "status": "eligible",
                        "reason": "",
                    }
                ]
            ),
            state,
        )

        class FakeMount:
            def __init__(self, cfg, logger, read_only=False) -> None:
                self.cfg = cfg

            def __enter__(self) -> Path:
                if self.cfg.master_lv == "lv_game_pc1":
                    return clone_root
                return master_root

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

        class NullCtx:
            has_detached = False
            skipped_reason = None

            def __init__(self, *args, **kwargs) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

            def mark_lio_save_needed(self) -> None:
                pass

        cfg = mcc.CloneChangeConfig(
            state_dir_path=state,
            scan_work_dir=self.base / "wl-work-scan",
            merge_work_dir=self.base / "wl-work-merge",
        )
        with (
            mock.patch.object(mcc.cs, "verify_master_quiescent"),
            mock.patch.object(mcc.cs, "MasterIscsiQuiesce", NullCtx),
            mock.patch.object(mcc.cs, "CloneServingQuiesce", NullCtx),
            mock.patch.object(mcc.cs, "_import_rtslib", return_value=object()),
            mock.patch.object(mcc, "_import_mount_class", return_value=FakeMount),
        ):
            result = mcc.merge_selection(
                cfg, "lv_game_pc1", ["Data/voice.pak"], self.logger
            )
        self.assertEqual(result["failed"], [])
        self.assertEqual(len(result["merged"]), 1)
        self.assertEqual(master_file.read_bytes(), b"client replacement")

    def test_scan_detects_changes_even_when_data_percent_rounds_to_zero(self) -> None:
        state = self.base / "state"
        clock = FakeClock()
        clone_root = self.base / "scan-clone"
        master_root = self.base / "scan-master"
        (clone_root / "Data").mkdir(parents=True)
        (master_root / "Data").mkdir(parents=True)

        unchanged_clone = clone_root / "Data" / "same.pak"
        unchanged_clone.write_bytes(b"identical")
        unchanged_master = master_root / "Data" / "same.pak"
        unchanged_master.write_bytes(b"identical")
        os.utime(
            unchanged_master,
            ns=(unchanged_clone.stat().st_atime_ns, unchanged_clone.stat().st_mtime_ns),
        )

        (clone_root / "Data" / "new.pak").write_bytes(b"new data")
        changed = clone_root / "Data" / "changed.pak"
        changed.write_bytes(b"longer client data")
        (master_root / "Data" / "changed.pak").write_bytes(b"old")
        (clone_root / "Data" / "evil.exe").write_bytes(b"MZpayload")

        class FakeMount:
            def __init__(self, cfg, logger, read_only=False) -> None:
                self.cfg = cfg

            def __enter__(self) -> Path:
                if self.cfg.master_lv == "lv_game_pc1":
                    return clone_root
                return master_root

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

        class FakeMasterIscsi:
            has_detached = False

            def __init__(self, *args, **kwargs) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

            def mark_lio_save_needed(self) -> None:
                pass

        class FakeLease:
            skipped_reason = None

            def __init__(self, *args, **kwargs) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

        lv = nc.LvInfo(
            vg="vg_raid0",
            lv="lv_game_pc1",
            attr="Vwi-a-tz--",
            origin="lv_game_master",
            pool_lv="thinpool_game",
            data_percent=0.0,
        )
        cfg = mcc.CloneChangeConfig(
            state_dir_path=state,
            hold_seconds=1800.0,
            scan_roots=("Data",),
            scan_work_dir=self.base / "scan-work",
            merge_work_dir=self.base / "merge-work",
        )
        with mock.patch.object(mcc, "_now", clock):
            mcc.set_protection("lv_game_pc1", True, state)
            before = mcc.ensure_hold("lv_game_pc1", 60.0, base=state)
            clock.advance(30.0)
            with (
                mock.patch.object(mcc.nc, "get_lv_info", return_value=lv),
                mock.patch.object(mcc.cs, "verify_master_quiescent"),
                mock.patch.object(mcc.cs, "MasterIscsiQuiesce", FakeMasterIscsi),
                mock.patch.object(mcc.cs, "CloneServingQuiesce", FakeLease),
                mock.patch.object(mcc.cs, "_import_rtslib", return_value=object()),
                mock.patch.object(mcc, "_import_mount_class", return_value=FakeMount),
            ):
                report = mcc.scan_clone(cfg, "lv_game_pc1", self.logger)
            after = mcc.get_hold("lv_game_pc1", state)

        files = {item["path"]: item for item in report["files"]}
        self.assertEqual(report["roots"], ["Data"])
        self.assertNotIn("Data/same.pak", files)
        self.assertEqual(files["Data/new.pak"]["change"], "new")
        self.assertEqual(files["Data/new.pak"]["status"], "eligible")
        self.assertEqual(files["Data/changed.pak"]["change"], "modified")
        self.assertEqual(files["Data/changed.pak"]["status"], "blocked")
        self.assertEqual(files["Data/evil.exe"]["status"], "blocked")
        self.assertGreater(float(after["hold_until"]), float(before["hold_until"]))
        saved = mcc.load_report("lv_game_pc1", state)
        self.assertEqual(len(saved["files"]), 3)


    def test_scan_truncates_report_at_file_limit(self) -> None:
        clone_root = self.base / "trunc-clone"
        master_root = self.base / "trunc-master"
        (clone_root / "Data").mkdir(parents=True)
        (master_root / "Data").mkdir(parents=True)
        for name in ("a.pak", "b.pak", "c.pak"):
            (clone_root / "Data" / name).write_bytes(name.encode())
        state = self.base / "trunc-state"

        class FakeMount:
            def __init__(self, cfg, logger, read_only=False) -> None:
                self.cfg = cfg

            def __enter__(self) -> Path:
                if self.cfg.master_lv == "lv_game_pc1":
                    return clone_root
                return master_root

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

        class NullCtx:
            has_detached = False
            skipped_reason = None

            def __init__(self, *args, **kwargs) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

            def mark_lio_save_needed(self) -> None:
                pass

        cfg = mcc.CloneChangeConfig(
            state_dir_path=state,
            scan_roots=("Data",),
            scan_work_dir=self.base / "trunc-work-scan",
            merge_work_dir=self.base / "trunc-work-merge",
        )
        lv = nc.LvInfo(
            vg="vg_raid0",
            lv="lv_game_pc1",
            attr="Vwi-a-tz--",
            origin="lv_game_master",
            pool_lv="thinpool_game",
            data_percent=1.0,
        )
        with (
            mock.patch.object(mcc, "DEFAULT_MAX_REPORT_FILES", 2),
            mock.patch.object(mcc.nc, "get_lv_info", return_value=lv),
            mock.patch.object(mcc.cs, "verify_master_quiescent"),
            mock.patch.object(mcc.cs, "MasterIscsiQuiesce", NullCtx),
            mock.patch.object(mcc.cs, "CloneServingQuiesce", NullCtx),
            mock.patch.object(mcc.cs, "_import_rtslib", return_value=object()),
            mock.patch.object(mcc, "_import_mount_class", return_value=FakeMount),
        ):
            report = mcc.scan_clone(cfg, "lv_game_pc1", self.logger)

        self.assertTrue(report["truncated"])
        self.assertEqual(len(report["files"]), 2)
        self.assertTrue(mcc.load_report("lv_game_pc1", state)["truncated"])


    def test_scan_cancel_saves_partial_report_and_releases_run_token(self) -> None:
        clone_root = self.base / "cancel-clone"
        master_root = self.base / "cancel-master"
        (clone_root / "Data").mkdir(parents=True)
        (master_root / "Data").mkdir(parents=True)
        first = clone_root / "Data" / "a.pak"
        first.write_bytes(b"first")
        second = clone_root / "Data" / "b.pak"
        second.write_bytes(b"second")
        state = self.base / "cancel-state"

        class FakeMount:
            def __init__(self, cfg, logger, read_only=False) -> None:
                self.cfg = cfg

            def __enter__(self) -> Path:
                if self.cfg.master_lv == "lv_game_pc1":
                    return clone_root
                return master_root

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

        class NullCtx:
            has_detached = False
            skipped_reason = None

            def __init__(self, *args, **kwargs) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

            def mark_lio_save_needed(self) -> None:
                pass

        def cancelling_iter(*_args, **_kwargs):
            yield "a.pak", first
            mcc.request_scan_cancel("lv_game_pc1", state)
            yield "b.pak", second

        lv = nc.LvInfo(
            vg="vg_raid0",
            lv="lv_game_pc1",
            attr="Vwi-a-tz--",
            origin="lv_game_master",
            pool_lv="thinpool_game",
            data_percent=1.0,
        )
        cfg = mcc.CloneChangeConfig(
            state_dir_path=state,
            scan_roots=("Data",),
            scan_work_dir=self.base / "cancel-work-scan",
            merge_work_dir=self.base / "cancel-work-merge",
        )
        with (
            mock.patch.object(mcc, "_iter_files", side_effect=cancelling_iter),
            mock.patch.object(mcc.nc, "get_lv_info", return_value=lv),
            mock.patch.object(mcc.cs, "verify_master_quiescent"),
            mock.patch.object(mcc.cs, "MasterIscsiQuiesce", NullCtx),
            mock.patch.object(mcc.cs, "CloneServingQuiesce", NullCtx),
            mock.patch.object(mcc.cs, "_import_rtslib", return_value=object()),
            mock.patch.object(mcc, "_import_mount_class", return_value=FakeMount),
        ):
            report = mcc.scan_clone(cfg, "lv_game_pc1", self.logger)

        self.assertTrue(report["cancelled"])
        self.assertEqual([item["path"] for item in report["files"]], ["Data/a.pak"])
        saved = mcc.load_report("lv_game_pc1", state)
        self.assertTrue(saved["cancelled"])
        self.assertTrue(mcc.report_summary(saved)["cancelled"])
        self.assertFalse(mcc.request_scan_cancel("lv_game_pc1", state))

    def test_ensure_safe_parent_rejects_case_insensitive_directory_conflict(self) -> None:
        master_root = self.base / "case-conflict-master"
        (master_root / "data").mkdir(parents=True)
        # Skip on inherently case-insensitive host filesystems where 'Data' == 'data'.
        if (master_root / "Data").exists():
            return
        with self.assertRaises(mcc.CloneChangesError) as ctx:
            mcc._ensure_safe_parent(master_root, "Data/sub/voice.pak")
        self.assertIn("case-insensitive directory conflict", str(ctx.exception))

    def test_fast_scanner_missing_master_subtrees_single_file_root_and_single_sha256(self) -> None:
        clone_root = self.base / "fast-clone"
        master_root = self.base / "fast-master"
        (clone_root / "Data" / "NewSub").mkdir(parents=True)
        (clone_root / "Windows").mkdir(parents=True)
        (clone_root / "Windows" / "ignored.pak").write_bytes(b"sys")
        (master_root / "Data").mkdir(parents=True)

        new_asset = clone_root / "Data" / "NewSub" / "brand_new.pak"
        new_asset.write_bytes(b"fresh asset")

        vendor_asset = clone_root / "Data" / "patched.pak"
        vendor_asset.write_bytes(b"trusted vendor patch")
        (master_root / "Data" / "patched.pak").write_bytes(b"old")
        expected_digest = mcc._sha256_file(vendor_asset)

        single_file = clone_root / "solo.pak"
        single_file.write_bytes(b"solo asset")

        state = self.base / "fast-state"
        state.mkdir(parents=True)
        (state / "vendor_hashes.json").write_text(
            json.dumps({"files": {"Data/patched.pak": expected_digest}}),
            encoding="utf-8",
        )

        class FakeMount:
            def __init__(self, cfg, logger, read_only=False) -> None:
                self.cfg = cfg

            def __enter__(self) -> Path:
                return clone_root if self.cfg.master_lv == "lv_game_pc1" else master_root

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

        class NullCtx:
            has_detached = False
            skipped_reason = None

            def __init__(self, *args, **kwargs) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

            def mark_lio_save_needed(self) -> None:
                pass

        lv = nc.LvInfo(
            vg="vg_raid0",
            lv="lv_game_pc1",
            attr="Vwi-a-tz--",
            origin="lv_game_master",
            pool_lv="thinpool_game",
            data_percent=0.5,
        )
        cfg = mcc.CloneChangeConfig(
            state_dir_path=state,
            scan_roots=("Data", "solo.pak"),
            scan_work_dir=self.base / "fast-work-scan",
            merge_work_dir=self.base / "fast-work-merge",
        )
        with (
            mock.patch.object(mcc, "_sha256_file", wraps=mcc._sha256_file) as spy_hash,
            mock.patch.object(mcc.nc, "get_lv_info", return_value=lv),
            mock.patch.object(mcc.cs, "verify_master_quiescent"),
            mock.patch.object(mcc.cs, "MasterIscsiQuiesce", NullCtx),
            mock.patch.object(mcc.cs, "CloneServingQuiesce", NullCtx),
            mock.patch.object(mcc.cs, "_import_rtslib", return_value=object()),
            mock.patch.object(mcc, "_import_mount_class", return_value=FakeMount),
        ):
            report = mcc.scan_clone(cfg, "lv_game_pc1", self.logger)

        by_path = {item["path"]: item for item in report["files"]}
        self.assertEqual(
            sorted(by_path.keys()),
            ["Data/NewSub/brand_new.pak", "Data/patched.pak", "solo.pak"],
        )
        self.assertEqual(by_path["Data/NewSub/brand_new.pak"]["change"], "new")
        self.assertEqual(by_path["Data/NewSub/brand_new.pak"]["status"], "eligible")
        self.assertTrue(by_path["Data/patched.pak"]["verified"])
        self.assertEqual(by_path["Data/patched.pak"]["sha256"], expected_digest)
        self.assertEqual(by_path["Data/patched.pak"]["status"], "eligible")
        self.assertEqual(by_path["solo.pak"]["status"], "eligible")
        # Vendor-verified file must only be hashed once during scan.
        self.assertEqual(spy_hash.call_count, 1)


class CliTests(unittest.TestCase):
    def test_state_and_protection_cli_emit_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mcc.main(
                    [
                        "--state-dir",
                        str(base),
                        "set-protection",
                        "--clone",
                        "lv_game_pc1",
                        "--enabled",
                        "true",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["protection"]["enabled"])

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mcc.main(["--state-dir", str(base), "state", "--clone", "lv_game_pc1"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["protection"]["enabled"])
            self.assertFalse(payload["hold"]["active"])

    def test_auto_merge_and_cancel_scan_subcommands(self) -> None:
        parser = mcc.build_arg_parser()
        args = parser.parse_args(
            ["--state-dir", "/tmp/x", "auto-merge", "--clone", "lv_game_pc1"]
        )
        self.assertEqual(args.command, "auto-merge")
        self.assertEqual(args.clone, "lv_game_pc1")

        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mcc.main(
                    [
                        "--state-dir",
                        tmp,
                        "set-auto-merge",
                        "--clone",
                        "lv_game_pc1",
                        "--enabled",
                        "true",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["auto_merge"]["enabled"])
            self.assertTrue(mcc.auto_merge_enabled("lv_game_pc1", Path(tmp)))

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = mcc.main(
                    ["--state-dir", tmp, "cancel-scan", "--clone", "lv_game_pc1"]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertFalse(payload["requested"])

    def test_scan_without_roots_defaults_to_whole_clone(self) -> None:
        parser = mcc.build_arg_parser()
        args = parser.parse_args(["--state-dir", "/tmp/x", "scan", "--clone", "lv_game_pc1"])
        self.assertEqual(args.roots, None)
        cfg = mcc._build_config(args)
        self.assertEqual(cfg.scan_roots, ())

    def test_scan_subcommand_accepts_roots_after_action(self) -> None:
        parser = mcc.build_arg_parser()
        args = parser.parse_args(
            ["--state-dir", "/tmp/x", "scan", "--clone", "lv_game_pc1", "--roots", "Data,hoyo"]
        )
        self.assertEqual(args.roots, "Data,hoyo")
        cfg = mcc._build_config(args)
        self.assertEqual(cfg.scan_roots, ("Data", "hoyo"))

    def test_invalid_boolean_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stderr = io.StringIO()
            with self.assertRaises(SystemExit), redirect_stderr(stderr):
                mcc.main(
                    [
                        "--state-dir",
                        tmp,
                        "set-protection",
                        "--clone",
                        "lv_game_pc1",
                        "--enabled",
                        "maybe",
                    ]
                )

    def test_custom_mount_dir_maintenance_guard_and_single_quiesce_auto_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            custom_mnt = base / "custom_master_mnt"
            maint_dir = base / "maint_state"
            logger = _SilentLogger(base / "logs")
            cfg = mcc.CloneChangeConfig(
                vg="vg_raid0",
                master_lv="lv_custom_master",
                mount_dir=custom_mnt,
                state_dir_path=base / "state",
                scan_work_dir=base / "scan-work",
                merge_work_dir=base / "merge-work",
                maintenance_state_dir=maint_dir,
            )
            mcc.set_whitelist(["Data"], cfg.state_dir_path)

            clone_root = base / "clone-fs"
            master_root = base / "master-fs"
            (clone_root / "Data").mkdir(parents=True)
            (master_root / "Data").mkdir(parents=True)
            (clone_root / "Data" / "patch.pak").write_bytes(b"patched-asset-bytes")

            seen_mount_cfgs: list[tuple[str, Path, bool]] = []
            seen_quiesce_mount_dirs: list[Path] = []
            quiesce_enters = {"master": 0, "clone": 0}
            clone_ro_enters = {"count": 0}

            class FakeMount:
                def __init__(self, mcfg, _logger, read_only=False) -> None:
                    self.mcfg = mcfg
                    self.read_only = read_only
                    seen_mount_cfgs.append((mcfg.master_lv, mcfg.mount_dir, read_only))

                def __enter__(self) -> Path:
                    if self.mcfg.master_lv == "lv_game_pc1":
                        clone_ro_enters["count"] += 1
                        return clone_root
                    return master_root

                def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                    return None

            class FakeMasterIscsi:
                has_detached = False

                def __init__(self, mcfg, *args, **kwargs) -> None:
                    seen_quiesce_mount_dirs.append(mcfg.mount_dir)

                def __enter__(self):
                    quiesce_enters["master"] += 1
                    return self

                def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                    return None

                def mark_lio_save_needed(self) -> None:
                    pass

            class FakeLease:
                skipped_reason = None
                restore_errors: list[str] = []

                def __init__(self, *args, **kwargs) -> None:
                    pass

                def __enter__(self):
                    quiesce_enters["clone"] += 1
                    return self

                def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                    return None

            lv_clone = nc.LvInfo("vg_raid0", "lv_game_pc1", "Vwi-a-tz--", "lv_custom_master", "thinpool_game", 0.5, None)
            with (
                mock.patch.object(mcc, "_assert_not_maintenance_mounted") as mock_maint_guard,
                mock.patch.object(mcc.nc, "get_lv_info", return_value=lv_clone),
                mock.patch.object(mcc.cs, "verify_master_quiescent") as mock_verify,
                mock.patch.object(mcc.cs, "MasterIscsiQuiesce", FakeMasterIscsi),
                mock.patch.object(mcc.cs, "CloneServingQuiesce", FakeLease),
                mock.patch.object(mcc.cs, "_import_rtslib", return_value=object()),
                mock.patch.object(mcc, "_import_mount_class", return_value=FakeMount),
            ):
                result = mcc.auto_merge_clone(cfg, "lv_game_pc1", logger)

            self.assertFalse(result["skipped"])
            self.assertEqual(len(result["merged"]), 1)
            self.assertEqual((master_root / "Data" / "patch.pak").read_bytes(), b"patched-asset-bytes")
            # Single-quiesce auto_merge_clone enters LIO quiesce + clone RO mount ONCE across scan+merge.
            self.assertEqual(quiesce_enters["master"], 1)
            self.assertEqual(quiesce_enters["clone"], 1)
            self.assertEqual(clone_ro_enters["count"], 1)
            self.assertEqual(seen_quiesce_mount_dirs, [custom_mnt])
            self.assertEqual(mock_verify.call_args.args[0].mount_dir, custom_mnt)
            mock_maint_guard.assert_called_once()

            # Verify maintenance-mount guard actually aborts scan/merge/auto_merge when managed
            import maintenance_mount as mm

            with mock.patch.object(mm, "is_managed", return_value=True):
                with self.assertRaises(mcc.CloneChangesError) as ctx_maint:
                    mcc._assert_not_maintenance_mounted(cfg, "lv_game_pc1")
                self.assertIn("maintenance-mounted", str(ctx_maint.exception))

                with (
                    mock.patch.object(mcc.nc, "get_lv_info", return_value=lv_clone),
                    mock.patch.object(mcc.cs, "_import_rtslib", return_value=object()),
                ):
                    with self.assertRaises(mcc.CloneChangesError):
                        mcc._scan_clone_impl(cfg, "lv_game_pc1", logger, token="tok1")
                    with self.assertRaises(mcc.CloneChangesError):
                        mcc.merge_selection(cfg, "lv_game_pc1", ["Data/patch.pak"], logger)

            # Verify _scan_clone_impl respects cfg.mount_dir (not hardcoded DEFAULT_MOUNT_DIR)
            scan_verify_dirs: list[Path] = []
            with (
                mock.patch.object(mm, "is_managed", return_value=False),
                mock.patch.object(mcc.nc, "get_lv_info", return_value=lv_clone),
                mock.patch.object(
                    mcc.cs,
                    "verify_master_quiescent",
                    side_effect=lambda mcfg, **_kw: scan_verify_dirs.append(mcfg.mount_dir),
                ),
                mock.patch.object(mcc.cs, "MasterIscsiQuiesce", FakeMasterIscsi),
                mock.patch.object(mcc.cs, "CloneServingQuiesce", FakeLease),
                mock.patch.object(mcc.cs, "_import_rtslib", return_value=object()),
                mock.patch.object(mcc, "_import_mount_class", return_value=FakeMount),
            ):
                mcc._scan_clone_impl(cfg, "lv_game_pc1", logger, token="tok2")
            self.assertEqual(scan_verify_dirs, [custom_mnt])

            # Check check_magic blocks MZ/ELF BEFORE creating destination file, and sync_file=False skips fsync
            mz_src = base / "src_mz.pak"
            mz_src.write_bytes(b"MZ" + b"\x00" * 32)
            mz_dst = base / "dst_mz.pak"
            with mock.patch.object(mcc.os, "fsync") as mock_fsync:
                with self.assertRaises(mcc.CloneChangesError):
                    mcc._copy_to_master(mz_src, mz_dst, sync_file=False, check_magic=True)
            self.assertFalse(mz_dst.exists())
            mock_fsync.assert_not_called()

            ok_src = base / "src_ok.pak"
            ok_src.write_bytes(b"OKDATA" * 16)
            ok_dst = base / "dst_ok.pak"
            with mock.patch.object(mcc.os, "fsync") as mock_fsync2:
                mcc._copy_to_master(ok_src, ok_dst, sync_file=False, check_magic=True)
            self.assertEqual(ok_dst.read_bytes(), b"OKDATA" * 16)
            mock_fsync2.assert_not_called()

    def test_load_selection_paths_and_large_expand_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            json_file = base / "paths.json"
            json_file.write_text(json.dumps(["a/1.ab", "a/2.ab"]), encoding="utf-8")
            self.assertEqual(mcc.load_selection_paths(json_file), ["a/1.ab", "a/2.ab"])

            txt_file = base / "paths.txt"
            txt_file.write_text("a/1.ab\n\na/2.ab\n", encoding="utf-8")
            self.assertEqual(mcc.load_selection_paths(txt_file), ["a/1.ab", "a/2.ab"])

            # Verify fast indexed _expand_selection with 5000 files
            files = [
                {"path": f"PGR/Data/asset_{i:05d}.ab", "status": "eligible", "size": 10}
                for i in range(5000)
            ]
            report = {"files": files}
            selection = [f["path"] for f in files]
            expanded = mcc._expand_selection(report, selection)
            self.assertEqual(len(expanded), 5000)


class SmartAutoMergeTests(unittest.TestCase):
    """End-to-end tests for Smart Disconnect Auto-Merge (multi-client dedup, voice packs, guards)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.state = self.base / "state"
        self.logger = _SilentLogger(self.base / "logs")
        self.master_root = self.base / "master"
        self.pc1_root = self.base / "pc1"
        self.pc2_root = self.base / "pc2"
        self.pc3_root = self.base / "pc3"
        for d in (self.master_root, self.pc1_root, self.pc2_root, self.pc3_root):
            d.mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_auto_merge(
        self,
        clone_lv: str,
        clone_root: Path,
        *,
        lv_uuid: str = "uuid-1",
        thin_id: int | None = None,
        master_thin_id: int | None = None,
        thin_delta_val: int | None = None,
    ) -> dict:
        master_root = self.master_root

        class FakeMount:
            def __init__(self, mcfg, _logger, read_only=False) -> None:
                self.mcfg = mcfg

            def __enter__(self) -> Path:
                return clone_root if self.mcfg.master_lv == clone_lv else master_root

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

        class NullCtx:
            has_detached = False
            skipped_reason = None

            def __init__(self, *args, **kwargs) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

            def mark_lio_save_needed(self) -> None:
                pass

        cfg = mcc.CloneChangeConfig(
            vg="vg_raid0",
            master_lv="lv_game_master",
            thinpool_lv="thinpool_game",
            state_dir_path=self.state,
            scan_work_dir=self.base / f"work-scan-{clone_lv}",
            merge_work_dir=self.base / f"work-merge-{clone_lv}",
        )
        clone_info = nc.LvInfo(
            vg="vg_raid0",
            lv=clone_lv,
            attr="Vwi-a-tz--",
            origin="lv_game_master",
            pool_lv="thinpool_game",
            data_percent=1.0,
            lv_uuid=lv_uuid,
            thin_id=thin_id,
        )
        master_info = nc.LvInfo(
            vg="vg_raid0",
            lv="lv_game_master",
            attr="Vwi-a-tz--",
            origin="",
            pool_lv="thinpool_game",
            data_percent=30.0,
            lv_uuid="uuid-master",
            thin_id=master_thin_id,
        )

        def fake_get_lv(_vg: str, lv: str):
            return clone_info if lv == clone_lv else master_info

        with (
            mock.patch.object(mcc, "_assert_not_maintenance_mounted"),
            mock.patch.object(mcc.nc, "get_lv_info", side_effect=fake_get_lv),
            mock.patch.object(
                mcc.nc, "query_thin_delta_changed_blocks", return_value=thin_delta_val
            ),
            mock.patch.object(mcc.cs, "verify_master_quiescent"),
            mock.patch.object(mcc.cs, "MasterIscsiQuiesce", NullCtx),
            mock.patch.object(mcc.cs, "CloneServingQuiesce", NullCtx),
            mock.patch.object(mcc.cs, "_import_rtslib", return_value=object()),
            mock.patch.object(mcc, "_import_mount_class", return_value=FakeMount),
        ):
            return mcc.auto_merge_clone(cfg, clone_lv, self.logger)

    def test_two_clients_update_same_game_only_first_merges_and_other_game_still_merges(self) -> None:
        # Both PC1 and PC2 start at master base_gen=0.
        mcc.record_clone_lineage("lv_game_pc1", base_gen=0, clone_lv_uuid="u-pc1", base=self.state)
        mcc.record_clone_lineage("lv_game_pc2", base_gen=0, clone_lv_uuid="u-pc2", base=self.state)

        wuwa_rel = "SteamLibrary/steamapps/common/Wuthering Waves/Client/Content/patch.pak"
        hsr_rel = "hoyo/Star Rail Games/StarRail_Data/Persistent/hotfix.bin"
        # Master starts at v1.0 for WuWa.
        (self.master_root / wuwa_rel).parent.mkdir(parents=True, exist_ok=True)
        (self.master_root / wuwa_rel).write_bytes(b"wuwa-v1.0")
        os.utime(self.master_root / wuwa_rel, (1000, 1000))

        # PC1 updates WuWa to v1.1 (plus writes log/config/PSO noise that must be ignored).
        (self.pc1_root / wuwa_rel).parent.mkdir(parents=True, exist_ok=True)
        (self.pc1_root / wuwa_rel).write_bytes(b"wuwa-v1.1-from-pc1")
        os.utime(self.pc1_root / wuwa_rel, (2000, 2000))
        (self.pc1_root / "hoyo/Star Rail Games").mkdir(parents=True, exist_ok=True)
        (self.pc1_root / "hoyo/Star Rail Games/driverError.log").write_text("noise\n", encoding="utf-8")

        # PC2 ALSO updates WuWa (different bytes & mtime!) AND updates Star Rail.
        (self.pc2_root / wuwa_rel).parent.mkdir(parents=True, exist_ok=True)
        (self.pc2_root / wuwa_rel).write_bytes(b"wuwa-v1.1-from-pc2-later")
        os.utime(self.pc2_root / wuwa_rel, (3000, 3000))
        (self.pc2_root / hsr_rel).parent.mkdir(parents=True, exist_ok=True)
        (self.pc2_root / hsr_rel).write_bytes(b"hsr-hotfix-from-pc2")

        # 1. PC1 disconnects first -> merges WuWa, ignores driverError.log.
        res1 = self._run_auto_merge("lv_game_pc1", self.pc1_root, lv_uuid="u-pc1")
        self.assertFalse(res1["skipped"])
        self.assertEqual([m["path"] for m in res1["merged"]], [wuwa_rel])
        self.assertEqual((self.master_root / wuwa_rel).read_bytes(), b"wuwa-v1.1-from-pc1")
        self.assertFalse((self.master_root / "hoyo/Star Rail Games/driverError.log").exists())
        m_state = mcc.get_master_state(self.state)
        self.assertEqual(m_state["master_gen"], 1)
        self.assertIn("steam:wuthering waves:core", m_state["scopes"])

        # 2. PC2 disconnects later -> SKIPS WuWa (already merged by pc1!), MERGES Star Rail!
        res2 = self._run_auto_merge("lv_game_pc2", self.pc2_root, lv_uuid="u-pc2")
        self.assertFalse(res2["skipped"])
        self.assertEqual([m["path"] for m in res2["merged"]], [hsr_rel])
        # Master WuWa MUST still have PC1's version (never overwritten by PC2).
        self.assertEqual((self.master_root / wuwa_rel).read_bytes(), b"wuwa-v1.1-from-pc1")
        # Master Star Rail has PC2's hotfix.
        self.assertEqual((self.master_root / hsr_rel).read_bytes(), b"hsr-hotfix-from-pc2")
        self.assertTrue(
            any(s["scope"] == "steam:wuthering waves:core" for s in res2["skipped_scopes"])
        )

    def test_stale_clone_never_rolls_back_master_update(self) -> None:
        mcc.record_clone_lineage("lv_game_pc1", base_gen=0, clone_lv_uuid="u-pc1", base=self.state)
        mcc.record_clone_lineage("lv_game_pc2", base_gen=0, clone_lv_uuid="u-pc2", base=self.state)
        wuwa_rel = "SteamLibrary/steamapps/common/Wuthering Waves/Client/Content/data.pak"

        # Master already moved to v1.1 (e.g. via PC1 or Steam updater).
        (self.master_root / wuwa_rel).parent.mkdir(parents=True, exist_ok=True)
        (self.master_root / wuwa_rel).write_bytes(b"v1.1-new")
        os.utime(self.master_root / wuwa_rel, (5000, 5000))
        mcc.bump_master_for_paths(self.state, updated_by="updater:steam", path_prefixes=("SteamLibrary",))

        # PC2 untouched at v1.0 disconnects -> must NOT roll master back to v1.0.
        (self.pc2_root / wuwa_rel).parent.mkdir(parents=True, exist_ok=True)
        (self.pc2_root / wuwa_rel).write_bytes(b"v1.0-old")
        os.utime(self.pc2_root / wuwa_rel, (1000, 1000))

        res2 = self._run_auto_merge("lv_game_pc2", self.pc2_root, lv_uuid="u-pc2")
        self.assertTrue(res2["skipped"])
        self.assertEqual((self.master_root / wuwa_rel).read_bytes(), b"v1.1-new")

    def test_disjoint_voice_packs_both_kept_while_duplicate_pack_skipped(self) -> None:
        mcc.record_clone_lineage("lv_game_pc1", base_gen=0, clone_lv_uuid="u-pc1", base=self.state)
        mcc.record_clone_lineage("lv_game_pc2", base_gen=0, clone_lv_uuid="u-pc2", base=self.state)
        mcc.record_clone_lineage("lv_game_pc3", base_gen=0, clone_lv_uuid="u-pc3", base=self.state)

        ja_pak = "SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/Resources/3.8.0/Lang_ja/pak11.pak"
        ja_mnt = "SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/Resources/3.8.0/Mount/MountLang_ja.txt"
        ko_pak = "SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/Resources/3.8.0/Lang_ko/pak12.pak"
        ko_mnt = "SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/Resources/3.8.0/Mount/MountLang_ko.txt"

        # PC1 downloads JP voice pack.
        for p, data in ((ja_pak, b"ja-audio-pc1"), (ja_mnt, b"::Mount::\nLang_ja\n")):
            (self.pc1_root / p).parent.mkdir(parents=True, exist_ok=True)
            (self.pc1_root / p).write_bytes(data)

        # PC2 downloads KR voice pack (disjoint from JP!).
        for p, data in ((ko_pak, b"ko-audio-pc2"), (ko_mnt, b"::Mount::\nLang_ko\n")):
            (self.pc2_root / p).parent.mkdir(parents=True, exist_ok=True)
            (self.pc2_root / p).write_bytes(data)

        # PC3 also downloads JP voice pack (duplicate of PC1!).
        for p, data in ((ja_pak, b"ja-audio-pc3-dup"), (ja_mnt, b"::Mount::\nLang_ja\n")):
            (self.pc3_root / p).parent.mkdir(parents=True, exist_ok=True)
            (self.pc3_root / p).write_bytes(data)

        r1 = self._run_auto_merge("lv_game_pc1", self.pc1_root, lv_uuid="u-pc1")
        r2 = self._run_auto_merge("lv_game_pc2", self.pc2_root, lv_uuid="u-pc2")
        r3 = self._run_auto_merge("lv_game_pc3", self.pc3_root, lv_uuid="u-pc3")

        self.assertFalse(r1["skipped"])
        self.assertFalse(r2["skipped"])
        self.assertTrue(r3["skipped"])
        # Both JP (from PC1) and KR (from PC2) are on Master; PC3's duplicate JP did NOT overwrite PC1.
        self.assertEqual((self.master_root / ja_pak).read_bytes(), b"ja-audio-pc1")
        self.assertEqual((self.master_root / ko_pak).read_bytes(), b"ko-audio-pc2")

    def test_incomplete_download_and_binary_update_guards_do_not_consume_winner_slot(self) -> None:
        mcc.record_clone_lineage("lv_game_pc1", base_gen=0, clone_lv_uuid="u-pc1", base=self.state)
        mcc.record_clone_lineage("lv_game_pc2", base_gen=0, clone_lv_uuid="u-pc2", base=self.state)

        rel = "SteamLibrary/steamapps/common/Wuthering Waves/Client/Content/patch.pak"
        # PC1 has a leftover .part file (incomplete download!).
        (self.pc1_root / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.pc1_root / rel).write_bytes(b"half-downloaded")
        (self.pc1_root / rel).with_suffix(".pak.part").write_bytes(b"in-progress")

        r1 = self._run_auto_merge("lv_game_pc1", self.pc1_root, lv_uuid="u-pc1")
        self.assertTrue(r1["skipped"])
        self.assertEqual(mcc.get_master_state(self.state)["master_gen"], 0)
        self.assertFalse((self.master_root / rel).exists())

        # PC2 finishes cleanly and wins!
        (self.pc2_root / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.pc2_root / rel).write_bytes(b"clean-complete-patch")
        r2 = self._run_auto_merge("lv_game_pc2", self.pc2_root, lv_uuid="u-pc2")
        self.assertFalse(r2["skipped"])
        self.assertEqual((self.master_root / rel).read_bytes(), b"clean-complete-patch")

        # Binary consistency guard: modified .exe alongside .pak in another game defers scope.
        mcc.record_clone_lineage("lv_game_pc3", base_gen=1, clone_lv_uuid="u-pc3", base=self.state)
        hsr_dir = self.pc3_root / "hoyo" / "Star Rail Games"
        hsr_dir.mkdir(parents=True, exist_ok=True)
        (hsr_dir / "StarRail.exe").write_bytes(b"MZ\x90\x00binary")
        (hsr_dir / "data.pak").write_bytes(b"paired-data")
        r3 = self._run_auto_merge("lv_game_pc3", self.pc3_root, lv_uuid="u-pc3")
        self.assertTrue(r3["skipped"])
        self.assertFalse((self.master_root / "hoyo/Star Rail Games/data.pak").exists())

    def test_tier0_thin_delta_zero_skips_mount_completely(self) -> None:
        mcc.record_clone_lineage("lv_game_pc1", base_gen=0, clone_lv_uuid="u-pc1", base=self.state)
        res = self._run_auto_merge(
            "lv_game_pc1",
            self.pc1_root,
            lv_uuid="u-pc1",
            thin_id=12,
            master_thin_id=1,
            thin_delta_val=0,
        )
        self.assertTrue(res["skipped"])
        self.assertIn("thin_delta=0", res["reason"])

    def test_content_hash_dedup_skips_identical_bytes_with_different_mtime(self) -> None:
        rel = "SteamLibrary/steamapps/common/Wuthering Waves/Client/Content/same.pak"
        (self.master_root / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.master_root / rel).write_bytes(b"identical-bytes-payload")
        os.utime(self.master_root / rel, (1000, 1000))

        (self.pc1_root / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.pc1_root / rel).write_bytes(b"identical-bytes-payload")
        os.utime(self.pc1_root / rel, (9999, 9999))

        res = self._run_auto_merge("lv_game_pc1", self.pc1_root, lv_uuid="u-pc1")
        self.assertTrue(res["skipped"])
        self.assertEqual(mcc.get_master_state(self.state)["master_gen"], 0)

    def test_ai_on_extra_scope_enforces_first_winner_incomplete_and_binary_guards(self) -> None:
        import ai_advisor as aia

        aia.set_config(
            {"mode": "on", "skip_when_vm_running": False, "enable_new_game_detection": False},
            self.state,
        )
        # Keep static whitelist restricted to an unrelated folder so CustomGames/* is strictly AI-discovered.
        mcc.set_whitelist(["StaticOnly"], self.state)

        # --- Subcase 1: Stale generation (first-winner) blocks AI ON extra scope ---
        stale_rel = "CustomGames/StaleGame/assets/patch.pak"
        (self.master_root / stale_rel).parent.mkdir(parents=True, exist_ok=True)
        (self.master_root / stale_rel).write_bytes(b"master-v2")
        (self.pc1_root / stale_rel).parent.mkdir(parents=True, exist_ok=True)
        (self.pc1_root / stale_rel).write_bytes(b"pc1-stale-v1")

        mcc.record_clone_lineage("lv_game_pc1", base_gen=0, clone_lv_uuid="u-pc1", base=self.state)
        mcc.bump_master_generation(
            self.state,
            updated_by="auto-merge:lv_game_other",
            scope_ids=[mcc.resolve_game_scope(stale_rel)[1]],
        )

        with (
            mock.patch.object(aia, "check_vm_schedule_blocks_ai", return_value=None),
            mock.patch.object(
                mcc, "_collect_ai_extra_roots", return_value=(["CustomGames/StaleGame"], [])
            ),
            mock.patch.object(
                aia,
                "evaluate_clone_changes",
                return_value={"merge_approved_paths": [stale_rel]},
            ),
        ):
            r_stale = self._run_auto_merge("lv_game_pc1", self.pc1_root, lv_uuid="u-pc1")
        self.assertTrue(r_stale["skipped"])
        self.assertEqual((self.master_root / stale_rel).read_bytes(), b"master-v2")
        self.assertTrue(
            any(s["scope"] == mcc.resolve_game_scope(stale_rel)[1] for s in r_stale["skipped_scopes"])
        )

        # --- Subcase 2: Incomplete download (.part marker) blocks AI ON extra scope ---
        inc_rel = "CustomGames/IncompleteGame/assets/pack.pak"
        (self.pc2_root / inc_rel).parent.mkdir(parents=True, exist_ok=True)
        (self.pc2_root / inc_rel).write_bytes(b"half-pack")
        (self.pc2_root / inc_rel).with_suffix(".pak.part").write_bytes(b"downloading")
        mcc.record_clone_lineage("lv_game_pc2", base_gen=1, clone_lv_uuid="u-pc2", base=self.state)

        with (
            mock.patch.object(aia, "check_vm_schedule_blocks_ai", return_value=None),
            mock.patch.object(
                mcc, "_collect_ai_extra_roots", return_value=(["CustomGames/IncompleteGame"], [])
            ),
            mock.patch.object(
                aia,
                "evaluate_clone_changes",
                return_value={"merge_approved_paths": [inc_rel]},
            ),
        ):
            r_inc = self._run_auto_merge("lv_game_pc2", self.pc2_root, lv_uuid="u-pc2")
        self.assertTrue(r_inc["skipped"])
        self.assertFalse((self.master_root / inc_rel).exists())
        self.assertTrue(any(s.get("incomplete") for s in r_inc["skipped_scopes"]))

        # --- Subcase 3: Binary update (.exe) alongside data file blocks AI ON extra scope ---
        bin_dir = self.pc3_root / "CustomGames" / "BinaryGame"
        bin_dir.mkdir(parents=True, exist_ok=True)
        bin_data_rel = "CustomGames/BinaryGame/data.pak"
        (bin_dir / "BinaryGame.exe").write_bytes(b"MZ\x90\x00new-exe")
        (bin_dir / "data.pak").write_bytes(b"paired-data")
        mcc.record_clone_lineage("lv_game_pc3", base_gen=1, clone_lv_uuid="u-pc3", base=self.state)

        with (
            mock.patch.object(aia, "check_vm_schedule_blocks_ai", return_value=None),
            mock.patch.object(
                mcc, "_collect_ai_extra_roots", return_value=(["CustomGames/BinaryGame"], [])
            ),
            mock.patch.object(
                aia,
                "evaluate_clone_changes",
                return_value={"merge_approved_paths": [bin_data_rel]},
            ),
        ):
            r_bin = self._run_auto_merge("lv_game_pc3", self.pc3_root, lv_uuid="u-pc3")
        self.assertTrue(r_bin["skipped"])
        self.assertFalse((self.master_root / bin_data_rel).exists())
        self.assertTrue(any(s.get("binary_update") for s in r_bin["skipped_scopes"]))

        # --- Subcase 4: Clean AI ON extra scope merges successfully ---
        clean_rel = "CustomGames/CleanGame/assets/voice.pak"
        (self.pc3_root / clean_rel).parent.mkdir(parents=True, exist_ok=True)
        (self.pc3_root / clean_rel).write_bytes(b"clean-voice-asset")

        with (
            mock.patch.object(aia, "check_vm_schedule_blocks_ai", return_value=None),
            mock.patch.object(
                mcc, "_collect_ai_extra_roots", return_value=(["CustomGames/CleanGame"], [])
            ),
            mock.patch.object(
                aia,
                "evaluate_clone_changes",
                return_value={"merge_approved_paths": [clean_rel]},
            ),
        ):
            r_clean = self._run_auto_merge("lv_game_pc3", self.pc3_root, lv_uuid="u-pc3")
        self.assertFalse(r_clean["skipped"])
        self.assertEqual((self.master_root / clean_rel).read_bytes(), b"clean-voice-asset")


class StorageBackendWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.env_file = self.base / ".env"
        self.env_file.write_text("NAS_STORAGE_BACKEND=lvm\n", encoding="utf-8")
        self.logger = _SilentLogger(self.base / "logs")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_cli_storage_backend_flag_overrides_dotenv_default(self) -> None:
        parser = mcc.build_arg_parser()
        clean_env = {k: v for k, v in os.environ.items() if k != "NAS_STORAGE_BACKEND"}
        clean_env["NAS_ENV_FILE"] = str(self.env_file)
        with mock.patch.dict(os.environ, clean_env, clear=True):
            args_default = parser.parse_args(["state", "--clone", "lv_game_pc1"])
            self.assertEqual(mcc._build_config(args_default).storage_backend, "lvm")

            args_zfs = parser.parse_args(
                ["--storage-backend", "zfs", "state", "--clone", "lv_game_pc1"]
            )
            self.assertEqual(mcc._build_config(args_zfs).storage_backend, "zfs")

            self.env_file.write_text("NAS_STORAGE_BACKEND=zfs\n", encoding="utf-8")
            self.assertEqual(mcc._build_config(args_default).storage_backend, "zfs")

    def test_is_clone_clean_since_refresh_forwards_zfs_backend_overriding_lvm_env(self) -> None:
        import zfs_backend as zb

        clean_env = {k: v for k, v in os.environ.items() if k != "NAS_STORAGE_BACKEND"}
        clean_env["NAS_ENV_FILE"] = str(self.env_file)
        state_no_lineage = self.base / "state-no-lineage"
        state_with_lineage = self.base / "state-with-lineage"
        mcc.record_clone_lineage(
            "lv_game_pc1", base_gen=0, clone_lv_uuid="zfs-guid-1", base=state_with_lineage
        )

        with mock.patch.dict(os.environ, clean_env, clear=True):
            with mock.patch.object(zb, "query_zvol_written_bytes", return_value=0) as mock_written:
                self.assertTrue(
                    mcc.is_clone_clean_since_refresh(
                        "lv_game_pc1",
                        vg="zpool_games",
                        master_lv="lv_game_master",
                        base=state_no_lineage,
                        storage_backend="zfs",
                    )
                )
            mock_written.assert_called_once_with("zpool_games", "lv_game_pc1")

            with mock.patch.object(zb, "query_zvol_written_bytes", return_value=4096):
                self.assertFalse(
                    mcc.is_clone_clean_since_refresh(
                        "lv_game_pc1",
                        vg="zpool_games",
                        master_lv="lv_game_master",
                        base=state_no_lineage,
                        storage_backend="zfs",
                    )
                )

            zfs_lv = nc.LvInfo(
                vg="zpool_games",
                lv="lv_game_pc1",
                attr="Vwi-a-z---",
                lv_uuid="zfs-guid-1",
                backend="zfs",
            )
            with mock.patch.object(mcc.nc, "get_lv_info", return_value=zfs_lv) as mock_get_lv:
                self.assertTrue(
                    mcc.is_clone_clean_since_refresh(
                        "lv_game_pc1",
                        vg="zpool_games",
                        base=state_with_lineage,
                        storage_backend="zfs",
                    )
                )
            mock_get_lv.assert_called_once_with(
                "zpool_games", "lv_game_pc1", backend="zfs"
            )

    def test_scan_merge_ai_triage_and_auto_merge_forward_zfs_backend(self) -> None:
        import ai_advisor as aia
        import zfs_backend as zb

        clean_env = {k: v for k, v in os.environ.items() if k != "NAS_STORAGE_BACKEND"}
        clean_env["NAS_ENV_FILE"] = str(self.env_file)

        state = self.base / "state"
        clone_root = self.base / "clone-fs"
        master_root = self.base / "master-fs"
        (clone_root / "Data").mkdir(parents=True)
        (master_root / "Data").mkdir(parents=True)
        (clone_root / "Data" / "patch.pak").write_bytes(b"zfs-patch-payload")
        mcc.set_whitelist(["Data"], state)

        class FakeMount:
            def __init__(self, mcfg, _logger, read_only=False) -> None:
                self.mcfg = mcfg

            def __enter__(self) -> Path:
                return clone_root if self.mcfg.master_lv == "lv_game_pc1" else master_root

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

        class FakeMasterIscsi:
            has_detached = False

            def __init__(self, *args, **kwargs) -> None:
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

            def mark_lio_save_needed(self) -> None:
                pass

        quiesce_backends: list[str | None] = []

        class RecordingLease:
            skipped_reason = None
            restore_errors: list[str] = []

            def __init__(self, *args, **kwargs) -> None:
                quiesce_backends.append(kwargs.get("storage_backend"))

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

        zfs_clone_info = nc.LvInfo(
            vg="zpool_games",
            lv="lv_game_pc1",
            attr="Vwi-a-z---",
            lv_uuid="zfs-clone-uuid",
            backend="zfs",
            written_bytes=4096,
        )
        cfg = mcc.CloneChangeConfig(
            vg="zpool_games",
            master_lv="lv_game_master",
            state_dir_path=state,
            scan_roots=("Data",),
            scan_work_dir=self.base / "scan-work",
            merge_work_dir=self.base / "merge-work",
            storage_backend="zfs",
        )

        with mock.patch.dict(os.environ, clean_env, clear=True):
            # 1. _scan_clone_impl
            with (
                mock.patch.object(mcc, "_assert_not_maintenance_mounted"),
                mock.patch.object(mcc.nc, "get_lv_info", return_value=zfs_clone_info) as get_lv,
                mock.patch.object(mcc.cs, "verify_master_quiescent"),
                mock.patch.object(mcc.cs, "MasterIscsiQuiesce", FakeMasterIscsi),
                mock.patch.object(mcc.cs, "CloneServingQuiesce", RecordingLease),
                mock.patch.object(mcc.cs, "_import_rtslib", return_value=object()),
                mock.patch.object(mcc, "_import_mount_class", return_value=FakeMount),
            ):
                mcc._scan_clone_impl(cfg, "lv_game_pc1", self.logger, token="tok-zfs")
            self.assertTrue(get_lv.called)
            self.assertTrue(all(c.kwargs.get("backend") == "zfs" for c in get_lv.call_args_list))
            self.assertEqual(quiesce_backends[-1], "zfs")

            # 2. merge_selection
            quiesce_backends.clear()
            with (
                mock.patch.object(mcc, "_assert_not_maintenance_mounted"),
                mock.patch.object(mcc.cs, "verify_master_quiescent"),
                mock.patch.object(mcc.cs, "MasterIscsiQuiesce", FakeMasterIscsi),
                mock.patch.object(mcc.cs, "CloneServingQuiesce", RecordingLease),
                mock.patch.object(mcc.cs, "_import_rtslib", return_value=object()),
                mock.patch.object(mcc, "_import_mount_class", return_value=FakeMount),
                mock.patch.object(zb, "create_pre_mutation_snapshot") as pre_snap,
                mock.patch.object(zb, "ensure_master_generation_snapshot") as gen_snap,
            ):
                merge_res = mcc.merge_selection(cfg, "lv_game_pc1", ["Data/patch.pak"], self.logger)
            self.assertEqual(len(merge_res["merged"]), 1)
            self.assertEqual(quiesce_backends[-1], "zfs")
            pre_snap.assert_called_once()
            gen_snap.assert_called_once()

            # 3. ai_triage_clone
            quiesce_backends.clear()
            aia.set_config(
                {"mode": "advisory", "skip_when_vm_running": False, "enable_new_game_detection": False},
                state,
            )
            with (
                mock.patch.object(aia, "check_vm_schedule_blocks_ai", return_value=None),
                mock.patch.object(mcc, "_assert_not_maintenance_mounted"),
                mock.patch.object(mcc, "_collect_ai_extra_roots", return_value=([], [])),
                mock.patch.object(mcc.nc, "get_lv_info", return_value=zfs_clone_info) as get_lv_ai,
                mock.patch.object(mcc.cs, "verify_master_quiescent"),
                mock.patch.object(mcc.cs, "MasterIscsiQuiesce", FakeMasterIscsi),
                mock.patch.object(mcc.cs, "CloneServingQuiesce", RecordingLease),
                mock.patch.object(mcc.cs, "_import_rtslib", return_value=object()),
                mock.patch.object(mcc, "_import_mount_class", return_value=FakeMount),
            ):
                mcc.ai_triage_clone(cfg, "lv_game_pc1", self.logger)
            get_lv_ai.assert_called_once_with("zpool_games", "lv_game_pc1", backend="zfs")
            self.assertEqual(quiesce_backends[-1], "zfs")

            # 4. auto_merge_clone
            quiesce_backends.clear()
            aia.set_config({"mode": "off"}, state)
            (clone_root / "Data" / "patch2.pak").write_bytes(b"zfs-auto-merge-payload")
            with (
                mock.patch.object(mcc, "_assert_not_maintenance_mounted"),
                mock.patch.object(mcc.nc, "get_lv_info", return_value=zfs_clone_info) as get_lv_am,
                mock.patch.object(mcc.cs, "verify_master_quiescent"),
                mock.patch.object(mcc.cs, "MasterIscsiQuiesce", FakeMasterIscsi),
                mock.patch.object(mcc.cs, "CloneServingQuiesce", RecordingLease),
                mock.patch.object(mcc.cs, "_import_rtslib", return_value=object()),
                mock.patch.object(mcc, "_import_mount_class", return_value=FakeMount),
                mock.patch.object(zb, "ensure_master_generation_snapshot") as am_snap,
            ):
                am_res = mcc.auto_merge_clone(cfg, "lv_game_pc1", self.logger)
            self.assertFalse(am_res["skipped"])
            self.assertTrue(get_lv_am.called)
            self.assertTrue(all(c.kwargs.get("backend") == "zfs" for c in get_lv_am.call_args_list))
            self.assertEqual(quiesce_backends[-1], "zfs")
            am_snap.assert_called_once()


if __name__ == "__main__":
    unittest.main()
