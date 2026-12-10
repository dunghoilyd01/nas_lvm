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
            "6", "1", "1", "public", "n",             # Option 6: installed Dota 2 (#1) -> DLC 476580 only
            "6", "945360", "all", "public", "y",      # Option 6: non-installed parent -> 945360,476580 + validate
            "0",
        ])

        with (
            patch.object(mg.steam_store, "browse_steam_games", side_effect=fake_browse),
            patch.object(mg.steam_store, "fetch_steam_game_dlcs", side_effect=fake_dlcs),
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


if __name__ == "__main__":
    unittest.main()
