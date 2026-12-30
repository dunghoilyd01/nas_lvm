#!/usr/bin/env python3
"""Unit and lifecycle tests for manage_games.py."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clone_serving as cs
import manage_games as mg
import nas_common as nc
import refresh_clones as rc_mod
import update_all_games as uag


class _SilentLogger(nc.RunLogger):
    def __init__(self, tmp_dir: Path) -> None:
        super().__init__(tmp_dir, file_prefix="manage")
        self.lines: list[str] = []

    def log(self, message: str) -> None:
        self.lines.append(str(message))


class TestManageGames(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self.logger = _SilentLogger(self.tmp_path / "logs")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_interactive_menu_mounts_installs_steam_and_hoyo_then_unmounts(self) -> None:
        mnt = self.tmp_path / "mnt"
        (mnt / "SteamLibrary" / "steamapps").mkdir(parents=True)
        (mnt / "hoyo").mkdir(parents=True)

        cfg = uag.OrchestratorConfig(mount_dir=mnt, log_dir=self.tmp_path / "logs")
        events: list[str] = []

        class FakeMount:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self) -> Path:
                events.append("mount")
                return mnt

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                events.append(f"unmount:{exc_type is None}")

        ran_cmds: list[list[str]] = []

        def fake_interactive(cmd: list[str], run_as_user: str, extra_env=None) -> int:
            ran_cmds.append(list(cmd))
            events.append(f"run:{Path(cmd[1]).name}")
            return 0

        inputs = iter(["1", "1", "730", "", "n", "0", "2", "1", "0", "0"])
        args = mg.build_arg_parser().parse_args(["--no-refresh-clones"])
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 47.5, 38.2)

        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(cs, "verify_master_quiescent", side_effect=lambda _c: events.append("quiescent")),
            patch.object(mg, "run_user_interactive", side_effect=fake_interactive),
            patch("builtins.input", side_effect=lambda _p="": next(inputs)),
        ):
            rc = mg.run_manager(cfg, args, self.logger)

        self.assertEqual(rc, 0)
        self.assertEqual(
            events,
            [
                "mount",
                "run:update_steam_library.py",
                "run:hoyo_nas_updater.py",
                "unmount:True",
                "quiescent",
            ],
        )
        self.assertIn("--install", ran_cmds[0])
        self.assertIn("730", ran_cmds[0])
        self.assertIn("--tui", ran_cmds[1])

    def test_ctrl_c_still_unmounts_safely_and_verifies_quiescent(self) -> None:
        mnt = self.tmp_path / "mnt_interrupt"
        (mnt / "SteamLibrary").mkdir(parents=True)
        cfg = uag.OrchestratorConfig(mount_dir=mnt, log_dir=self.tmp_path / "logs")
        events: list[str] = []

        class FakeMount:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self) -> Path:
                events.append("mount")
                return mnt

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                events.append(f"unmount:{exc_type.__name__ if exc_type else 'clean'}")

        args = mg.build_arg_parser().parse_args(["--install-steam", "730"])
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 47.5, 38.2)

        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(cs, "verify_master_quiescent", side_effect=lambda _c: events.append("quiescent")),
            patch.object(mg, "run_user_interactive", side_effect=KeyboardInterrupt),
        ):
            rc = mg.run_manager(cfg, args, self.logger)

        self.assertEqual(rc, 130)
        self.assertEqual(events, ["mount", "unmount:KeyboardInterrupt", "quiescent"])

    def test_aborts_before_mount_when_tiny10_running(self) -> None:
        cfg = uag.OrchestratorConfig(log_dir=self.tmp_path / "logs")
        args = mg.build_arg_parser().parse_args([])
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 47.5, 38.2)

        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="RUNNING"),
            patch.object(uag, "MasterVolumeMount") as mock_mount,
        ):
            rc = mg.run_manager(cfg, args, self.logger)

        self.assertEqual(rc, 1)
        mock_mount.assert_not_called()

    def test_non_interactive_hoyo_install_with_clone_refresh(self) -> None:
        mnt = self.tmp_path / "mnt_hoyo"
        (mnt / "hoyo").mkdir(parents=True)
        cfg = uag.OrchestratorConfig(mount_dir=mnt, log_dir=self.tmp_path / "logs")
        events: list[str] = []

        class FakeMount:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self) -> Path:
                events.append("mount")
                return mnt

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                events.append("unmount")

        args = mg.build_arg_parser().parse_args(
            ["--install-hoyo", "nap_global", "--audio", "en-us,ja-jp", "--refresh-clones"]
        )
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 47.5, 38.2)
        captured_cmds: list[list[str]] = []

        def fake_interactive(cmd: list[str], run_as_user: str, extra_env=None) -> int:
            captured_cmds.append(list(cmd))
            events.append("install_hoyo")
            return 0

        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(cs, "verify_master_quiescent", side_effect=lambda _c: events.append("quiescent")),
            patch.object(
                rc_mod,
                "refresh_all_clones",
                side_effect=lambda _c, _l: (events.append("refresh_clones"), [nc.StepResult("lv_game_pc1", "OK", "ok")])[1],
            ),
            patch.object(mg, "run_user_interactive", side_effect=fake_interactive),
        ):
            rc = mg.run_manager(cfg, args, self.logger)

        self.assertEqual(rc, 0)
        self.assertEqual(events, ["mount", "install_hoyo", "unmount", "quiescent", "refresh_clones"])
        self.assertIn("--install", captured_cmds[0])
        self.assertIn("nap_global", captured_cmds[0])
        self.assertIn("--audio", captured_cmds[0])
        self.assertIn("en-us,ja-jp", captured_cmds[0])

        # Failed install must NOT trigger clone refresh even with --refresh-clones
        events.clear()
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(cs, "verify_master_quiescent", side_effect=lambda _c: events.append("quiescent")),
            patch.object(
                rc_mod,
                "refresh_all_clones",
                side_effect=lambda _c, _l: (events.append("refresh_clones"), [])[1],
            ),
            patch.object(mg, "run_user_interactive", return_value=2),
        ):
            rc_fail = mg.run_manager(cfg, args, self.logger)

        self.assertEqual(rc_fail, 2)
        self.assertEqual(events, ["mount", "unmount", "quiescent"])

    def test_fetch_hoyo_catalog_summary_passes_region_list_not_char_sequence(self) -> None:
        from hoyo_nas.api import HoyoApiClient

        responses = {
            "getGames": {
                "games": [
                    {"id": "U5hbdsT9W7", "biz": "nap_global", "display": {"name": "Zenless Zone Zero"}}
                ]
            },
            "getGameBranches": {
                "game_branches": [
                    {
                        "game": {"id": "U5hbdsT9W7", "biz": "nap_global"},
                        "main": {
                            "package_id": "pkg1",
                            "branch": "main",
                            "password": "pw1",
                            "tag": "1.7.0",
                            "diff_tags": ["1.6.0"],
                        },
                    }
                ]
            },
            "getGameConfigs": {
                "launch_configs": [
                    {
                        "game": {"id": "U5hbdsT9W7"},
                        "exe_file_name": "ZenlessZoneZero.exe",
                        "installation_dir": "ZenlessZoneZero Game",
                    }
                ]
            },
        }

        def fake_request_json(_self, url: str, method: str = "GET", body=None):
            for key, val in responses.items():
                if key in url:
                    return val
            return {}

        with patch.object(HoyoApiClient, "_request_json", fake_request_json):
            summary = mg.fetch_hoyo_catalog_summary(("OSREL",))

        self.assertEqual(summary, [("nap_global", "Zenless Zone Zero", "1.7.0")])

    def test_ensure_user_writable_dir_chowns_created_dirs_when_root(self) -> None:
        target = self.tmp_path / "new_mnt" / "hoyo"
        chowned: list[tuple[Path, int, int]] = []
        fake_pw = type("FakePw", (), {"pw_uid": 1000, "pw_gid": 1000})()

        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(mg.pwd, "getpwnam", return_value=fake_pw),
            patch.object(mg.os, "chown", side_effect=lambda p, u, g: chowned.append((Path(p), u, g))),
        ):
            mg.ensure_user_writable_dir(target, "nasuser")

        self.assertTrue(target.is_dir())
        self.assertEqual(
            chowned,
            [
                (self.tmp_path / "new_mnt", 1000, 1000),
                (target, 1000, 1000),
            ],
        )

    def test_aborts_cleanly_without_traceback_when_master_lv_open(self) -> None:
        cfg = uag.OrchestratorConfig(log_dir=self.tmp_path / "logs")
        args = mg.build_arg_parser().parse_args([])
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 48.94, 26.12)

        class FailingOpenMount:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self) -> Path:
                raise nc.SafetyAbortError(
                    "Master LV vg_raid0/lv_game_master is currently open (attr=Vwi-aotz--). "
                    "Detected holder(s): dm-holder: vg_raid0-lv_game_masterp1 (/dev/dm-10)."
                )

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                pass

        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "MasterVolumeMount", FailingOpenMount),
            patch.object(cs, "verify_master_quiescent") as mock_quiescent,
        ):
            rc = mg.run_manager(cfg, args, self.logger)

        self.assertEqual(rc, 1)
        mock_quiescent.assert_not_called()
        self.assertTrue(
            any("[ABORT] Master LV vg_raid0/lv_game_master is currently open" in ln for ln in self.logger.lines)
        )

    def test_quiesces_master_iscsi_around_mount_and_defers_save_for_clones(self) -> None:
        mnt = self.tmp_path / "mnt_hoyo_iscsi"
        (mnt / "hoyo").mkdir(parents=True)
        cfg = uag.OrchestratorConfig(mount_dir=mnt, log_dir=self.tmp_path / "logs")
        events: list[str] = []

        class FakeMasterIscsi:
            def __init__(self, _cfg, _logger) -> None:
                self.has_detached = False

            def __enter__(self):
                self.has_detached = True
                events.append("iscsi_detach")
                return self

            def mark_lio_save_needed(self) -> None:
                events.append("mark_lio_save_needed")

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                events.append("iscsi_restore")

        class FakeMount:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self) -> Path:
                events.append("mount")
                return mnt

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                events.append("unmount")

        args = mg.build_arg_parser().parse_args(
            ["--install-hoyo", "nap_global", "--refresh-clones"]
        )
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 48.94, 26.12)

        def fake_refresh(_c, _l, defer_lio_save: bool = False):
            events.append(f"refresh_clones:defer={defer_lio_save}")
            return [nc.StepResult("lv_game_pc1", "OK", "ok")]

        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(cs, "MasterIscsiQuiesce", FakeMasterIscsi),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(cs, "verify_master_quiescent", side_effect=lambda _c: events.append("quiescent")),
            patch.object(rc_mod, "refresh_all_clones", side_effect=fake_refresh),
            patch.object(mg, "run_user_interactive", side_effect=lambda *a, **kw: (events.append("install_hoyo"), 0)[1]),
        ):
            rc = mg.run_manager(cfg, args, self.logger)

        self.assertEqual(rc, 0)
        self.assertEqual(
            events,
            [
                "iscsi_detach",
                "mount",
                "install_hoyo",
                "unmount",
                "quiescent",
                "refresh_clones:defer=True",
                "mark_lio_save_needed",
                "iscsi_restore",
            ],
        )

    def test_print_installed_steam_games_displays_dlcs_and_accepts_csv_install_steam(self) -> None:
        mnt = self.tmp_path / "mnt_dlc"
        steamapps = mnt / "SteamLibrary" / "steamapps"
        steamapps.mkdir(parents=True)
        (steamapps / "appmanifest_570.acf").write_text(
            '"AppState"\n{\n\t"appid"\t\t"570"\n\t"name"\t\t"Dota 2"\n'
            '\t"installdir"\t\t"dota 2 beta"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"27217480"\n'
            '\t"InstalledDepots"\n\t{\n\t\t"401535"\n\t\t{\n\t\t\t"manifest"\t\t"9001"\n\t\t\t"dlcappid"\t\t"476580"\n\t\t}\n\t}\n'
            '\t"UserConfig"\n\t{\n\t\t"optionaldlc"\t\t"476580"\n\t}\n'
            '\t"MountedConfig"\n\t{\n\t\t"optionaldlc"\t\t"476580"\n\t}\n}\n',
            encoding="utf-8",
        )

        buf = io.StringIO()
        with redirect_stdout(buf):
            mg.print_installed_steam_games(mnt / "SteamLibrary")
        output = buf.getvalue()
        self.assertIn("Dota 2 (branch=public, build=27217480, dlcs=476580)", output)

        cfg = uag.OrchestratorConfig(mount_dir=mnt, log_dir=self.tmp_path / "logs")
        args = mg.build_arg_parser().parse_args(
            ["--install-steam", "570, 476580", "--no-refresh-clones"]
        )
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 48.0, 25.0)
        captured: list[list[str]] = []

        class FakeMount:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self) -> Path:
                return mnt

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                pass

        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(cs, "verify_master_quiescent"),
            patch.object(
                mg,
                "run_user_interactive",
                side_effect=lambda cmd, **_kw: (captured.append(list(cmd)), 0)[1],
            ),
        ):
            rc = mg.run_manager(cfg, args, self.logger)

        self.assertEqual(rc, 0)
        self.assertEqual(len(captured), 1)
        idx = captured[0].index("--install")
        self.assertEqual(captured[0][idx + 1], "570,476580")

    def test_non_interactive_uninstall_steam_and_hoyo_and_thinpool_bypass(self) -> None:
        mnt = self.tmp_path / "mnt_uninst"
        (mnt / "SteamLibrary" / "steamapps").mkdir(parents=True)
        (mnt / "hoyo").mkdir(parents=True)
        cfg = uag.OrchestratorConfig(mount_dir=mnt, log_dir=self.tmp_path / "logs")

        class FakeMount:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self) -> Path:
                return mnt

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                pass

        # High thinpool (97% >= 95%) must abort install, but warn & proceed for uninstall
        full_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 97.0, 40.0)
        captured: list[list[str]] = []

        args_inst = mg.build_arg_parser().parse_args(["--install-steam", "730", "--no-refresh-clones"])
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=full_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "MasterVolumeMount", FakeMount),
        ):
            rc_inst = mg.run_manager(cfg, args_inst, self.logger)
        self.assertEqual(rc_inst, 1)

        refreshed: list[bool] = []
        args_uninst_steam = mg.build_arg_parser().parse_args(
            ["--uninstall-steam", "730", "--refresh-clones"]
        )
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=full_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(cs, "verify_master_quiescent"),
            patch.object(
                rc_mod,
                "refresh_all_clones",
                side_effect=lambda _c, _l: (refreshed.append(True), [nc.StepResult("lv_game_pc1", "OK", "ok")])[1],
            ),
            patch.object(
                mg,
                "run_user_interactive",
                side_effect=lambda cmd, **_kw: (captured.append(list(cmd)), 0)[1],
            ),
        ):
            rc_uninst = mg.run_manager(cfg, args_uninst_steam, self.logger)
        self.assertEqual(rc_uninst, 0)
        self.assertEqual(refreshed, [True])
        self.assertIn("--uninstall", captured[0])
        self.assertIn("730", captured[0])

        # HoYo uninstall passes --uninstall <biz> --yes --regions ...
        captured.clear()
        args_uninst_hoyo = mg.build_arg_parser().parse_args(
            ["--uninstall-hoyo", "nap_global", "--hoyo-regions", "OSREL,CNREL", "--no-refresh-clones"]
        )
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=full_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(cs, "verify_master_quiescent"),
            patch.object(
                mg,
                "run_user_interactive",
                side_effect=lambda cmd, **_kw: (captured.append(list(cmd)), 0)[1],
            ),
        ):
            rc_hoyo = mg.run_manager(cfg, args_uninst_hoyo, self.logger)
        self.assertEqual(rc_hoyo, 0)
        self.assertIn("--uninstall", captured[0])
        self.assertIn("nap_global", captured[0])
        self.assertIn("--yes", captured[0])
        self.assertIn("--regions", captured[0])
        self.assertIn("OSREL,CNREL", captured[0])

        # Reject uninstalling 228980
        args_redist = mg.build_arg_parser().parse_args(["--uninstall-steam", "228980"])
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=full_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
        ):
            self.assertEqual(mg.run_manager(cfg, args_redist, self.logger), 1)

    def test_steam_menu_f2p_browse_and_free_dlcs(self) -> None:
        mnt = self.tmp_path / "mnt_f2p_dlc"
        steamapps = mnt / "SteamLibrary" / "steamapps"
        steamapps.mkdir(parents=True)
        (steamapps / "appmanifest_570.acf").write_text(
            '"AppState"\n{\n\t"appid"\t\t"570"\n\t"name"\t\t"Dota 2"\n'
            '\t"installdir"\t\t"dota 2 beta"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"200"\n}\n',
            encoding="utf-8",
        )
        cfg = uag.OrchestratorConfig(mount_dir=mnt, log_dir=self.tmp_path / "logs")
        ran_cmds: list[list[str]] = []

        def fake_browse(**kwargs):
            if kwargs.get("start", 0) == 0:
                return {
                    "items": [{"appid": "730", "name": "Counter-Strike 2", "price": "Free", "review_summary": "Very Positive (88%)"}],
                    "total_count": 30,
                    "has_more": True,
                }
            return {
                "items": [{"appid": "230410", "name": "Warframe", "price": "Free", "review_summary": "Very Positive (87%)"}],
                "total_count": 30,
                "has_more": False,
            }

        def fake_dlcs(appid: str, **_kwargs):
            return {
                "appid": appid,
                "game_name": f"Game {appid}",
                "total_dlc_count": 1,
                "dlcs": [
                    {
                        "appid": "476580",
                        "name": "Free Vulkan DLC",
                        "price": "Free",
                        "installed": False,
                        "is_optional_dlc": True,
                        "has_windows_depot": True,
                        "windows_supported": True,
                    }
                ],
                "warnings": [],
            }

        inputs = iter([
            "5", "", "n", "1", "public", "n",          # Option 5: page 2 -> Warframe 230410 -> install
            "6", "1", "1", "n",                       # Option 6: installed Dota 2 (#1) -> DLC 476580 only (no branch prompt)
            "6", "945360", "all", "public", "y",      # Option 6: non-installed parent -> 945360,476580 + validate
            "0",
        ])

        branch_calls: list[str] = []
        orig_select_branch = mg.select_steam_branch_interactive

        def spy_select_branch(appid: str, **kwargs):
            branch_calls.append(appid)
            return orig_select_branch(appid, **kwargs)

        with (
            patch.object(mg.steam_store, "browse_steam_games", side_effect=fake_browse),
            patch.object(mg.steam_store, "fetch_steam_game_dlcs", side_effect=fake_dlcs),
            patch.object(mg, "select_steam_branch_interactive", side_effect=spy_select_branch),
            patch.object(
                mg,
                "run_user_interactive",
                side_effect=lambda cmd, **_kw: (ran_cmds.append(list(cmd)), 0)[1],
            ),
            patch("builtins.input", side_effect=lambda _p="": next(inputs)),
            redirect_stdout(io.StringIO()),
        ):
            changed = mg.steam_menu(cfg, mnt)

        self.assertTrue(changed)
        self.assertEqual(len(ran_cmds), 3)
        self.assertEqual(ran_cmds[0][ran_cmds[0].index("--install") + 1], "230410")
        self.assertEqual(ran_cmds[1][ran_cmds[1].index("--install") + 1], "476580")
        self.assertEqual(ran_cmds[2][ran_cmds[2].index("--install") + 1], "945360,476580")
        self.assertIn("--validate", ran_cmds[2])
        # L-3: installed parent skips branch prompt; missing parent queries parent AppID only (not CSV)
        self.assertEqual(branch_calls, ["230410", "945360"])

    def test_steam_menu_switch_branch_and_validate_preserves_branch(self) -> None:
        mnt = self.tmp_path / "mnt_branch"
        steamapps = mnt / "SteamLibrary" / "steamapps"
        steamapps.mkdir(parents=True)
        (steamapps / "appmanifest_440.acf").write_text(
            '"AppState"\n{\n\t"appid"\t\t"440"\n\t"name"\t\t"Team Fortress 2"\n'
            '\t"installdir"\t\t"Team Fortress 2"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"300"\n'
            '\t"UserConfig"\n\t{\n\t\t"BetaKey"\t\t"prerelease"\n\t}\n}\n',
            encoding="utf-8",
        )
        cfg = uag.OrchestratorConfig(mount_dir=mnt, log_dir=self.tmp_path / "logs")
        ran_calls: list[tuple[list[str], dict | None]] = []

        fake_branches = {
            "appid": "440",
            "resolved_appid": "440",
            "game_name": "Team Fortress 2",
            "source": "webapi",
            "warnings": [],
            "branches": [
                {
                    "name": "public",
                    "buildid": "290",
                    "description": "",
                    "updated_utc": "2026-12-01 00:00 UTC",
                    "pwdrequired": False,
                },
                {
                    "name": "prerelease",
                    "buildid": "300",
                    "description": "Prerelease testing",
                    "updated_utc": "2026-12-05 00:00 UTC",
                    "pwdrequired": False,
                },
                {
                    "name": "secret_beta",
                    "buildid": "310",
                    "description": "Private build",
                    "updated_utc": "2026-12-09 00:00 UTC",
                    "pwdrequired": True,
                },
            ],
        }

        inputs = iter([
            "4", "440",                         # Option 4: validate keeps existing prerelease branch
            "7", "1", "3", "betasecret", "y",   # Option 7: pick game #1 -> branch #3 -> password -> validate
            "0",
        ])

        def fake_interactive(cmd: list[str], run_as_user: str, extra_env=None) -> int:
            ran_calls.append((list(cmd), dict(extra_env) if extra_env else None))
            return 0

        with (
            patch.object(mg.steam_store, "fetch_steam_game_branches", return_value=fake_branches),
            patch.object(mg, "run_user_interactive", side_effect=fake_interactive),
            patch("builtins.input", side_effect=lambda _p="": next(inputs)),
            redirect_stdout(io.StringIO()),
        ):
            changed = mg.steam_menu(cfg, mnt)

        self.assertTrue(changed)
        self.assertEqual(len(ran_calls), 2)
        cmd_val, env_val = ran_calls[0]
        self.assertEqual(cmd_val[cmd_val.index("--branch") + 1], "prerelease")
        self.assertIn("--validate", cmd_val)
        self.assertIsNone(env_val)

        cmd_sw, env_sw = ran_calls[1]
        self.assertEqual(cmd_sw[cmd_sw.index("--install") + 1], "440")
        self.assertEqual(cmd_sw[cmd_sw.index("--branch") + 1], "secret_beta")
        self.assertIn("--validate", cmd_sw)
        self.assertEqual(env_sw, {"STEAM_BETA_PASSWORD": "betasecret"})

    def test_cli_branch_explicit_flag_and_list_steam_branches(self) -> None:
        mnt = self.tmp_path / "mnt_cli_branch"
        (mnt / "SteamLibrary" / "steamapps").mkdir(parents=True)
        cfg = uag.OrchestratorConfig(mount_dir=mnt, log_dir=self.tmp_path / "logs")
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 40.0, 20.0)
        captured: list[tuple[list[str], dict | None]] = []

        class FakeMount:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self) -> Path:
                return mnt

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                pass

        def fake_interactive(cmd: list[str], run_as_user: str, extra_env=None) -> int:
            captured.append((list(cmd), dict(extra_env) if extra_env else None))
            return 0

        # 1) Omitting --branch omits --branch to update_steam_library.py (preserves installed parent branch)
        args_no_branch = mg.build_arg_parser().parse_args(["--install-steam", "476580", "--no-refresh-clones"])
        # 2) Passing --branch public explicitly forwards --branch public
        args_pub_branch = mg.build_arg_parser().parse_args(
            ["--install-steam", "730", "--branch", "public", "--no-refresh-clones"]
        )

        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(cs, "verify_master_quiescent"),
            patch.object(mg, "run_user_interactive", side_effect=fake_interactive),
        ):
            self.assertEqual(mg.run_manager(cfg, args_no_branch, self.logger), 0)
            self.assertEqual(mg.run_manager(cfg, args_pub_branch, self.logger), 0)

        self.assertNotIn("--branch", captured[0][0])
        self.assertIn("--branch", captured[1][0])
        self.assertEqual(captured[1][0][captured[1][0].index("--branch") + 1], "public")

        # 3) --list-steam-branches works without locking/mounting
        fake_branches = {
            "appid": "730",
            "resolved_appid": "730",
            "game_name": "Counter-Strike 2",
            "source": "webapi",
            "warnings": [],
            "branches": [
                {"name": "public", "buildid": "777", "description": "", "updated_utc": "", "pwdrequired": False}
            ],
        }
        buf = io.StringIO()
        with (
            patch.object(mg.steam_store, "fetch_steam_game_branches", return_value=fake_branches),
            redirect_stdout(buf),
        ):
            rc = mg.main(["--list-steam-branches", "730"])
        self.assertEqual(rc, 0)
        self.assertIn("Counter-Strike 2", buf.getvalue())
        self.assertIn("777", buf.getvalue())

    def test_language_forwarding_and_sigterm_writes_cancelled_progress(self) -> None:
        mnt = self.tmp_path / "mnt_lang_cancel"
        (mnt / "SteamLibrary" / "steamapps").mkdir(parents=True)
        lock_path = self.tmp_path / "mgr.lock"
        cfg = uag.OrchestratorConfig(
            mount_dir=mnt,
            log_dir=self.tmp_path / "logs",
            lock_file=lock_path,
        )
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 40.0, 20.0)
        captured_cmds: list[list[str]] = []

        class FakeMount:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self) -> Path:
                return mnt

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                pass

        def ok_interactive(cmd: list[str], run_as_user: str, extra_env=None) -> int:
            captured_cmds.append(list(cmd))
            return 0

        args_lang = mg.build_arg_parser().parse_args(
            ["--install-steam", "4125930", "--language", "japanese", "--no-refresh-clones"]
        )
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(cs, "verify_master_quiescent"),
            patch.object(mg, "run_user_interactive", side_effect=ok_interactive),
        ):
            rc = mg.run_manager(cfg, args_lang, self.logger)
        self.assertEqual(rc, 0)
        self.assertIn("--language", captured_cmds[0])
        self.assertEqual(captured_cmds[0][captured_cmds[0].index("--language") + 1], "japanese")
        prog_done = nc.read_progress_file(nc.progress_file_for_lock(lock_path))
        assert prog_done is not None
        self.assertEqual(prog_done["state"], "completed")

        # Simulated SIGTERM (SystemExit(143)) writes state='cancelled' cleanly
        def cancelled_interactive(_cmd: list[str], run_as_user: str, extra_env=None) -> int:
            raise SystemExit(143)

        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(cs, "verify_master_quiescent"),
            patch.object(mg, "run_user_interactive", side_effect=cancelled_interactive),
        ):
            with self.assertRaises(SystemExit) as ctx:
                mg.run_manager(cfg, args_lang, self.logger)
        self.assertEqual(ctx.exception.code, 143)
        prog_cancel = nc.read_progress_file(nc.progress_file_for_lock(lock_path))
        assert prog_cancel is not None
        self.assertEqual(prog_cancel["state"], "cancelled")

    def test_steam_menu_update_all_forwards_download_staging(self) -> None:
        mnt = self.tmp_path / "mnt_staging_opt2"
        (mnt / "SteamLibrary" / "steamapps").mkdir(parents=True)
        cfg = uag.OrchestratorConfig(mount_dir=mnt, log_dir=self.tmp_path / "logs")
        ran_calls: list[tuple[list[str], dict | None]] = []

        def fake_interactive(cmd: list[str], run_as_user: str, extra_env=None) -> int:
            ran_calls.append((list(cmd), dict(extra_env) if extra_env else None))
            return 0

        inputs = iter(["2", "0"])
        with (
            patch.object(nc, "resolve_env_value", return_value="/var/cache/steam-staging"),
            patch.object(mg, "run_user_interactive", side_effect=fake_interactive),
            patch("builtins.input", side_effect=lambda _p="": next(inputs)),
            redirect_stdout(io.StringIO()),
        ):
            changed = mg.steam_menu(cfg, mnt)

        self.assertTrue(changed)
        self.assertEqual(len(ran_calls), 1)
        self.assertEqual(
            ran_calls[0][1],
            {"STEAM_DOWNLOAD_STAGING": "/var/cache/steam-staging"},
        )

    def test_beta_password_file_consumed_and_unlinked_and_maintenance_guard_aborts(self) -> None:
        import maintenance_mount as mm

        pw_file = self.tmp_path / "beta.secret"
        pw_file.write_text("betasecret123\n", encoding="utf-8")

        # Symlink target must be rejected cleanly by _consume_beta_password_file while still unlinking link
        symlink_pw = self.tmp_path / "sym.secret"
        symlink_pw.symlink_to(pw_file)
        self.assertIsNone(mg._consume_beta_password_file(str(symlink_pw)))
        self.assertFalse(symlink_pw.exists())
        self.assertTrue(pw_file.exists())

        cfg = uag.OrchestratorConfig(
            vg="vg_raid0",
            master_lv="lv_game_master",
            mount_dir=self.tmp_path / "mnt",
            log_dir=self.tmp_path / "logs",
            lock_file=self.tmp_path / "mgr.lock",
        )
        args = mg.build_arg_parser().parse_args(
            [
                "--install-steam",
                "570",
                "--branch",
                "beta",
                "--beta-password-file",
                str(pw_file),
            ]
        )

        # Even on early abort (maintenance mount guard), the secret file is read & immediately unlinked.
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(mm, "is_managed", return_value=True),
            patch.object(uag, "MasterVolumeMount") as mock_mount,
        ):
            rc = mg.run_manager(cfg, args, self.logger)
        self.assertEqual(rc, 1)
        self.assertFalse(pw_file.exists())
        mock_mount.assert_not_called()
        self.assertTrue(any("maintenance-mounted" in line for line in self.logger.lines))

        # On healthy install run, password from --beta-password-file flows to STEAM_BETA_PASSWORD env
        pw_file2 = self.tmp_path / "beta2.secret"
        pw_file2.write_text("betasecret123\r\n", encoding="utf-8")
        args2 = mg.build_arg_parser().parse_args(
            [
                "--install-steam",
                "570",
                "--branch",
                "beta",
                "--beta-password-file",
                str(pw_file2),
                "--no-refresh-clones",
            ]
        )
        captured: list[tuple[list[str], dict | None]] = []

        class FakeMount:
            def __init__(self, cfg_arg, logger_arg) -> None:
                self.skip_fstrim_reason = None

            def __enter__(self) -> Path:
                m = cfg.mount_dir
                (m / "SteamLibrary" / "steamapps").mkdir(parents=True, exist_ok=True)
                return m

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                return None

        def fake_interactive(cmd: list[str], run_as_user: str, extra_env=None) -> int:
            captured.append((list(cmd), dict(extra_env) if extra_env else None))
            return 0

        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 30.0, 20.0)
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(mm, "is_managed", return_value=False),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(cs, "verify_master_quiescent"),
            patch.object(mg, "run_user_interactive", side_effect=fake_interactive),
        ):
            rc2 = mg.run_manager(cfg, args2, self.logger)
        self.assertEqual(rc2, 0)
        self.assertFalse(pw_file2.exists())
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][1]["STEAM_BETA_PASSWORD"], "betasecret123")


class TestSteamLanguageSelection(unittest.TestCase):
    INFO = {
        "appid": "4125930",
        "resolved_appid": "4125930",
        "game_name": "Punishing: Gray Raven",
        "requires_language": True,
        "languages": ["english", "japanese"],
        "language_depots": [
            {"language": "english", "depot": "4125931", "size": 1},
            {"language": "japanese", "depot": "4125934", "size": 2},
        ],
    }

    def _select(self, answer: str, info: dict | None = None) -> str:
        with (
            patch.object(mg, "fetch_steam_branches_best_effort", return_value=info or self.INFO),
            patch.object(mg, "prompt_input", return_value=answer),
            redirect_stdout(io.StringIO()),
        ):
            return mg.select_steam_language_interactive("4125930")

    def test_select_by_number_language_name_depot_and_auto(self) -> None:
        self.assertEqual(self._select("2"), "japanese")
        self.assertEqual(self._select("japanese"), "japanese")
        self.assertEqual(self._select("4125931"), "english")
        self.assertEqual(self._select(""), "english")
        self.assertEqual(self._select("auto"), "")

    def test_non_language_gated_game_skips_prompt(self) -> None:
        info = dict(self.INFO)
        info["requires_language"] = False
        info["languages"] = ["english"]
        info["language_depots"] = []
        with patch.object(mg, "fetch_steam_branches_best_effort", return_value=info) as fetch:
            with patch.object(mg, "prompt_input") as prompt:
                self.assertEqual(mg.select_steam_language_interactive("4125930"), "")
                prompt.assert_not_called()

    def test_single_language_is_returned_without_prompt(self) -> None:
        info = dict(self.INFO)
        info["languages"] = ["japanese"]
        info["language_depots"] = [{"language": "japanese", "depot": "4125934", "size": 2}]
        with (
            patch.object(mg, "fetch_steam_branches_best_effort", return_value=info),
            patch.object(mg, "prompt_input") as prompt,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(mg.select_steam_language_interactive("4125930"), "japanese")
            prompt.assert_not_called()


class TestBatchManageGames(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.logger = nc.RunLogger(self.tmp_path / "logs")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_combined_batch_runs_uninstalls_then_installs_in_one_mount(self) -> None:
        mnt = self.tmp_path / "mnt"
        mnt.mkdir()
        cfg = uag.OrchestratorConfig(mount_dir=mnt, log_dir=self.tmp_path / "logs")
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 40.0, 20.0)
        events: list[str] = []

        class FakeMount:
            def __init__(self, _c, _l):
                pass

            def __enter__(self):
                events.append("mount")
                return mnt

            def __exit__(self, *_a):
                events.append("unmount")

        class FakeIscsi:
            has_detached = False

            def __init__(self, _c, _l):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return None

            def mark_lio_save_needed(self):
                return None

        args = mg.build_arg_parser().parse_args(
            [
                "--uninstall-steam", "570,730,570",
                "--uninstall-hoyo", "nap_global,hkrpg_global,NAP_GLOBAL",
                "--install-steam", "440,570",
                "--install-hoyo", "hk4e_global,nap_global",
                "--audio", "ja-jp,en-us",
                "--refresh-clones",
            ]
        )

        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(cs, "MasterIscsiQuiesce", FakeIscsi),
            patch.object(uag, "MasterVolumeMount", FakeMount),
            patch.object(cs, "verify_master_quiescent"),
            patch.object(mg, "run_steam_uninstall_cli", side_effect=lambda _c, _d, ids: (events.append(f"uninst_steam:{ids}"), 0)[1]),
            patch.object(mg, "run_hoyo_uninstall_cli", side_effect=lambda _c, _d, ids, **_kw: (events.append(f"uninst_hoyo:{ids}"), 0)[1]),
            patch.object(mg, "run_steam_install_cli", side_effect=lambda _c, _d, ids, **_kw: (events.append(f"inst_steam:{ids}"), 0)[1]),
            patch.object(mg, "run_hoyo_install_cli", side_effect=lambda _c, _d, ids, **_kw: (events.append(f"inst_hoyo:{ids}"), 0)[1]),
            patch.object(rc_mod, "refresh_all_clones", side_effect=lambda _c, _l: (events.append("refresh_clones"), [nc.StepResult("lv_game_pc1", "OK", "ok")])[1]),
        ):
            rc = mg.run_manager(cfg, args, self.logger)

        self.assertEqual(rc, 0)
        self.assertEqual(
            events,
            [
                "mount",
                "uninst_steam:570,730",
                "uninst_hoyo:nap_global,hkrpg_global",
                "inst_steam:440,570",
                "inst_hoyo:hk4e_global,nap_global",
                "unmount",
                "refresh_clones",
            ],
        )

    def test_batch_validation_rejects_redist_and_interactive_mix(self) -> None:
        cfg = uag.OrchestratorConfig(mount_dir=self.tmp_path / "mnt", log_dir=self.tmp_path / "logs")
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 40.0, 20.0)
        bad_redist = mg.build_arg_parser().parse_args(["--uninstall-steam", "570,228980"])
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
        ):
            self.assertEqual(mg.run_manager(cfg, bad_redist, self.logger), 1)

        bad_mix = mg.build_arg_parser().parse_args(["--steam", "--install-hoyo", "nap_global"])
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
        ):
            self.assertEqual(mg.run_manager(cfg, bad_mix, self.logger), 1)

    def test_process_queue_drains_dynamic_items_continues_on_failure_and_refreshes_once(self) -> None:
        lock_file = self.tmp_path / "nas.lock"
        queue_file = nc.install_queue_file_for_lock(lock_file)
        cfg = uag.OrchestratorConfig(
            mount_dir=self.tmp_path / "mnt",
            log_dir=self.tmp_path / "logs",
            lock_file=lock_file,
        )
        events: list[str] = []
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 40.0, 20.0)

        def _seed(data: dict) -> None:
            data["items"].extend(
                [
                    {
                        "id": "q-1",
                        "kind": "install-steam",
                        "target_type": "steam",
                        "target_id": "570",
                        "target_name": "Dota 2",
                        "status": "pending",
                        "refresh_clones": False,
                        "params": {"appids": ["570"], "branch": "beta", "language": "", "validate": False},
                    },
                    {
                        "id": "q-2",
                        "kind": "install-steam",
                        "target_type": "steam",
                        "target_id": "999",
                        "target_name": "Broken Game",
                        "status": "pending",
                        "refresh_clones": False,
                        "params": {"appids": ["999"], "branch": "public", "language": "", "validate": False},
                    },
                ]
            )

        nc.write_queue_item_secret(queue_file, "q-1", "super-beta-pw")
        nc.update_install_queue(queue_file, _seed)

        class _FakeQuiesce:
            has_detached = False

            def __init__(self, _cfg, _logger):
                pass

            def __enter__(self):
                events.append("quiesce")
                return self

            def __exit__(self, *args):
                events.append("unquiesce")
                return False

            def mark_lio_save_needed(self):
                pass

        class _FakeMount:
            def __init__(self, _cfg, _logger):
                pass

            def __enter__(self):
                events.append("mount")
                return cfg.mount_dir

            def __exit__(self, *args):
                events.append("unmount")
                return False

        def fake_steam_install(_cfg, _dir, appid, **kwargs):
            events.append(f"steam:{appid}:pw={kwargs.get('beta_password', '')}")
            if appid == "570":
                # Simulate user queueing a HoYo game while Dota 2 is still installing!
                def _append_hoyo(data: dict) -> None:
                    data["items"].append(
                        {
                            "id": "q-3",
                            "kind": "install-hoyo",
                            "target_type": "hoyo",
                            "target_id": "nap_global",
                            "target_name": "Zenless Zone Zero",
                            "status": "pending",
                            "refresh_clones": True,
                            "params": {"biz_list": ["nap_global"], "audio": ["ja-jp"], "regions": ["OSREL"]},
                        }
                    )

                nc.update_install_queue(queue_file, _append_hoyo)
                return 0
            return 8  # Fail Broken Game; queue must continue to q-3!

        def fake_hoyo_install(_cfg, _dir, biz, **_kwargs):
            events.append(f"hoyo:{biz}")
            return 0

        def fake_refresh(_cfg, _logger, **_kwargs):
            events.append("refresh_clones")
            return []

        args = mg.build_arg_parser().parse_args(
            ["--process-queue", "--queue-file", str(queue_file)]
        )
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(mg.cs, "MasterIscsiQuiesce", _FakeQuiesce),
            patch.object(mg.cs, "verify_master_quiescent"),
            patch.object(mg.uag, "MasterVolumeMount", _FakeMount),
            patch.object(mg, "run_steam_install_cli", side_effect=fake_steam_install),
            patch.object(mg, "run_hoyo_install_cli", side_effect=fake_hoyo_install),
            patch.object(mg.rc_mod, "refresh_all_clones", side_effect=fake_refresh),
        ):
            rc = mg.run_manager(cfg, args, self.logger)

        self.assertEqual(rc, 1)  # Because q-2 failed
        self.assertEqual(
            events,
            [
                "quiesce",
                "mount",
                "steam:570:pw=super-beta-pw",
                "steam:999:pw=",
                "hoyo:nap_global",
                "unmount",
                "refresh_clones",
                "unquiesce",
            ],
        )
        final_q = nc.read_install_queue(queue_file)
        self.assertEqual(final_q["worker_state"], "idle")
        self.assertFalse(final_q["worker_active"])
        by_id = {it["id"]: it for it in final_q["items"]}
        self.assertEqual(by_id["q-1"]["status"], "completed")
        self.assertEqual(by_id["q-2"]["status"], "failed")
        self.assertEqual(by_id["q-2"]["exit_code"], 8)
        self.assertEqual(by_id["q-3"]["status"], "completed")
        self.assertIsNone(nc.consume_queue_item_secret(queue_file, "q-1"))

    def test_process_queue_cancel_preserves_remaining_pending_items(self) -> None:
        lock_file = self.tmp_path / "nas.lock"
        queue_file = nc.install_queue_file_for_lock(lock_file)
        cfg = uag.OrchestratorConfig(
            mount_dir=self.tmp_path / "mnt",
            log_dir=self.tmp_path / "logs",
            lock_file=lock_file,
        )
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 40.0, 20.0)

        def _seed(data: dict) -> None:
            data["items"].extend(
                [
                    {
                        "id": "q-c1",
                        "kind": "install-steam",
                        "target_type": "steam",
                        "target_id": "570",
                        "target_name": "Dota 2",
                        "status": "pending",
                        "refresh_clones": True,
                        "params": {"appids": ["570"], "branch": "public", "language": "", "validate": False},
                    },
                    {
                        "id": "q-c2",
                        "kind": "install-hoyo",
                        "target_type": "hoyo",
                        "target_id": "nap_global",
                        "target_name": "ZZZ",
                        "status": "pending",
                        "refresh_clones": True,
                        "params": {"biz_list": ["nap_global"], "audio": ["ja-jp"], "regions": ["OSREL"]},
                    },
                ]
            )

        nc.update_install_queue(queue_file, _seed)

        class _FakeQuiesce:
            has_detached = False

            def __init__(self, _cfg, _logger):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _FakeMount:
            def __init__(self, _cfg, _logger):
                pass

            def __enter__(self):
                return cfg.mount_dir

            def __exit__(self, *args):
                return False

        args = mg.build_arg_parser().parse_args(
            ["--process-queue", "--queue-file", str(queue_file)]
        )
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(mg.cs, "MasterIscsiQuiesce", _FakeQuiesce),
            patch.object(mg.cs, "verify_master_quiescent"),
            patch.object(mg.uag, "MasterVolumeMount", _FakeMount),
            patch.object(mg, "run_steam_install_cli", side_effect=KeyboardInterrupt),
        ):
            rc = mg.run_manager(cfg, args, self.logger)

        self.assertEqual(rc, 130)
        final_q = nc.read_install_queue(queue_file)
        self.assertEqual(final_q["worker_state"], "idle")
        by_id = {it["id"]: it for it in final_q["items"]}
        self.assertEqual(by_id["q-c1"]["status"], "cancelled")
        self.assertEqual(by_id["q-c2"]["status"], "pending")

    def test_interactive_menu_option_4_and_fco_flag_launch_gpipe_tui(self) -> None:
        cfg = uag.OrchestratorConfig(
            mount_dir=self.tmp_path / "mnt",
            log_dir=self.tmp_path / "logs",
            run_as_user="nasuser",
        )
        cfg.mount_dir.mkdir(parents=True, exist_ok=True)
        captured: list[tuple[list[str], str]] = []

        def _fake_run(cmd: list[str], run_as_user: str, extra_env=None) -> int:
            captured.append((list(cmd), run_as_user))
            return uag.CHANGED_EXIT_CODE

        with (
            patch.object(mg, "run_user_interactive", side_effect=_fake_run),
            patch.object(mg.nc, "get_lv_info", return_value=None),
            patch("builtins.input", side_effect=["4", "0"]),
        ):
            changed = mg.interactive_main_menu(cfg, cfg.mount_dir, self.logger)

        self.assertTrue(changed)
        self.assertEqual(len(captured), 1)
        cmd, run_as = captured[0]
        self.assertEqual(run_as, "nasuser")
        self.assertTrue(cmd[1].endswith("fco/fco_gpipe_tui.py"))
        self.assertIn("--tui", cmd)
        self.assertIn("--browse-root", cmd)
        self.assertIn(str(cfg.mount_dir), cmd)
        self.assertIn(str(uag.CHANGED_EXIT_CODE), cmd)

        # Verify --fco flag parses and cannot be mixed with --install-steam
        args_fco = mg.build_arg_parser().parse_args(["--fco"])
        self.assertTrue(args_fco.fco)
        args_bad = mg.build_arg_parser().parse_args(["--fco", "--install-steam", "730"])
        with patch.object(mg.os, "geteuid", return_value=0):
            self.assertEqual(mg.run_manager(cfg, args_bad, self.logger), 1)

    def test_process_queue_lock_wait_and_stranded_starting_cleanup(self) -> None:
        lock_file = self.tmp_path / "nas.lock"
        queue_file = nc.install_queue_file_for_lock(lock_file)

        # 1) --process-queue retries transient lock handoff and succeeds
        def _seed_wait(data: dict) -> None:
            data["worker_state"] = "starting"
            data["worker_launch_token"] = "tok-handoff"

        nc.update_install_queue(queue_file, _seed_wait)
        acquire_timeouts: list[float] = []

        class _HandoffLock:
            def __init__(self, path: Path) -> None:
                self.requested_path = path
                self.active_path = path
                self.calls = 0

            def acquire(self, timeout: float = 0.0, poll_interval: float = 5.0) -> bool:
                self.calls += 1
                acquire_timeouts.append(timeout)
                return self.calls >= 2

            def release(self) -> None:
                pass

        with (
            patch.object(nc, "ExclusiveLock", _HandoffLock),
            patch.object(mg, "run_manager", return_value=0) as mock_run,
        ):
            rc_ok = mg.main(
                [
                    "--lock-file",
                    str(lock_file),
                    "--queue-file",
                    str(queue_file),
                    "--process-queue",
                ]
            )
        self.assertEqual(rc_ok, 0)
        self.assertEqual(acquire_timeouts, [0.0, 30.0])
        mock_run.assert_called_once()

        # 2) If lock wait still fails, stranded 'starting' state is reset to 'idle'
        nc.update_install_queue(queue_file, _seed_wait)
        orig_lock_cls = nc.ExclusiveLock

        def _lock_factory(path: Path):
            if path != lock_file:
                return orig_lock_cls(path)

            class _BusyLock:
                def __init__(self) -> None:
                    self.requested_path = path
                    self.active_path = path

                def acquire(self, timeout: float = 0.0, poll_interval: float = 5.0) -> bool:
                    acquire_timeouts.append(timeout)
                    return False

                def release(self) -> None:
                    pass

            return _BusyLock()

        with (
            patch.object(nc, "ExclusiveLock", side_effect=_lock_factory),
            patch.object(mg, "run_manager") as mock_run_busy,
            redirect_stdout(io.StringIO()),
        ):
            err_buf = io.StringIO()
            with patch.object(sys, "stderr", err_buf):
                rc_busy = mg.main(
                    [
                        "--lock-file",
                        str(lock_file),
                        "--queue-file",
                        str(queue_file),
                        "--process-queue",
                        "--lock-wait",
                        "1.5",
                    ]
                )
        self.assertEqual(rc_busy, 1)
        mock_run_busy.assert_not_called()
        self.assertEqual(acquire_timeouts[-1], 1.5)
        q_after = nc.read_install_queue(queue_file)
        self.assertEqual(q_after["worker_state"], "idle")
        self.assertEqual(q_after["worker_launch_token"], "")

    def test_process_queue_does_not_clobber_newer_worker_on_exit(self) -> None:
        lock_file = self.tmp_path / "nas.lock"
        queue_file = nc.install_queue_file_for_lock(lock_file)
        cfg = uag.OrchestratorConfig(
            mount_dir=self.tmp_path / "mnt",
            log_dir=self.tmp_path / "logs",
            lock_file=lock_file,
        )
        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 40.0, 20.0)

        def _seed(data: dict) -> None:
            data["worker_state"] = "starting"
            data["worker_launch_token"] = "tok-1"
            data["items"].append(
                {
                    "id": "q-1",
                    "kind": "install-steam",
                    "target_type": "steam",
                    "target_id": "570",
                    "target_name": "Dota 2",
                    "status": "pending",
                    "refresh_clones": False,
                    "params": {"appids": ["570"], "branch": "public", "language": "", "validate": False},
                }
            )

        nc.update_install_queue(queue_file, _seed)

        class _FakeQuiesce:
            has_detached = False

            def __init__(self, _cfg, _logger):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _FakeMount:
            def __init__(self, _cfg, _logger):
                pass

            def __enter__(self):
                return cfg.mount_dir

            def __exit__(self, *args):
                return False

        orig_finish = nc.ProgressTracker.finish

        def _simulate_concurrent_new_worker(tracker_self, *args, **kwargs):
            orig_finish(tracker_self, *args, **kwargs)
            # Right after _release_if_empty() set idle, a new job was queued before _run_queue_worker returned
            def _new_start(data: dict) -> None:
                data["worker_state"] = "starting"
                data["worker_launch_token"] = "tok-next"

            nc.update_install_queue(queue_file, _new_start)

        args = mg.build_arg_parser().parse_args(
            ["--process-queue", "--queue-file", str(queue_file)]
        )
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(mg.cs, "MasterIscsiQuiesce", _FakeQuiesce),
            patch.object(mg.cs, "verify_master_quiescent"),
            patch.object(mg.uag, "MasterVolumeMount", _FakeMount),
            patch.object(mg, "run_steam_install_cli", return_value=0),
            patch.object(nc.ProgressTracker, "finish", _simulate_concurrent_new_worker),
        ):
            rc = mg.run_manager(cfg, args, self.logger)

        self.assertEqual(rc, 0)
        final_q = nc.read_install_queue(queue_file)
        self.assertEqual(final_q["worker_state"], "starting")
        self.assertEqual(final_q["worker_launch_token"], "tok-next")

    def test_interrupt_after_mutation_still_bumps_master_gen_and_zfs_snapshot(self) -> None:
        import merge_clone_changes as mcc
        import zfs_backend as zb

        # 1) Queue worker: item 1 succeeds (mutates master), item 2 raises KeyboardInterrupt -> bumps gen & snapshot
        lock_file = self.tmp_path / "nas.lock"
        queue_file = nc.install_queue_file_for_lock(lock_file)
        cfg = uag.OrchestratorConfig(
            vg="zpool_games",
            master_lv="lv_game_master",
            mount_dir=self.tmp_path / "mnt_int",
            log_dir=self.tmp_path / "logs",
            lock_file=lock_file,
            storage_backend="zfs",
        )

        def _seed(data: dict) -> None:
            data["items"].extend(
                [
                    {
                        "id": "q-m1",
                        "kind": "install-steam",
                        "target_type": "steam",
                        "target_id": "570",
                        "target_name": "Dota 2",
                        "status": "pending",
                        "refresh_clones": False,
                        "params": {"appids": ["570"], "branch": "public", "language": "", "validate": False},
                    },
                    {
                        "id": "q-m2",
                        "kind": "install-hoyo",
                        "target_type": "hoyo",
                        "target_id": "nap_global",
                        "target_name": "ZZZ",
                        "status": "pending",
                        "refresh_clones": False,
                        "params": {"biz_list": ["nap_global"], "audio": ["ja-jp"], "regions": ["OSREL"]},
                    },
                ]
            )

        nc.update_install_queue(queue_file, _seed)

        class _FakeQuiesce:
            has_detached = False

            def __init__(self, _cfg, _logger):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _FakeMount:
            def __init__(self, _cfg, _logger):
                pass

            def __enter__(self):
                return cfg.mount_dir

            def __exit__(self, *args):
                return False

        fake_pool = {
            "name": "zpool_games",
            "cap_percent": 20.0,
            "alloc_bytes": 2 * 10**11,
            "free_bytes": 10**12,
            "health": "ONLINE",
        }
        q_events: list[str] = []
        args_q = mg.build_arg_parser().parse_args(
            ["--process-queue", "--queue-file", str(queue_file)]
        )
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(zb, "query_pool_headroom", return_value=fake_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(mg.cs, "MasterIscsiQuiesce", _FakeQuiesce),
            patch.object(mg.cs, "verify_master_quiescent", side_effect=lambda _c: q_events.append("quiescent")),
            patch.object(mg.uag, "MasterVolumeMount", _FakeMount),
            patch.object(mg, "run_steam_install_cli", return_value=0),
            patch.object(mg, "run_hoyo_install_cli", side_effect=KeyboardInterrupt),
            patch.object(mcc, "bump_master_for_paths", return_value={"master_gen": 9}) as mock_bump_q,
            patch.object(zb, "ensure_master_generation_snapshot") as mock_snap_q,
        ):
            rc_q = mg.run_manager(cfg, args_q, self.logger)

        self.assertEqual(rc_q, 130)
        self.assertEqual(q_events, ["quiescent"])
        mock_bump_q.assert_called_once()
        mock_snap_q.assert_called_once()
        self.assertEqual(mock_snap_q.call_args.kwargs.get("generation"), 9)

        # 2) Interactive menu: Steam install succeeds, then Ctrl+C at menu prompt -> STILL bumps gen & snapshot
        mnt_int = cfg.mount_dir
        (mnt_int / "SteamLibrary" / "steamapps").mkdir(parents=True)
        inputs = iter(["1", "1", "730", "", "n"])
        call_n = {"n": 0}

        def _input_then_interrupt(_prompt: str = "") -> str:
            call_n["n"] += 1
            try:
                return next(inputs)
            except StopIteration:
                raise KeyboardInterrupt

        args_menu = mg.build_arg_parser().parse_args(["--no-refresh-clones"])
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(zb, "query_pool_headroom", return_value=fake_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(mg.cs, "MasterIscsiQuiesce", _FakeQuiesce),
            patch.object(mg.cs, "verify_master_quiescent") as mock_qv,
            patch.object(mg.uag, "MasterVolumeMount", _FakeMount),
            patch.object(mg, "run_steam_install_cli", return_value=0),
            patch("builtins.input", side_effect=_input_then_interrupt),
            patch.object(mcc, "bump_master_for_paths", return_value={"master_gen": 11}) as mock_bump_m,
            patch.object(zb, "ensure_master_generation_snapshot") as mock_snap_m,
        ):
            rc_m = mg.run_manager(cfg, args_menu, self.logger)

        self.assertEqual(rc_m, 130)
        mock_qv.assert_called_once()
        mock_bump_m.assert_called_once()
        mock_snap_m.assert_called_once()
        self.assertEqual(mock_snap_m.call_args.kwargs.get("generation"), 11)

        # 3) Non-interactive batch interrupted by SIGTERM (SystemExit(143)) after item 1 -> STILL bumps gen & snapshot
        args_sig = mg.build_arg_parser().parse_args(
            ["--install-steam", "570", "--install-hoyo", "nap_global", "--no-refresh-clones"]
        )
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(zb, "query_pool_headroom", return_value=fake_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(mg.cs, "MasterIscsiQuiesce", _FakeQuiesce),
            patch.object(mg.cs, "verify_master_quiescent") as mock_qvs,
            patch.object(mg.uag, "MasterVolumeMount", _FakeMount),
            patch.object(mg, "run_steam_install_cli", return_value=0),
            patch.object(mg, "run_hoyo_install_cli", side_effect=SystemExit(143)),
            patch.object(mcc, "bump_master_for_paths", return_value={"master_gen": 12}) as mock_bump_s,
            patch.object(zb, "ensure_master_generation_snapshot") as mock_snap_s,
        ):
            with self.assertRaises(SystemExit) as ctx_s:
                mg.run_manager(cfg, args_sig, self.logger)
        self.assertEqual(ctx_s.exception.code, 143)
        mock_qvs.assert_called_once()
        mock_bump_s.assert_called_once()
        mock_snap_s.assert_called_once()
        self.assertEqual(mock_snap_s.call_args.kwargs.get("generation"), 12)

    def test_interactive_main_menu_choice_3_only_marks_changed_when_updated(self) -> None:
        from types import SimpleNamespace

        cfg = uag.OrchestratorConfig(mount_dir=self.tmp_path / "mnt_m15", log_dir=self.tmp_path / "logs_m15")
        cfg.mount_dir.mkdir(parents=True, exist_ok=True)

        for statuses, expected in (
            (("OK", "OK"), False),
            (("FAILED", "OK"), False),
            (("OK", "UPDATED"), True),
            (("UPDATED", "FAILED"), True),
        ):
            session_state = {"changed": False}
            with (
                patch.object(mg.nc, "get_lv_info", return_value=None),
                patch.object(mg.uag, "run_hoyo_update", return_value=SimpleNamespace(status=statuses[0], detail="d")),
                patch.object(mg.uag, "run_steam_update", return_value=SimpleNamespace(status=statuses[1], detail="d")),
                patch("builtins.input", side_effect=["3", "0"]),
                redirect_stdout(io.StringIO()),
            ):
                changed = mg.interactive_main_menu(cfg, cfg.mount_dir, self.logger, session_state=session_state)
            self.assertEqual(changed, expected, f"Failed for statuses={statuses}")
            self.assertEqual(session_state["changed"], expected, f"Failed session_state for statuses={statuses}")


if __name__ == "__main__":
    unittest.main()
