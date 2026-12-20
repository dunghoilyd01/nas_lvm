#!/usr/bin/env python3
"""End-to-end unit tests for HoYoPlay Sophon NAS Auto-Updater & TUI."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from typing import Any
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hoyo_nas.api import (
    BranchInfo,
    HoyoApiClient,
    RemoteGameCatalogEntry,
    SophonCategoryManifest,
    classify_sophon_manifests,
)
from hoyo_nas.backends import (
    BackendError,
    SophonDownloaderBackend,
    SophonToolsBackend,
    apply_deletefiles_and_hdiff,
    resolve_backend,
)
from hoyo_nas.engine import EXIT_ACTION_NEEDED, EXIT_ERROR, EXIT_OK, GameAction, HoyoNasEngine
from hoyo_nas.scanner import (
    ARMED_MARKER_FILENAME,
    CACHE_DIRNAME,
    PredownloadState,
    load_predownload_state,
    parse_ini_simple,
    save_predownload_state,
    scan_installed_games,
    write_or_update_config_ini,
)
import hoyo_nas_updater


def make_catalog(
    genshin_live: str = "5.5.0",
    genshin_pre: str | None = None,
    hsr_live: str = "3.2.0",
    hsr_pre: str | None = "3.3.0",
) -> list[RemoteGameCatalogEntry]:
    return [
        RemoteGameCatalogEntry(
            region="OSREL",
            game_id="gopR6Cufr3",
            biz="hk4e_global",
            name="Genshin Impact",
            exe_file_name="GenshinImpact.exe",
            default_install_dir="Genshin Impact game",
            audio_pkg_scan_dir="GenshinImpact_Data/StreamingAssets/AudioAssets",
            main_branch=BranchInfo(
                branch="main",
                package_id="pkg_gi_main",
                password="pwd_gi_main",
                tag=genshin_live,
                diff_tags=["5.4.0", "5.5.0"],
            ),
            pre_download_branch=(
                BranchInfo(
                    branch="predownload",
                    package_id="pkg_gi_pre",
                    password="pwd_gi_pre",
                    tag=genshin_pre,
                    diff_tags=["5.5.0"],
                )
                if genshin_pre
                else None
            ),
        ),
        RemoteGameCatalogEntry(
            region="OSREL",
            game_id="4ziysqXOQ8",
            biz="hkrpg_global",
            name="Honkai: Star Rail",
            exe_file_name="StarRail.exe",
            default_install_dir="Star Rail Games",
            audio_pkg_scan_dir="",
            main_branch=BranchInfo(
                branch="main",
                package_id="pkg_hsr_main",
                password="pwd_hsr_main",
                tag=hsr_live,
                diff_tags=["3.1.0", "3.2.0"],
            ),
            pre_download_branch=(
                BranchInfo(
                    branch="predownload",
                    package_id="pkg_hsr_pre",
                    password="pwd_hsr_pre",
                    tag=hsr_pre,
                    diff_tags=["3.2.0"],
                )
                if hsr_pre
                else None
            ),
        ),
        RemoteGameCatalogEntry(
            region="OSREL",
            game_id="U5hbdsT9W7",
            biz="nap_global",
            name="Zenless Zone Zero",
            exe_file_name="ZenlessZoneZero.exe",
            default_install_dir="ZenlessZoneZero Game",
            audio_pkg_scan_dir="",
            main_branch=BranchInfo(
                branch="main",
                package_id="pkg_zzz_main",
                password="pwd_zzz_main",
                tag="1.7.0",
                diff_tags=["1.6.0"],
            ),
            pre_download_branch=None,
        ),
    ]


class FakeApiClient(HoyoApiClient):
    def __init__(self, catalog: list[RemoteGameCatalogEntry]) -> None:
        super().__init__(timeout=1.0, retries=1)
        self.catalog = catalog
        self.calls = 0

    def fetch_catalog(self, regions: list[str] | None = None, language: str = "en-us") -> list[RemoteGameCatalogEntry]:
        self.calls += 1
        return list(self.catalog)

    def fetch_sophon_build(self, region: str, branch_info: BranchInfo) -> list[SophonCategoryManifest]:
        if "bh3" in branch_info.package_id:
            return [
                SophonCategoryManifest(
                    category_id="1",
                    category_name="Game",
                    matching_field="game",
                    manifest_id="m_game",
                    manifest_checksum="abc",
                    manifest_url_prefix="https://cdn/m",
                    chunk_url_prefix="https://cdn/c",
                    compressed_size=850 * 1024**2,
                    uncompressed_size=1400 * 1024**2,
                ),
                SophonCategoryManifest(
                    category_id="2",
                    category_name="ASB",
                    matching_field="asb",
                    manifest_id="m_asb",
                    manifest_checksum="def",
                    manifest_url_prefix="https://cdn/m",
                    chunk_url_prefix="https://cdn/c",
                    compressed_size=30 * 1024**3,
                    uncompressed_size=33 * 1024**3,
                ),
            ]

        base = [
            SophonCategoryManifest(
                category_id="1",
                category_name="Game",
                matching_field="game",
                manifest_id="m_game",
                manifest_checksum="abc",
                manifest_url_prefix="https://cdn/m",
                chunk_url_prefix="https://cdn/c",
                compressed_size=70 * 1024**3,
                uncompressed_size=85 * 1024**3,
            ),
            SophonCategoryManifest(
                category_id="2",
                category_name="Japanese",
                matching_field="ja-jp",
                manifest_id="m_ja",
                manifest_checksum="ja",
                manifest_url_prefix="https://cdn/m",
                chunk_url_prefix="https://cdn/c",
                compressed_size=14 * 1024**3,
                uncompressed_size=16 * 1024**3,
            ),
            SophonCategoryManifest(
                category_id="3",
                category_name="English",
                matching_field="en-us",
                manifest_id="m_en",
                manifest_checksum="en",
                manifest_url_prefix="https://cdn/m",
                chunk_url_prefix="https://cdn/c",
                compressed_size=12 * 1024**3,
                uncompressed_size=15 * 1024**3,
            ),
            SophonCategoryManifest(
                category_id="4",
                category_name="Chinese",
                matching_field="zh-cn",
                manifest_id="m_zh",
                manifest_checksum="zh",
                manifest_url_prefix="https://cdn/m",
                chunk_url_prefix="https://cdn/c",
                compressed_size=11 * 1024**3,
                uncompressed_size=13 * 1024**3,
            ),
            SophonCategoryManifest(
                category_id="5",
                category_name="Korean",
                matching_field="ko-kr",
                manifest_id="m_ko",
                manifest_checksum="ko",
                manifest_url_prefix="https://cdn/m",
                chunk_url_prefix="https://cdn/c",
                compressed_size=11 * 1024**3,
                uncompressed_size=13 * 1024**3,
            ),
        ]
        if "zzz" in branch_info.package_id:
            base.extend(
                [
                    SophonCategoryManifest(
                        category_id="100",
                        category_name="Chapter 6",
                        matching_field="10108",
                        manifest_id="m_c6",
                        manifest_checksum="c6",
                        manifest_url_prefix="https://cdn/m",
                        chunk_url_prefix="https://cdn/c",
                        compressed_size=120 * 1024**2,
                        uncompressed_size=120 * 1024**2,
                    ),
                    SophonCategoryManifest(
                        category_id="101",
                        category_name="Prologue JP",
                        matching_field="ja-jp-10100",
                        manifest_id="m_pjp",
                        manifest_checksum="pjp",
                        manifest_url_prefix="https://cdn/m",
                        chunk_url_prefix="https://cdn/c",
                        compressed_size=50 * 1024**2,
                        uncompressed_size=50 * 1024**2,
                    ),
                ]
            )
        return base


class TestHoyoNasUpdater(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "HoYoPlay"
        self.root.mkdir(parents=True)

        # Create a mock Sophon.Downloader executable script that records invocations & writes dummy files
        self.log_file = Path(self.tmp.name) / "backend_calls.log"
        self.fake_sd = Path(self.tmp.name) / "Sophon.Downloader"
        self.fake_sd.write_text(
            f"""#!/usr/bin/env python3
import os, pathlib, sys
args = sys.argv[1:]
with open({str(self.log_file)!r}, "a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\\n")
mode = args[0]
game_id = args[1]
pkg = args[2]
out_dir = pathlib.Path(args[4] if mode == "full" else args[5])
ver = args[3] if mode == "full" else args[4]
out_dir.mkdir(parents=True, exist_ok=True)
(out_dir / f"updated_{{pkg}}_{{ver}}.dat").write_text(f"{{game_id}}:{{pkg}}:{{ver}}", encoding="utf-8")
if "--branch=predownload" in args and pkg == "game":
    (out_dir / "deletefiles.txt").write_text("obsolete_old_asset.pck\\n", encoding="utf-8")
print(f"Mock downloaded {{mode}} {{game_id}} {{pkg}} -> {{ver}}")
""",
            encoding="utf-8",
        )
        self.fake_sd.chmod(self.fake_sd.stat().st_mode | stat.S_IXUSR)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _seed_game(
        self,
        subdir: str,
        exe_name: str,
        version: str,
        audio_markers: list[str],
    ) -> Path:
        gdir = self.root / "games" / subdir
        gdir.mkdir(parents=True, exist_ok=True)
        (gdir / exe_name).write_bytes(b"MZ_FAKE_EXE")
        (gdir / "obsolete_old_asset.pck").write_bytes(b"OLD_DATA")
        write_or_update_config_ini(gdir, version, "hk4e_global")
        for m in audio_markers:
            (gdir / m).touch()
        return gdir

    def test_crlf_config_ini_preserved(self) -> None:
        gdir = self.root / "Genshin Impact game"
        gdir.mkdir(parents=True)
        cfg = gdir / "config.ini"
        cfg.write_bytes(b"[General]\r\nchannel=1\r\ncps=hoyoverse\r\ngame_version=5.4.0\r\nsub_channel=0\r\n")

        write_or_update_config_ini(gdir, "5.5.0", "hk4e_global")
        raw = cfg.read_bytes()
        self.assertIn(b"\r\ngame_version=5.5.0\r\n", raw)
        self.assertIn(b"cps=hoyoverse\r\n", raw)
        parsed = parse_ini_simple(cfg)
        self.assertEqual(parsed["general"]["game_version"], "5.5.0")

    def test_full_lifecycle_update_predownload_and_maintenance_extract(self) -> None:
        # Seed Genshin at outdated 5.4.0 (live=5.5.0) + HSR at current 3.2.0 (predownload=3.3.0 available)
        gi_dir = self._seed_game(
            "Genshin Impact game",
            "GenshinImpact.exe",
            "5.4.0",
            ["Audio_English(US)_pkg_version", "Audio_Japanese_pkg_version"],
        )
        hsr_dir = self._seed_game(
            "Star Rail Games",
            "StarRail.exe",
            "3.2.0",
            ["Audio_Japanese_pkg_version"],
        )
        # Also place a root HoYoPlay launcher config.ini (no game_version) to ensure scanner ignores it
        (self.root / "config.ini").write_text("[launcher]\nlanguage=en-us\n", encoding="utf-8")

        fake_api = FakeApiClient(make_catalog(genshin_live="5.5.0", hsr_live="3.2.0", hsr_pre="3.3.0"))

        with patch("hoyo_nas_updater.HoyoApiClient", return_value=fake_api):
            # 1. --check-only --fail-on-outdated must return exit code 10 without touching files
            rc_check = hoyo_nas_updater.main(
                [str(self.root), "--check-only", "--fail-on-outdated"]
            )
            self.assertEqual(rc_check, EXIT_ACTION_NEEDED)
            self.assertEqual(parse_ini_simple(gi_dir / "config.ini")["general"]["game_version"], "5.4.0")

            # 2. Run terminal CLI auto-sync (--cli /path): Genshin updates immediately (5.4.0 -> 5.5.0),
            #    HSR predownloads 3.3.0 into cache — even when invoked from an interactive TTY!
            with patch("sys.stdin.isatty", return_value=True), patch("sys.stdout.isatty", return_value=True):
                rc_sync = hoyo_nas_updater.main(
                    [
                        "--cli",
                        str(self.root),
                        "--backend",
                        "sophon-downloader",
                        "--sophon-bin",
                        str(self.fake_sd),
                    ]
                )
            self.assertEqual(rc_sync, EXIT_OK)

        # Verify Genshin updated immediately to 5.5.0 with both en-us and ja-jp audio packs
        self.assertEqual(parse_ini_simple(gi_dir / "config.ini")["general"]["game_version"], "5.5.0")
        self.assertTrue((gi_dir / "updated_game_5.5.0.dat").is_file())
        self.assertTrue((gi_dir / "updated_en-us_5.5.0.dat").is_file())
        self.assertTrue((gi_dir / "updated_ja-jp_5.5.0.dat").is_file())

        # Verify HSR live folder is STILL untouched at 3.2.0, while 3.3.0 is staged in .sophon_cache & armed!
        self.assertEqual(parse_ini_simple(hsr_dir / "config.ini")["general"]["game_version"], "3.2.0")
        self.assertFalse((hsr_dir / "updated_game_3.3.0.dat").exists())
        armed_marker = self.root / CACHE_DIRNAME / ARMED_MARKER_FILENAME
        self.assertTrue(armed_marker.is_file())
        self.assertIn("hkrpg_global:3.3.0", armed_marker.read_text(encoding="utf-8"))

        # 3. Re-running before maintenance should do nothing (PREDOWNLOAD_READY, exit 0 on check)
        with patch("hoyo_nas_updater.HoyoApiClient", return_value=fake_api):
            rc_recheck = hoyo_nas_updater.main(
                [str(self.root), "--check-only", "--fail-on-outdated"]
            )
            self.assertEqual(rc_recheck, EXIT_OK)

        # 4. Simulate SERVER MAINTENANCE STARTING: HSR main.tag flips to 3.3.0, pre_download becomes None!
        maint_api = FakeApiClient(make_catalog(genshin_live="5.5.0", hsr_live="3.3.0", hsr_pre=None))
        calls_before = len(self.log_file.read_text(encoding="utf-8").splitlines())

        with patch("hoyo_nas_updater.HoyoApiClient", return_value=maint_api):
            rc_watch = hoyo_nas_updater.main(
                [
                    str(self.root),
                    "--watch-maintenance",
                    "--backend",
                    "sophon-downloader",
                    "--sophon-bin",
                    str(self.fake_sd),
                ]
            )
            self.assertEqual(rc_watch, EXIT_OK)

        # Verify HSR extracted from local predownload cache with ZERO new network downloads!
        calls_after = len(self.log_file.read_text(encoding="utf-8").splitlines())
        self.assertEqual(calls_before, calls_after)
        self.assertEqual(parse_ini_simple(hsr_dir / "config.ini")["general"]["game_version"], "3.3.0")
        self.assertTrue((hsr_dir / "updated_game_3.3.0.dat").is_file())
        self.assertTrue((hsr_dir / "updated_ja-jp_3.3.0.dat").is_file())
        # Verify deletefiles.txt removed obsolete asset during extraction!
        self.assertFalse((hsr_dir / "obsolete_old_asset.pck").exists())
        # Verify armed marker was disarmed!
        self.assertFalse(armed_marker.exists())

        # 5. Subsequent --watch-maintenance exits in 1ms with ZERO API calls!
        maint_api.calls = 0
        with patch("hoyo_nas_updater.HoyoApiClient", return_value=maint_api):
            rc_idle = hoyo_nas_updater.main([str(self.root), "--watch-maintenance"])
            self.assertEqual(rc_idle, EXIT_OK)
            self.assertEqual(maint_api.calls, 0)

    def test_install_uninstall_and_diff_tags_fallback(self) -> None:
        # Seed Genshin at ancient v5.1.0 (not in diff_tags ["5.4.0", "5.5.0"]) -> must fallback to 'full'
        gi_dir = self._seed_game("Genshin Impact game", "GenshinImpact.exe", "5.1.0", ["Audio_English(US)_pkg_version"])
        fake_api = FakeApiClient(make_catalog(genshin_live="5.5.0", hsr_pre=None))

        with patch("hoyo_nas_updater.HoyoApiClient", return_value=fake_api):
            # Install ZZZ headlessly
            rc_inst = hoyo_nas_updater.main(
                [
                    str(self.root),
                    "--install",
                    "nap_global",
                    "--audio",
                    "en-us,ja-jp",
                    "--backend",
                    "sophon-downloader",
                    "--sophon-bin",
                    str(self.fake_sd),
                ]
            )
            self.assertEqual(rc_inst, EXIT_OK)
            zzz_dir = self.root / "games" / "ZenlessZoneZero Game"
            self.assertTrue((zzz_dir / "config.ini").is_file())
            self.assertEqual(parse_ini_simple(zzz_dir / "config.ini")["general"]["game_version"], "1.7.0")
            self.assertTrue((zzz_dir / "Audio_Japanese_pkg_version").is_file())

            # Run --auto sync to test Genshin 5.1.0 -> 5.5.0 fallback to 'full'
            rc_upd = hoyo_nas_updater.main(
                [
                    "--auto",
                    str(self.root),
                    "--backend",
                    "sophon-downloader",
                    "--sophon-bin",
                    str(self.fake_sd),
                ]
            )
            self.assertEqual(rc_upd, EXIT_OK)
            self.assertIn("full gopR6Cufr3 game 5.5.0", self.log_file.read_text(encoding="utf-8"))
            self.assertEqual(parse_ini_simple(gi_dir / "config.ini")["general"]["game_version"], "5.5.0")

            # Uninstall ZZZ
            rc_rm = hoyo_nas_updater.main([str(self.root), "--uninstall", "nap_global", "--yes"])
            self.assertEqual(rc_rm, EXIT_OK)
            self.assertFalse(zzz_dir.exists())

    def test_sophon_tools_backend_template_formatting(self) -> None:
        from hoyo_nas.api import REGIONS

        backend = SophonToolsBackend("/usr/local/bin/sophon-tools", threads=8)
        entry = make_catalog()[0]
        assert entry.main_branch is not None
        common = dict(
            region=entry.region,
            sophon_region="china" if entry.region == "CNREL" else "global",
            launcher_id=REGIONS[entry.region].launcher_id,
            biz=entry.biz,
            game_id=entry.game_id,
            short_id=entry.short_id,
            package="game",
            branch="main",
            package_id=entry.main_branch.package_id,
            password=entry.main_branch.password,
            from_ver="5.4.0",
            to_ver="5.5.0",
            output_dir="/mnt/nas/Genshin Impact game",
            cache_dir="/mnt/nas/.sophon_cache/hk4e_global/5.5.0",
        )

        dl_cmd = backend._format_cmd(backend.download_template, **common)
        self.assertEqual(dl_cmd[:2], ["/usr/local/bin/sophon-tools", "download"])
        self.assertIn("--region", dl_cmd)
        self.assertIn("global", dl_cmd)
        self.assertIn("--launcher-id", dl_cmd)
        self.assertIn("--component", dl_cmd)
        self.assertIn("--version", dl_cmd)
        self.assertNotIn("--game", dl_cmd)
        self.assertNotIn("--output", dl_cmd)
        self.assertEqual(dl_cmd[-2:], [entry.game_id, "/mnt/nas/Genshin Impact game"])

        upd_cmd = backend._format_cmd(backend.update_template, **common)
        self.assertEqual(upd_cmd[:2], ["/usr/local/bin/sophon-tools", "update"])
        self.assertIn("--from-version", upd_cmd)
        self.assertIn("--to-version", upd_cmd)
        self.assertIn("--chunks-dir", upd_cmd)
        self.assertIn("--threads", upd_cmd)
        self.assertIn("8", upd_cmd)
        self.assertNotIn("--temp", upd_cmd)
        self.assertEqual(upd_cmd[-2:], [entry.game_id, "/mnt/nas/Genshin Impact game"])

        pre_cmd = backend._format_cmd(backend.predownload_template, **common)
        self.assertEqual(pre_cmd[:2], ["/usr/local/bin/sophon-tools", "update"])
        self.assertIn("--patch-assets", pre_cmd)
        self.assertIn("false", pre_cmd)
        self.assertIn("--delete-unused-assets", pre_cmd)
        self.assertIn("--delete-applied-chunks", pre_cmd)
        self.assertIn("--chunks-dir", pre_cmd)

    def test_sophon_tools_json_progress_streaming(self) -> None:
        from hoyo_nas.backends import _SophonJsonProgressAdapter, _parse_sophon_json_event

        # Command preparation: injects --output-format json on default templates when non-TTY
        backend = SophonToolsBackend("/usr/local/bin/sophon-tools")
        base_cmd = ["/usr/local/bin/sophon-tools", "download", "--region", "global", "gid", "/out"]
        with patch("hoyo_nas.backends.sys.stdout.isatty", return_value=False):
            run_cmd, parse_json = backend._prepare_streaming_cmd(base_cmd, is_custom=False)
            self.assertTrue(parse_json)
            self.assertEqual(
                run_cmd,
                [
                    "/usr/local/bin/sophon-tools",
                    "download",
                    "--region",
                    "global",
                    "--output-format",
                    "json",
                    "gid",
                    "/out",
                ],
            )
            # Custom template without --output-format stays untouched
            custom_cmd, custom_parse = backend._prepare_streaming_cmd(base_cmd, is_custom=True)
            self.assertFalse(custom_parse)
            self.assertEqual(custom_cmd, base_cmd)
            # Explicit --output-format text is respected
            txt_cmd = [*base_cmd[:-2], "--output-format", "text", *base_cmd[-2:]]
            got_cmd, got_parse = backend._prepare_streaming_cmd(txt_cmd, is_custom=False)
            self.assertFalse(got_parse)
            self.assertEqual(got_cmd, txt_cmd)
            # Explicit --output-format=json enables JSON parsing even on custom templates
            eq_cmd = [*base_cmd[:-2], "--output-format=json", *base_cmd[-2:]]
            got_eq, got_eq_parse = backend._prepare_streaming_cmd(eq_cmd, is_custom=True)
            self.assertTrue(got_eq_parse)
            self.assertEqual(got_eq, eq_cmd)

        with patch("hoyo_nas.backends.sys.stdout.isatty", return_value=True):
            tty_cmd, tty_parse = backend._prepare_streaming_cmd(base_cmd, is_custom=False)
            self.assertFalse(tty_parse)
            self.assertEqual(tty_cmd, base_cmd)

        # JSON parser handles real sophon-cli event shapes and ignores non-progress dicts
        self.assertEqual(
            _parse_sophon_json_event('{"download":{"current":512,"total":1024}}'),
            ("downloading", "Downloading", 512.0, 1024.0, True),
        )
        self.assertEqual(
            _parse_sophon_json_event(
                '{"verify":{"current":1024,"path":"/tmp/a.dll","result":"valid","total":2048}}'
            ),
            ("verifying", "Verifying", 1024.0, 2048.0, True),
        )
        self.assertEqual(
            _parse_sophon_json_event('{"patch":{"current":10,"total":20}}'),
            ("patching", "Patching", 10.0, 20.0, True),
        )
        self.assertEqual(
            _parse_sophon_json_event('{"delete_unused":{"current":3,"total":10}}'),
            ("cleaning", "Cleaning", 3.0, 10.0, False),
        )
        self.assertIsNone(_parse_sophon_json_event('{"error":{"current":1,"total":2}}'))
        self.assertIsNone(_parse_sophon_json_event('{"download":{"current":true,"total":2}}'))
        self.assertIsNone(_parse_sophon_json_event('{"download":{"current":1,"total":0}}'))

        # Adapter throttles rapid updates, flushes stage transitions and completion once, and forwards plain text
        emitted: list[str] = []
        adapter = _SophonJsonProgressAdapter(emitted.append, "game", min_interval_sec=1.0)
        with patch("hoyo_nas.backends.time.monotonic", side_effect=[10.0, 10.2, 11.1, 11.2, 11.3, 11.4, 11.5]):
            adapter('{"verify":{"current":1024,"path":"a","result":"valid","total":2048}}')
            adapter('{"download":{"current":256,"total":1024}}')
            adapter('{"download":{"current":512,"total":1024}}')
            adapter('{"download":{"current":768,"total":1024}}')
            adapter('{"download":{"current":1024,"total":1024}}')
            adapter('{"download":{"current":1024,"total":1024}}')
            adapter('{"download":{"current":128,"total":1024}}')
        adapter("plain error text")
        adapter('{"error":{"message":"boom"}}')
        self.assertEqual(
            emitted,
            [
                "Verifying game: 50.0% (1.0 KiB / 2.0 KiB)",
                "Downloading game: 25.0% (256 B / 1.0 KiB)",
                "Downloading game: 75.0% (768 B / 1.0 KiB)",
                "Downloading game: 100.0% (1.0 KiB / 1.0 KiB)",
                "Downloading game: 12.5% (128 B / 1.0 KiB)",
                "plain error text",
                '{"error":{"message":"boom"}}',
            ],
        )

        # End-to-end download_packages with a fake sophon-tools emitting JSON lines
        fake_st = self.root / "fake_sophon_tools.py"
        fake_st.write_text(
            """#!/usr/bin/env python3
import json, sys
if "--output-format" not in sys.argv or sys.argv[sys.argv.index("--output-format") + 1] != "json":
    sys.exit(3)
print(json.dumps({"download": {"current": 512 * 1024, "total": 1024 * 1024}}), flush=True)
print(json.dumps({"download": {"current": 1024 * 1024, "total": 1024 * 1024}}), flush=True)
""",
            encoding="utf-8",
        )
        fake_st.chmod(0o755)
        entry = make_catalog()[1]  # Honkai: Star Rail
        assert entry.main_branch is not None
        logs: list[str] = []
        with patch("hoyo_nas.backends.sys.stdout.isatty", return_value=False):
            SophonToolsBackend(str(fake_st)).download_packages(
                entry,
                entry.main_branch,
                ["game", "ja-jp"],
                self.root / "hsr",
                self.root / "cache",
                logs.append,
            )
        self.assertTrue(any("[PROGRESS] hoyo 1/2 pkg=game biz=hkrpg_global" in l for l in logs))
        self.assertTrue(any("Downloading game: 50.0% (512.0 KiB / 1.0 MiB)" in l for l in logs))
        self.assertTrue(any("Downloading game: 100.0% (1.0 MiB / 1.0 MiB)" in l for l in logs))
        self.assertTrue(any("[PROGRESS] hoyo 2/2 pkg=ja-jp biz=hkrpg_global" in l for l in logs))
        self.assertTrue(any("Downloading ja-jp: 100.0% (1.0 MiB / 1.0 MiB)" in l for l in logs))

    def test_api_response_parsing(self) -> None:
        client = HoyoApiClient()
        responses: dict[str, dict[str, Any]] = {
            "getGames": {
                "games": [
                    {"id": "gopR6Cufr3", "biz": "hk4e_global", "display": {"name": "Genshin Impact"}}
                ]
            },
            "getGameBranches": {
                "game_branches": [
                    {
                        "game": {"id": "gopR6Cufr3", "biz": "hk4e_global"},
                        "main": {"package_id": "p1", "branch": "main", "password": "pw1", "tag": "5.5.0", "diff_tags": ["5.4.0"]},
                        "pre_download": {"package_id": "p2", "branch": "predownload", "password": "pw2", "tag": "5.6.0", "diff_tags": ["5.5.0"]},
                    }
                ]
            },
            "getGameConfigs": {
                "launch_configs": [
                    {
                        "game": {"id": "gopR6Cufr3"},
                        "exe_file_name": "GenshinImpact.exe",
                        "installation_dir": "Genshin Impact game",
                        "audio_pkg_scan_dir": "GenshinImpact_Data/StreamingAssets/AudioAssets",
                    }
                ]
            },
        }

        def fake_req(url: str, method: str = "GET", body: bytes | None = None) -> dict[str, Any]:
            for key, val in responses.items():
                if key in url:
                    return val
            return {}

        with patch.object(client, "_request_json", side_effect=fake_req):
            cat = client.fetch_catalog(regions=["OSREL"])
            self.assertEqual(len(cat), 1)
            self.assertEqual(cat[0].name, "Genshin Impact")
            self.assertEqual(cat[0].main_branch.tag, "5.5.0")  # type: ignore[union-attr]
            self.assertEqual(cat[0].pre_download_branch.tag, "5.6.0")  # type: ignore[union-attr]


    def test_cli_flag_modes_and_chained_update_predownload(self) -> None:
        # 1. Interactive TTY without --cli / --auto launches TUI by default
        fake_api = FakeApiClient(make_catalog(genshin_live="5.5.0", genshin_pre="5.6.0", hsr_pre=None))
        with (
            patch("hoyo_nas_updater.HoyoApiClient", return_value=fake_api),
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
            patch("hoyo_nas.tui.HoyoNasTui.run", return_value=0) as mock_tui_run,
        ):
            rc_tui = hoyo_nas_updater.main([str(self.root)])
            self.assertEqual(rc_tui, EXIT_OK)
            mock_tui_run.assert_called_once()

        # 2. Running --cli without a folder path raises argparse SystemExit(2)
        with self.assertRaises(SystemExit) as ctx:
            hoyo_nas_updater.main(["--cli"])
        self.assertEqual(ctx.exception.code, 2)

        # 3. Running -a /path when Genshin is at 5.4.0, live is 5.5.0, AND predownload 5.6.0 is open
        #    updates 5.4.0 -> 5.5.0 AND immediately predownloads 5.6.0 in one single run!
        gi_dir = self._seed_game("Genshin Impact game", "GenshinImpact.exe", "5.4.0", ["Audio_English(US)_pkg_version"])
        with (
            patch("hoyo_nas_updater.HoyoApiClient", return_value=fake_api),
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
        ):
            rc_auto = hoyo_nas_updater.main(
                [
                    "-a",
                    str(self.root),
                    "--backend",
                    "sophon-downloader",
                    "--sophon-bin",
                    str(self.fake_sd),
                ]
            )
            self.assertEqual(rc_auto, EXIT_OK)

        # Live folder is now at 5.5.0 AND 5.6.0 predownload is already cached & armed!
        self.assertEqual(parse_ini_simple(gi_dir / "config.ini")["general"]["game_version"], "5.5.0")
        armed = (self.root / CACHE_DIRNAME / ARMED_MARKER_FILENAME).read_text(encoding="utf-8")
        self.assertIn("hk4e_global:5.6.0", armed)

    def test_resolve_backend_infers_downloader_and_validates_explicit_path(self) -> None:
        # auto mode with --sophon-bin pointing to Sophon.Downloader must pick SophonDownloaderBackend
        backend = resolve_backend("auto", sophon_bin=str(self.fake_sd))
        self.assertIsInstance(backend, SophonDownloaderBackend)

        # Invalid explicit --sophon-bin must raise BackendError instead of silently falling back
        with self.assertRaises(BackendError):
            resolve_backend("auto", sophon_bin=str(self.root / "nonexistent_bin"))

    def test_hdiff_and_deletefiles_security_backslash_and_cleanup(self) -> None:
        gdir = self.root / "games" / "TestGame"
        sub = gdir / "Data"
        sub.mkdir(parents=True)
        outside = self.root / "do_not_touch.txt"
        outside.write_text("SAFE", encoding="utf-8")

        target = sub / "asset.pck"
        target.write_text("OLD", encoding="utf-8")
        (sub / "asset.pck.hdiff").write_text("DIFF", encoding="utf-8")
        (gdir / "obsolete.dat").write_text("DEL", encoding="utf-8")
        (gdir / "hdifffiles.txt").write_text(
            '{"remoteName": "Data\\\\asset.pck"}\n{"remoteName": "../do_not_touch.txt"}\n',
            encoding="utf-8",
        )
        (gdir / "deletefiles.txt").write_text(
            "obsolete.dat\n../../do_not_touch.txt\n",
            encoding="utf-8",
        )

        # Mock hpatchz that writes PATCHED to its output path arg
        fake_hpatchz = Path(self.tmp.name) / "hpatchz"
        fake_hpatchz.write_text(
            "#!/usr/bin/env python3\nimport pathlib, sys\npathlib.Path(sys.argv[4]).write_text('PATCHED', encoding='utf-8')\n",
            encoding="utf-8",
        )
        fake_hpatchz.chmod(fake_hpatchz.stat().st_mode | stat.S_IXUSR)

        logs: list[str] = []
        apply_deletefiles_and_hdiff(gdir, gdir, str(fake_hpatchz), logs.append)

        self.assertEqual(target.read_text(encoding="utf-8"), "PATCHED")
        self.assertFalse((sub / "asset.pck.hdiff").exists())
        self.assertFalse((gdir / "obsolete.dat").exists())
        self.assertTrue(outside.is_file())
        self.assertEqual(outside.read_text(encoding="utf-8"), "SAFE")
        # In-place update must clean up hdifffiles.txt and deletefiles.txt
        self.assertFalse((gdir / "hdifffiles.txt").exists())
        self.assertFalse((gdir / "deletefiles.txt").exists())

    def test_empty_diff_tags_falls_back_to_full_download(self) -> None:
        cat = make_catalog(genshin_live="5.5.0")
        assert cat[0].main_branch is not None
        cat[0].main_branch.diff_tags = []
        gi_dir = self._seed_game("Genshin Impact game", "GenshinImpact.exe", "5.4.0", ["Audio_English(US)_pkg_version"])

        backend = SophonDownloaderBackend([str(self.fake_sd)])
        logs: list[str] = []
        backend.update_live(cat[0], cat[0].main_branch, "5.4.0", ["en-us"], gi_dir, self.root / "cache", logs.append)
        self.assertIn("full gopR6Cufr3 game 5.5.0", self.log_file.read_text(encoding="utf-8"))

    def test_predownload_extract_checks_from_version_and_audio_langs(self) -> None:
        hsr_dir = self._seed_game(
            "Star Rail Games",
            "StarRail.exe",
            "3.2.0",
            ["Audio_English(US)_pkg_version", "Audio_Japanese_pkg_version"],
        )
        # Predownload was staged with ONLY en-us (missing ja-jp!)
        cache_dir = self.root / CACHE_DIRNAME / "hkrpg_global" / "3.3.0"
        cache_dir.mkdir(parents=True)
        save_predownload_state(
            self.root,
            PredownloadState(
                biz="hkrpg_global",
                from_version="3.2.0",
                target_version="3.3.0",
                branch_package_id="pkg_hsr_pre",
                audio_langs=["en-us"],
                backend="sophon-downloader",
                status="ready",
                cache_dir=cache_dir,
            ),
        )
        fake_api = FakeApiClient(make_catalog(hsr_live="3.3.0", hsr_pre=None))
        engine = HoyoNasEngine(self.root, fake_api)
        plans = {p.catalog.biz: p for p in engine.build_status_plans()}
        # Missing ja-jp audio in predownload must fall back to UPDATE_AVAILABLE, not partial EXTRACT_PREDOWNLOAD
        self.assertEqual(plans["hkrpg_global"].action, GameAction.UPDATE_AVAILABLE)
        self.assertEqual(hsr_dir, plans["hkrpg_global"].installed.install_path)  # type: ignore[union-attr]

    def test_relocated_mount_predownload_and_cn_global_disambiguation(self) -> None:
        # 1. Relocated mount path: cache_dir inside JSON points to old mount, falls back to current games_root
        cache_dir = self.root / CACHE_DIRNAME / "hkrpg_global" / "3.3.0"
        cache_dir.mkdir(parents=True)
        save_predownload_state(
            self.root,
            PredownloadState(
                biz="hkrpg_global",
                from_version="3.2.0",
                target_version="3.3.0",
                branch_package_id="pkg",
                audio_langs=["en-us"],
                backend="sophon-downloader",
                status="ready",
                cache_dir=Path("/old/mount/HoYoPlay/.sophon_cache/hkrpg_global/3.3.0"),
            ),
        )
        loaded = load_predownload_state(self.root, "hkrpg_global")
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.cache_dir, cache_dir)

        # 2. Disambiguate CN vs Global Star Rail (same StarRail.exe!) via folder name and game_biz
        cat = make_catalog() + [
            RemoteGameCatalogEntry(
                region="CNREL",
                game_id="cn_hsr_id",
                biz="hkrpg_cn",
                name="Honkai: Star Rail CN",
                exe_file_name="StarRail.exe",
                default_install_dir="Star Rail Game",
                audio_pkg_scan_dir="",
                main_branch=BranchInfo("main", "p", "pw", "3.2.0", ["3.1.0"]),
            )
        ]
        self._seed_game("Star Rail Games", "StarRail.exe", "3.2.0", ["Audio_English(US)_pkg_version"])
        self._seed_game("Star Rail Game", "StarRail.exe", "3.2.0", ["Audio_Chinese_pkg_version"])
        installed = scan_installed_games(self.root, cat)
        self.assertIn("hkrpg_global", installed)
        self.assertIn("hkrpg_cn", installed)
        self.assertEqual(installed["hkrpg_global"].install_path.name, "Star Rail Games")
        self.assertEqual(installed["hkrpg_cn"].install_path.name, "Star Rail Game")

    def test_config_ini_updates_only_general_section_and_stale_armed_cleanup(self) -> None:
        gdir = self.root / "games" / "Genshin Impact game"
        gdir.mkdir(parents=True)
        (gdir / "GenshinImpact.exe").write_bytes(b"MZ")
        cfg = gdir / "config.ini"
        cfg.write_bytes(
            b"[General]\r\ngame_version=5.5.0\r\ncps=hoyoverse\r\n"
            b"[Custom]\r\ngame_version=keep_me\r\n"
        )
        write_or_update_config_ini(gdir, "5.6.0", "hk4e_global")
        parsed = parse_ini_simple(cfg)
        self.assertEqual(parsed["general"]["game_version"], "5.6.0")
        self.assertEqual(parsed["custom"]["game_version"], "keep_me")

        # Stale .predownload_armed when game is already UP_TO_DATE must be cleaned on watch-maintenance
        cache_dir = self.root / CACHE_DIRNAME / "hk4e_global" / "5.6.0"
        cache_dir.mkdir(parents=True)
        save_predownload_state(
            self.root,
            PredownloadState(
                biz="hk4e_global",
                from_version="5.5.0",
                target_version="5.6.0",
                branch_package_id="p",
                audio_langs=["en-us"],
                backend="sophon-downloader",
                status="ready",
                cache_dir=cache_dir,
            ),
        )
        armed_marker = self.root / CACHE_DIRNAME / ARMED_MARKER_FILENAME
        self.assertTrue(armed_marker.is_file())
        fake_api = FakeApiClient(make_catalog(genshin_live="5.6.0", genshin_pre=None))
        with patch("hoyo_nas_updater.HoyoApiClient", return_value=fake_api):
            rc = hoyo_nas_updater.main([str(self.root), "--watch-maintenance"])
        self.assertEqual(rc, EXIT_OK)
        self.assertFalse(armed_marker.exists())

    def test_cli_validation_and_install_cron_quoting(self) -> None:
        # Reject conflicting --tui and --check-only
        with self.assertRaises(SystemExit) as ctx:
            hoyo_nas_updater.main(["--tui", "--check-only", str(self.root)])
        self.assertEqual(ctx.exception.code, 2)

        # Reject invalid --regions
        with self.assertRaises(SystemExit) as ctx2:
            hoyo_nas_updater.main(["--cli", "--regions", "GLOBAL", str(self.root)])
        self.assertEqual(ctx2.exception.code, 2)

        # Verify install_cron.sh escapes spaces and '%' and rejects unknown flags
        script = Path(__file__).resolve().parent / "install_cron.sh"
        res = subprocess.run(
            ["bash", str(script), "--print", "rel dir/100%games"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn(r"100\%games", res.stdout)
        self.assertIn("--cli '/", res.stdout)

        bad = subprocess.run(
            ["bash", str(script), "--unknown-flag", "/tmp/x"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(bad.returncode, 0)

    def test_default_japanese_voice_pack_and_selected_voice_pack_downloads(self) -> None:
        fake_api = FakeApiClient(make_catalog(hsr_pre=None))
        zzz_dir = self.root / "ZenlessZoneZero Game"

        with patch("hoyo_nas_updater.HoyoApiClient", return_value=fake_api):
            # 1. Install without --audio defaults to Japanese ('ja-jp') ONLY
            rc1 = hoyo_nas_updater.main(
                [
                    str(self.root),
                    "--install",
                    "nap_global",
                    "--backend",
                    "sophon-downloader",
                    "--sophon-bin",
                    str(self.fake_sd),
                ]
            )
            self.assertEqual(rc1, EXIT_OK)
            self.assertTrue((zzz_dir / "updated_game_1.7.0.dat").is_file())
            self.assertTrue((zzz_dir / "updated_ja-jp_1.7.0.dat").is_file())
            self.assertFalse((zzz_dir / "updated_en-us_1.7.0.dat").exists())
            self.assertTrue((zzz_dir / "Audio_Japanese_pkg_version").is_file())

            # 2. Adding a selected voice pack ('en,kr') to an ALREADY installed up-to-date game
            #    downloads ONLY 'en-us' and 'ko-kr' without redownloading 'game' or 'ja-jp'!
            calls_before = self.log_file.read_text(encoding="utf-8").splitlines()
            rc2 = hoyo_nas_updater.main(
                [
                    str(self.root),
                    "--install",
                    "nap_global",
                    "--audio",
                    "en,kr",
                    "--backend",
                    "sophon-downloader",
                    "--sophon-bin",
                    str(self.fake_sd),
                ]
            )
            self.assertEqual(rc2, EXIT_OK)
            new_calls = self.log_file.read_text(encoding="utf-8").splitlines()[len(calls_before) :]
            self.assertEqual(len(new_calls), 2)
            self.assertTrue(any("full U5hbdsT9W7 en-us 1.7.0" in c for c in new_calls))
            self.assertTrue(any("full U5hbdsT9W7 ko-kr 1.7.0" in c for c in new_calls))
            self.assertFalse(any("full U5hbdsT9W7 game " in c for c in new_calls))
            self.assertFalse(any("full U5hbdsT9W7 ja-jp " in c for c in new_calls))

            installed = scan_installed_games(self.root, make_catalog())
            self.assertEqual(installed["nap_global"].audio_langs, ["en-us", "ja-jp", "ko-kr"])

            # 3. Fresh install of another game with explicit --audio en-us downloads ONLY en-us (not ja-jp)
            rc3 = hoyo_nas_updater.main(
                [
                    str(self.root),
                    "--install",
                    "hk4e_global",
                    "--audio",
                    "en-us",
                    "--backend",
                    "sophon-downloader",
                    "--sophon-bin",
                    str(self.fake_sd),
                ]
            )
            self.assertEqual(rc3, EXIT_OK)
            gi_dir = self.root / "Genshin Impact game"
            self.assertTrue((gi_dir / "updated_en-us_5.5.0.dat").is_file())
            self.assertFalse((gi_dir / "updated_ja-jp_5.5.0.dat").exists())

    def test_zzz_manifest_filter_bh3_asb_and_persistent_audio_record_files(self) -> None:
        cat = make_catalog(hsr_pre=None) + [
            RemoteGameCatalogEntry(
                region="OSREL",
                game_id="5TIVvvcwtM",
                biz="bh3_global",
                name="Honkai Impact 3rd",
                exe_file_name="BH3.exe",
                default_install_dir="Honkai Impact 3rd game",
                audio_pkg_scan_dir="",
                main_branch=BranchInfo(
                    branch="main",
                    package_id="pkg_bh3_main",
                    password="pwd",
                    tag="9.1.0",
                    diff_tags=[],
                ),
            ),
            RemoteGameCatalogEntry(
                region="OSREL",
                game_id="viiywh5G2H",
                biz="hyg_global",
                name="Petit Planet",
                exe_file_name="PetitPlanet.exe",
                default_install_dir="Petit Planet Game",
                audio_pkg_scan_dir="PetitPlanet_Data/Persistent/audio_lang",
                main_branch=BranchInfo(
                    branch="main",
                    package_id="pkg_hyg_main",
                    password="pwd",
                    tag="1.0.0",
                    diff_tags=[],
                ),
            ),
        ]
        # Give Genshin its real live getGameConfigs file path for audio_pkg_scan_dir
        cat[0].audio_pkg_scan_dir = "GenshinImpact_Data/Persistent/audio_lang_14"

        fake_api = FakeApiClient(cat)

        # Fix 1: ZZZ manifests filter out numeric ('10108') and quest audio ('ja-jp-10100') entries
        zzz_entry = next(c for c in cat if c.biz == "nap_global")
        assert zzz_entry.main_branch is not None
        zzz_manifests = fake_api.fetch_sophon_build("OSREL", zzz_entry.main_branch)
        zzz_cores, zzz_voices = classify_sophon_manifests(zzz_manifests, zzz_entry.biz)
        self.assertEqual(zzz_cores, ["game"])
        self.assertEqual(zzz_voices, ["ja-jp", "en-us", "zh-cn", "ko-kr"])

        # Fix 2: Honkai Impact 3rd (bh3_global) installs & updates 'game' + 'asb' with ZERO voice packs
        with patch("hoyo_nas_updater.HoyoApiClient", return_value=fake_api):
            rc_bh3 = hoyo_nas_updater.main(
                [
                    str(self.root),
                    "--install",
                    "bh3_global",
                    "--backend",
                    "sophon-downloader",
                    "--sophon-bin",
                    str(self.fake_sd),
                ]
            )
            self.assertEqual(rc_bh3, EXIT_OK)

        bh3_dir = self.root / "Honkai Impact 3rd game"
        self.assertTrue((bh3_dir / "updated_game_9.1.0.dat").is_file())
        self.assertTrue((bh3_dir / "updated_asb_9.1.0.dat").is_file())
        self.assertFalse((bh3_dir / "updated_ja-jp_9.1.0.dat").exists())
        self.assertFalse((bh3_dir / "Audio_Japanese_pkg_version").exists())

        installed_after_bh3 = scan_installed_games(self.root, cat)
        self.assertEqual(installed_after_bh3["bh3_global"].audio_langs, [])

        # Downgrade bh3 config.ini to 9.0.0 and verify auto-update updates both 'game' and 'asb'
        write_or_update_config_ini(bh3_dir, "9.0.0", "bh3_global")
        (bh3_dir / "BH3.exe").write_bytes(b"MZ")
        calls_before_bh3_upd = len(self.log_file.read_text(encoding="utf-8").splitlines())
        with patch("hoyo_nas_updater.HoyoApiClient", return_value=fake_api):
            rc_bh3_upd = hoyo_nas_updater.main(
                [
                    "--cli",
                    str(self.root),
                    "--games",
                    "bh3_global",
                    "--backend",
                    "sophon-downloader",
                    "--sophon-bin",
                    str(self.fake_sd),
                ]
            )
            self.assertEqual(rc_bh3_upd, EXIT_OK)
        bh3_upd_calls = self.log_file.read_text(encoding="utf-8").splitlines()[calls_before_bh3_upd:]
        self.assertTrue(any("full 5TIVvvcwtM game 9.1.0" in c for c in bh3_upd_calls))
        self.assertTrue(any("full 5TIVvvcwtM asb 9.1.0" in c for c in bh3_upd_calls))
        self.assertFalse(any("ja-jp" in c for c in bh3_upd_calls))

        # Fix 3: Pre-existing Windows game folder with ONLY Persistent/audio_lang_14 text file
        #        (no .hoyo_nas_meta.json, no root Audio_*_pkg_version) detects exact languages!
        gi_dir = self.root / "Genshin Impact game"
        (gi_dir / "GenshinImpact_Data/Persistent").mkdir(parents=True)
        (gi_dir / "GenshinImpact.exe").write_bytes(b"MZ")
        write_or_update_config_ini(gi_dir, "5.5.0", "hk4e_global")
        (gi_dir / "GenshinImpact_Data/Persistent/audio_lang_14").write_bytes(
            b"English(US)\r\nKorean\r\n"
        )

        # Also verify installing Petit Planet writes PetitPlanet_Data/Persistent/audio_lang
        with patch("hoyo_nas_updater.HoyoApiClient", return_value=fake_api):
            rc_hyg = hoyo_nas_updater.main(
                [
                    str(self.root),
                    "--install",
                    "hyg_global",
                    "--backend",
                    "sophon-downloader",
                    "--sophon-bin",
                    str(self.fake_sd),
                ]
            )
            self.assertEqual(rc_hyg, EXIT_OK)

        hyg_record = self.root / "Petit Planet Game/PetitPlanet_Data/Persistent/audio_lang"
        self.assertTrue(hyg_record.is_file())
        self.assertEqual(hyg_record.read_text(encoding="utf-8").strip(), "Japanese")

        detected = scan_installed_games(self.root, cat)
        self.assertEqual(detected["hk4e_global"].audio_langs, ["en-us", "ko-kr"])
        self.assertEqual(detected["hyg_global"].audio_langs, ["ja-jp"])

    def test_sophon_downloader_multipackage_preserves_all_hdiff_and_deletefiles(self) -> None:
        # Mock hpatchz that combines target + hdiff text into output path
        fake_hpatchz = Path(self.tmp.name) / "hpatchz_multi"
        fake_hpatchz.write_text(
            "#!/usr/bin/env python3\n"
            "from pathlib import Path\n"
            "import sys\n"
            "old = Path(sys.argv[2]).read_text(encoding='utf-8')\n"
            "diff = Path(sys.argv[3]).read_text(encoding='utf-8')\n"
            "Path(sys.argv[4]).write_text(f'{old}+{diff}', encoding='utf-8')\n",
            encoding="utf-8",
        )
        fake_hpatchz.chmod(fake_hpatchz.stat().st_mode | stat.S_IXUSR)

        # Mock Sophon.Downloader that OVERWRITES hdifffiles.txt and deletefiles.txt on each pkg
        multi_sd = Path(self.tmp.name) / "Sophon.Downloader.Multi"
        multi_sd.write_text(
            "#!/usr/bin/env python3\n"
            "from pathlib import Path\n"
            "import sys\n"
            "action, _gid, pkg = sys.argv[1], sys.argv[2], sys.argv[3]\n"
            "out_dir = Path(sys.argv[6] if action == 'update' else sys.argv[5])\n"
            "out_dir.mkdir(parents=True, exist_ok=True)\n"
            "if pkg == 'game':\n"
            "    (out_dir / 'core.bin.hdiff').write_text('CORE_PATCH', encoding='utf-8')\n"
            "    (out_dir / 'hdifffiles.txt').write_text('{\"remoteName\": \"core.bin\"}\\n', encoding='utf-8')\n"
            "    (out_dir / 'deletefiles.txt').write_text('old_core.bin\\n', encoding='utf-8')\n"
            "elif pkg == 'ja-jp':\n"
            "    (out_dir / 'voice_jp.pck.hdiff').write_text('JP_PATCH', encoding='utf-8')\n"
            "    (out_dir / 'hdifffiles.txt').write_text('{\"remoteName\": \"voice_jp.pck\"}\\n', encoding='utf-8')\n"
            "    (out_dir / 'deletefiles.txt').write_text('old_voice_jp.pck\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        multi_sd.chmod(multi_sd.stat().st_mode | stat.S_IXUSR)

        backend = SophonDownloaderBackend([str(multi_sd)], hpatchz_bin=str(fake_hpatchz))
        entry = make_catalog(genshin_live="5.5.0", genshin_pre="5.6.0")[0]
        assert entry.main_branch is not None and entry.pre_download_branch is not None

        # 1) Test update_live across ['game', 'ja-jp']
        live_dir = self.root / "MultiLiveGame"
        live_dir.mkdir(parents=True)
        (live_dir / "core.bin").write_text("CORE_V1", encoding="utf-8")
        (live_dir / "voice_jp.pck").write_text("JP_V1", encoding="utf-8")
        (live_dir / "old_core.bin").write_text("OBSOLETE_CORE", encoding="utf-8")
        (live_dir / "old_voice_jp.pck").write_text("OBSOLETE_JP", encoding="utf-8")

        backend.update_live(
            entry=entry,
            main_branch=entry.main_branch,
            from_version="5.4.0",
            audio_langs=["ja-jp"],
            game_dir=live_dir,
            cache_dir=self.root / "cache_live",
            log_cb=lambda _m: None,
        )
        self.assertEqual((live_dir / "core.bin").read_text(encoding="utf-8"), "CORE_V1+CORE_PATCH")
        self.assertEqual((live_dir / "voice_jp.pck").read_text(encoding="utf-8"), "JP_V1+JP_PATCH")
        self.assertFalse((live_dir / "old_core.bin").exists())
        self.assertFalse((live_dir / "old_voice_jp.pck").exists())

        # 2) Test predownload + extract_predownload across ['game', 'ja-jp']
        pre_game_dir = self.root / "MultiPreGame"
        pre_game_dir.mkdir(parents=True)
        (pre_game_dir / "core.bin").write_text("CORE_V2", encoding="utf-8")
        (pre_game_dir / "voice_jp.pck").write_text("JP_V2", encoding="utf-8")
        (pre_game_dir / "old_core.bin").write_text("OBSOLETE_CORE", encoding="utf-8")
        (pre_game_dir / "old_voice_jp.pck").write_text("OBSOLETE_JP", encoding="utf-8")
        pre_cache = self.root / "cache_pre"

        backend.predownload(
            entry=entry,
            pre_branch=entry.pre_download_branch,
            from_version="5.5.0",
            audio_langs=["ja-jp"],
            cache_dir=pre_cache,
            log_cb=lambda _m: None,
        )
        backend.extract_predownload(
            entry=entry,
            main_branch=entry.pre_download_branch,
            from_version="5.5.0",
            audio_langs=["ja-jp"],
            game_dir=pre_game_dir,
            cache_dir=pre_cache,
            log_cb=lambda _m: None,
        )
        self.assertEqual((pre_game_dir / "core.bin").read_text(encoding="utf-8"), "CORE_V2+CORE_PATCH")
        self.assertEqual((pre_game_dir / "voice_jp.pck").read_text(encoding="utf-8"), "JP_V2+JP_PATCH")
        self.assertFalse((pre_game_dir / "old_core.bin").exists())
        self.assertFalse((pre_game_dir / "old_voice_jp.pck").exists())

    def test_changed_exit_code_flag(self) -> None:
        # Invalid --changed-exit-code values exit via argparse SystemExit(2)
        for bad in ("1", "10", "126", "-1"):
            with self.assertRaises(SystemExit) as ctx:
                hoyo_nas_updater.main(["--cli", str(self.root), "--changed-exit-code", bad])
            self.assertEqual(ctx.exception.code, 2)

        fake_api = FakeApiClient(make_catalog(genshin_live="5.5.0", genshin_pre=None, hsr_pre=None))
        gi_dir = self._seed_game(
            "Genshin Impact game",
            "GenshinImpact.exe",
            "5.4.0",
            ["Audio_English(US)_pkg_version"],
        )
        with patch("hoyo_nas_updater.HoyoApiClient", return_value=fake_api):
            rc_changed = hoyo_nas_updater.main(
                [
                    "--cli",
                    str(self.root),
                    "--backend",
                    "sophon-downloader",
                    "--sophon-bin",
                    str(self.fake_sd),
                    "--changed-exit-code",
                    "20",
                ]
            )
            self.assertEqual(rc_changed, 20)
            self.assertEqual(parse_ini_simple(gi_dir / "config.ini")["general"]["game_version"], "5.5.0")

            # Subsequent run with all games up to date returns EXIT_OK (0)
            rc_noop = hoyo_nas_updater.main(
                [
                    "--cli",
                    str(self.root),
                    "--backend",
                    "sophon-downloader",
                    "--sophon-bin",
                    str(self.fake_sd),
                    "--changed-exit-code",
                    "20",
                ]
            )
            self.assertEqual(rc_noop, EXIT_OK)

    def test_incomplete_install_marker_progress_and_uninstall_cleanup(self) -> None:
        from hoyo_nas.scanner import find_incomplete_game_dirs, read_game_meta

        fake_api = FakeApiClient(make_catalog(genshin_live="5.5.0", genshin_pre=None, hsr_pre=None))
        logs: list[str] = []

        # Interrupted fresh install leaves incomplete metadata marker
        with (
            patch("hoyo_nas_updater.HoyoApiClient", return_value=fake_api),
            patch.object(
                self.fake_sd,
                "unlink",
                side_effect=AssertionError("should not unlink"),
            ) if False else patch("hoyo_nas.backends.run_streaming_command", side_effect=BackendError("interrupted")),
        ):
            rc_fail = hoyo_nas_updater.main(
                [
                    "--install",
                    "hk4e_global",
                    "--audio",
                    "ja-jp",
                    "--backend",
                    "sophon-downloader",
                    "--sophon-bin",
                    str(self.fake_sd),
                    str(self.root),
                ]
            )
        self.assertEqual(rc_fail, 1)
        inc_list = find_incomplete_game_dirs(self.root)
        self.assertEqual(len(inc_list), 1)
        self.assertEqual(inc_list[0][1]["biz"], "hk4e_global")
        self.assertEqual(inc_list[0][1]["install_status"], "incomplete")

        # --uninstall removes the incomplete folder cleanly
        with patch("hoyo_nas_updater.HoyoApiClient", return_value=fake_api):
            rc_un = hoyo_nas_updater.main(["--uninstall", "hk4e_global", "--yes", str(self.root)])
        self.assertEqual(rc_un, EXIT_OK)
        self.assertEqual(find_incomplete_game_dirs(self.root), [])

        # Complete install emits [PROGRESS] hoyo lines and sets install_status='installed'
        from io import StringIO
        from contextlib import redirect_stdout
        buf = StringIO()
        with patch("hoyo_nas_updater.HoyoApiClient", return_value=fake_api), redirect_stdout(buf):
            rc_ok = hoyo_nas_updater.main(
                [
                    "--install",
                    "hk4e_global",
                    "--audio",
                    "ja-jp",
                    "--backend",
                    "sophon-downloader",
                    "--sophon-bin",
                    str(self.fake_sd),
                    str(self.root),
                ]
            )
        self.assertEqual(rc_ok, EXIT_OK)
        out_text = buf.getvalue()
        self.assertIn("[PROGRESS] hoyo 1/2 pkg=game biz=hk4e_global", out_text)
        self.assertIn("[PROGRESS] hoyo 2/2 pkg=ja-jp biz=hk4e_global", out_text)
        meta = read_game_meta(self.root / "Genshin Impact game")
        self.assertEqual(meta.get("install_status"), "installed")
        self.assertEqual(find_incomplete_game_dirs(self.root), [])

    def test_api_gzip_concurrent_catalog_and_file_lock_security(self) -> None:
        import gzip
        import json
        import urllib.request
        from hoyo_nas.api import HoyoApiError
        from hoyo_nas.engine import FileLock

        # 1. HoyoApiClient._request_json handles gzip response payloads
        client = HoyoApiClient(retries=1)
        gz_body = gzip.compress(json.dumps({"retcode": 0, "data": {"ok": True}}).encode("utf-8"))

        class FakeGzResp:
            headers = {"Content-Encoding": "gzip"}

            def read(self) -> bytes:
                return gz_body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch.object(urllib.request, "urlopen", return_value=FakeGzResp()):
            res = client._request_json("https://example.invalid/test")
        self.assertEqual(res, {"ok": True})

        # 2. Concurrent fetch_catalog tolerates getGameConfigs failure cleanly
        def fake_req(url: str, method: str = "GET", body=None):
            if "getGameConfigs" in url:
                raise HoyoApiError("configs transient failure")
            if "getGames" in url:
                return {
                    "games": [
                        {
                            "id": "gopR6Cufr3",
                            "biz": "hk4e_global",
                            "display": {"name": "Genshin Impact"},
                        }
                    ]
                }
            if "getGameBranches" in url:
                return {
                    "game_branches": [
                        {
                            "game": {"id": "gopR6Cufr3"},
                            "main": {
                                "branch": "main",
                                "package_id": "pkg1",
                                "password": "pwd",
                                "tag": "5.5.0",
                            },
                        }
                    ]
                }
            return {}

        with patch.object(client, "_request_json", side_effect=fake_req):
            catalog = client.fetch_catalog(["OSREL"])
        self.assertEqual(len(catalog), 1)
        self.assertEqual(catalog[0].biz, "hk4e_global")
        self.assertEqual(catalog[0].main_branch.tag, "5.5.0")

        # 3. FileLock creates lockfile with mode 0600 and rejects symlinks via O_NOFOLLOW
        lock_root = self.root / "lock_target"
        lock_root.mkdir()
        lock = FileLock(lock_root)
        lock.lock_path = self.root / "hoyo.lock"
        with lock:
            self.assertEqual(stat.S_IMODE(lock.lock_path.stat().st_mode), 0o600)
        lock.lock_path.unlink(missing_ok=True)

        decoy = self.root / "decoy.txt"
        decoy.write_text("orig", encoding="utf-8")
        lock.lock_path.symlink_to(decoy)
        if hasattr(os, "O_NOFOLLOW"):
            with self.assertRaises(OSError):
                lock.__enter__()

    def test_batch_install_and_uninstall_games(self) -> None:
        cat = make_catalog()
        mock_backend = SophonDownloaderBackend([str(self.fake_sd)])
        with (
            patch.object(HoyoApiClient, "fetch_catalog", return_value=cat),
            patch.object(hoyo_nas_updater, "resolve_backend", return_value=mock_backend),
            patch.object(HoyoNasEngine, "_resolve_manifest_packages", return_value=(["game"], ["ja-jp", "en-us"])),
        ):
            rc_inst = hoyo_nas_updater.main(
                [str(self.root), "--install", "hk4e_global,nap_global,HK4E_GLOBAL", "--audio", "ja-jp"]
            )
            self.assertEqual(rc_inst, EXIT_OK)
            self.assertTrue((self.root / "Genshin Impact game").is_dir())
            self.assertTrue((self.root / "ZenlessZoneZero Game").is_dir())

            # Partial failure (unknown game ID) still uninstalls valid installed games and returns EXIT_ERROR
            rc_rm_partial = hoyo_nas_updater.main(
                [str(self.root), "--uninstall", "hk4e_global,nonexistent_global", "--yes"]
            )
            self.assertEqual(rc_rm_partial, EXIT_ERROR)
            self.assertFalse((self.root / "Genshin Impact game").exists())
            self.assertTrue((self.root / "ZenlessZoneZero Game").is_dir())

            rc_rm_ok = hoyo_nas_updater.main(
                [str(self.root), "--uninstall", "nap_global", "--yes"]
            )
            self.assertEqual(rc_rm_ok, EXIT_OK)
            self.assertFalse((self.root / "ZenlessZoneZero Game").exists())


if __name__ == "__main__":
    unittest.main()
