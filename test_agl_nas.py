#!/usr/bin/env python3
"""Unit tests for the headless Anime Games Launcher (AGL) NAS integration."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import nas_common as nc
from agl_nas import catalog as agl_catalog
from agl_nas.engine import AglEngineError, AglNasEngine, normalize_game_spec
from agl_nas.runner import AglLayout, AglRunner, AglRunnerError, normalize_key, sanitize_game_folder_name


def uag_config(mnt: Path):
    import update_all_games as uag

    return uag.OrchestratorConfig(mount_dir=mnt, log_dir=mnt.parent / "logs", run_as_user="nasuser")


class _FakeRunner:
    def __init__(self, *, check_result=None, sync_result=None, sync_results=None):
        self.check_result = check_result or {"event": "result", "ok": True, "had_pipeline": False}
        self.sync_result = sync_result or {
            "event": "result",
            "ok": True,
            "had_pipeline": True,
            "pipeline_title": "Install game",
            "edition": "global",
            "data_dir": "",
        }
        self.sync_results = list(sync_results) if sync_results is not None else None
        self.calls: list[str] = []

    def inspect(self, **kwargs):
        self.calls.append("inspect")
        return {"event": "result", "ok": True, "op": "inspect", "editions": [], "data_dir": ""}

    def check(self, **kwargs):
        self.calls.append("check")
        return dict(self.check_result)

    def sync(self, **kwargs):
        self.calls.append("sync")
        if self.sync_results is not None:
            if self.sync_results:
                payload = dict(self.sync_results.pop(0))
            else:
                payload = {"event": "result", "ok": True, "had_pipeline": False, "data_dir": ""}
            if not payload.get("data_dir"):
                layout = AglLayout(kwargs.get("_root", Path("/tmp")))
                payload["data_dir"] = str(layout.persistent_dir)
            return payload
        payload = dict(self.sync_result)
        if not payload.get("data_dir"):
            # Emulate upstream runner returning the derived data dir.
            layout = AglLayout(kwargs.get("_root", Path("/tmp")))
            payload["data_dir"] = str(layout.persistent_dir)
        if kwargs.get("on_event"):
            kwargs["on_event"](
                {
                    "event": "action_start",
                    "index": 1,
                    "count": 1,
                    "title": "Download game files",
                }
            )
        return payload

    def set_setting(self, **kwargs):
        self.calls.append("set-setting")
        return {"event": "result", "ok": True, "op": "set-setting"}


class TestAglCatalog(unittest.TestCase):
    def test_fetch_catalog_parses_hoyo_and_non_hoyo_manifests(self) -> None:
        registry_url = "https://example.test/games/registry.json"
        payloads = {
            registry_url: {
                "format": 1,
                "games": [
                    {"url": "https://example.test/games/zenless-zone-zero/manifest.json", "featured": True},
                    {"url": "https://example.test/games/silver-palace/manifest.json", "featured": True},
                ],
            },
            "https://example.test/games/zenless-zone-zero/manifest.json": {
                "format": 1,
                "game": {
                    "name": "zenless_zone_zero",
                    "title": {"en": "Zenless Zone Zero"},
                    "developer": "HoYoverse",
                    "publisher": "COGNOSPHERE",
                    "tags": ["free-to-play"],
                },
                "package": {
                    "url": "https://example.test/games/zenless-zone-zero/package.json",
                    "output": "integration",
                },
            },
            "https://example.test/games/silver-palace/manifest.json": {
                "format": 1,
                "game": {
                    "name": "silver_palace",
                    "title": {"en": "Silver Palace"},
                    "developer": "Silver Studio",
                    "publisher": "Elementa",
                },
                "package": {
                    "url": "https://example.test/games/silver-palace/package.json",
                    "output": "integration",
                },
            },
        }

        with patch.object(agl_catalog, "_fetch_json", side_effect=lambda url, timeout=20.0: payloads[url]):
            games = agl_catalog.fetch_catalog(registry_url)

        by_id = {g.id: g for g in games}
        self.assertEqual(set(by_id), {"zenless-zone-zero", "silver-palace"})
        self.assertTrue(by_id["zenless-zone-zero"].hoyo_managed)
        self.assertEqual(by_id["zenless-zone-zero"].hoyo_biz["OSREL"], "nap_global")
        self.assertEqual(by_id["zenless-zone-zero"].editions, ("global", "china"))
        self.assertFalse(by_id["silver-palace"].hoyo_managed)
        self.assertEqual(by_id["silver-palace"].publisher, "Elementa")
        self.assertEqual(by_id["silver-palace"].package_output, "integration")

    def test_find_game_and_normalize_spec(self) -> None:
        game = agl_catalog.AglGame(
            id="silver-palace",
            name="silver_palace",
            title="Silver Palace",
            manifest_url="https://example.test/manifest.json",
            package_url="https://example.test/package.json",
        )
        self.assertIs(agl_catalog.find_agl_game([game], "Silver Palace"), game)
        self.assertIs(agl_catalog.find_agl_game([game], "silver_palace"), game)
        self.assertEqual(normalize_game_spec("factorio:space_age"), ("factorio", "space_age"))
        self.assertEqual(normalize_game_spec("silver-palace"), ("silver-palace", None))
        with self.assertRaises(AglEngineError):
            normalize_game_spec("../bad")
        with self.assertRaises(AglEngineError):
            normalize_game_spec("silver-palace:bad edition")

    def test_cache_fallback_returns_stale_copy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td)
            cache_file = cache_dir / "agl_catalog_cache.json"
            cache_file.write_text(
                json.dumps(
                    {
                        "fetched_at": 0,
                        "games": [
                            {
                                "id": "arknights",
                                "name": "arknights",
                                "title": "Arknights",
                                "manifest_url": "https://example.test/manifest.json",
                                "package_url": "https://example.test/package.json",
                                "editions": ["global", "japan", "korea"],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(
                agl_catalog, "_fetch_json", side_effect=agl_catalog.AglCatalogError("offline")
            ):
                games = agl_catalog.fetch_catalog("https://example.test/registry.json", cache_dir=cache_dir)
            self.assertEqual([g.id for g in games], ["arknights"])
            self.assertEqual(games[0].editions, ("global", "japan", "korea"))


class TestAglEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "AnimeGames"
        self.registry_url = "https://example.test/registry.json"
        self.games = [
            agl_catalog.AglGame(
                id="silver-palace",
                name="silver_palace",
                title="Silver Palace",
                manifest_url="https://example.test/silver/manifest.json",
                package_url="https://example.test/silver/package.json",
                publisher="Elementa",
                editions=("global",),
            ),
            agl_catalog.AglGame(
                id="genshin-impact",
                name="genshin_impact",
                title="Genshin Impact",
                manifest_url="https://example.test/genshin/manifest.json",
                package_url="https://example.test/genshin/package.json",
                hoyo_managed=True,
                hoyo_biz={"OSREL": "hk4e_global", "CNREL": "hk4e_cn"},
                editions=("global", "china"),
            ),
        ]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _engine(self, runner=None) -> AglNasEngine:
        return AglNasEngine(
            self.root,
            catalog=self.games,
            runner=runner or _FakeRunner(),
            repo_dir=Path(__file__).resolve().parent,
            registry_url=self.registry_url,
        )

    def test_sync_records_installation_and_scan_detects_it(self) -> None:
        runner = _FakeRunner()
        engine = self._engine(runner)
        layout = AglLayout(self.root)
        expected_data_dir = layout.game_dir_for("Silver Palace", "silver_palace")
        runner.sync_result["data_dir"] = str(expected_data_dir)

        result = engine.sync_game("silver-palace", edition="global", perform=True)
        self.assertTrue(result.had_pipeline)
        self.assertTrue(result.changed)
        self.assertEqual(result.data_dir, str(expected_data_dir))
        expected_data_dir.mkdir(parents=True)
        (expected_data_dir / "marker").write_text("x", encoding="utf-8")

        rows = {row["id"]: row for row in engine.scan()}
        self.assertTrue(rows["silver-palace"]["installed"])
        self.assertEqual(rows["silver-palace"]["status"], "installed")
        self.assertEqual(rows["genshin-impact"]["status"], "hoyo_managed")
        self.assertTrue(rows["genshin-impact"]["hoyo_managed"])

    def test_sync_chains_proton_prerequisite_then_game_pipeline(self) -> None:
        layout = AglLayout(self.root)
        layout.ensure()
        game_dir = layout.game_dir_for("Silver Palace", "silver_palace")
        game_dir.mkdir(parents=True)
        runner = _FakeRunner(
            sync_results=[
                {
                    "event": "result",
                    "ok": True,
                    "had_pipeline": True,
                    "pipeline_title": "Update Proton",
                    "edition": "global",
                    "data_dir": str(game_dir),
                },
                {
                    "event": "result",
                    "ok": True,
                    "had_pipeline": True,
                    "pipeline_title": "Install",
                    "edition": "global",
                    "data_dir": str(game_dir),
                },
                {
                    "event": "result",
                    "ok": True,
                    "had_pipeline": False,
                    "edition": "global",
                    "data_dir": str(game_dir),
                },
            ]
        )
        engine = self._engine(runner)
        result = engine.sync_game("silver-palace", edition="global", perform=True)
        self.assertTrue(result.had_pipeline)
        self.assertTrue(result.changed)
        self.assertEqual(result.pipeline_title, "Update Proton -> Install")
        self.assertEqual(runner.calls.count("sync"), 3)

    def test_sync_does_not_chain_in_check_mode(self) -> None:
        runner = _FakeRunner(
            sync_results=[
                {
                    "event": "result",
                    "ok": True,
                    "had_pipeline": True,
                    "pipeline_title": "Update Proton",
                    "edition": None,
                    "data_dir": "",
                }
            ]
        )
        engine = self._engine(runner)
        result = engine.sync_game("silver-palace", perform=False)
        self.assertTrue(result.had_pipeline)
        self.assertFalse(result.changed)
        self.assertEqual(runner.calls.count("sync"), 1)

    def test_hoyo_game_install_is_rejected(self) -> None:
        engine = self._engine()
        with self.assertRaises(AglEngineError) as ctx:
            engine.sync_game("genshin-impact", perform=True)
        self.assertIn("HoYoPlay", str(ctx.exception))

    def test_uninstall_removes_only_game_data(self) -> None:
        engine = self._engine()
        layout = AglLayout(self.root)
        layout.ensure()
        game_dir = layout.game_dir_for("Silver Palace", "silver_palace")
        game_dir.mkdir()
        (game_dir / "file.txt").write_text("data", encoding="utf-8")
        other_dir = layout.root / "Other Game"
        other_dir.mkdir()

        result = engine.uninstall_game("silver-palace")
        self.assertTrue(result.changed)
        self.assertFalse(game_dir.exists())
        self.assertTrue(other_dir.exists())

    def test_sync_installed_skips_hoyo_and_reports_updates(self) -> None:
        runner = _FakeRunner()
        engine = self._engine(runner)
        layout = AglLayout(self.root)
        layout.ensure()
        game_dir = layout.game_dir_for("Silver Palace", "silver_palace")
        game_dir.mkdir()
        (game_dir / "marker").write_text("x", encoding="utf-8")
        runner.sync_result["data_dir"] = str(game_dir)

        results = engine.sync_installed(perform=True)
        self.assertEqual([r.game.id for r in results], ["silver-palace"])
        self.assertTrue(results[0].changed)
        self.assertIn("sync", runner.calls)

    def test_runner_command_and_layout_helpers(self) -> None:
        layout = AglLayout(self.root)
        layout.ensure()
        self.assertTrue(layout.persistent_dir.is_dir())
        self.assertEqual(layout.persistent_dir, self.root)
        self.assertEqual(layout.state_file.parent, layout.runtime_dir)
        self.assertEqual(layout.root / ".agl", layout.runtime_dir)
        self.assertTrue(layout.resources_dir.is_dir())
        self.assertEqual(normalize_key("silver_palace"), "silver_palace")
        self.assertEqual(normalize_key("honkai-star-rail"), "honkai_star_rail")
        self.assertEqual(sanitize_game_folder_name("Silver Palace", "silver_palace"), "Silver Palace")
        self.assertEqual(
            sanitize_game_folder_name("GODDESS OF VICTORY: NIKKE", "nikke"),
            "GODDESS OF VICTORY - NIKKE",
        )
        self.assertEqual(layout.game_dir_for("Silver Palace", "silver_palace"), self.root / "Silver Palace")

        fake_bin = self.root / "fake-runner"
        fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_bin.chmod(0o755)
        runner = AglRunner(layout, runner_bin=fake_bin)
        cmd = runner._base_command(
            package_url="https://example.test/package.json",
            game_name="silver_palace",
            game_data_dir=self.root / "Silver Palace",
            game_persist_key="silver_palace",
        )
        self.assertIn("--persistent-dir", cmd)
        self.assertIn(str(layout.persistent_dir), cmd)
        self.assertIn("--game-data-dir", cmd)
        self.assertIn(str(self.root / "Silver Palace"), cmd)
        self.assertIn("--game-persist-key", cmd)
        self.assertIn("--allow-process", cmd)
        self.assertIn("true", cmd)

        missing = AglRunner(layout, runner_bin=self.root / "does-not-exist")
        with self.assertRaises(AglRunnerError):
            _ = missing.runner_bin

    def _assert_pid_gone(self, pid: int, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            except PermissionError:
                pass
            time.sleep(0.05)
        self.fail(f"process {pid} is still alive after runner cleanup")

    def test_runner_sync_cancellation_kills_runner_and_descendants(self) -> None:
        layout = AglLayout(self.root)
        layout.ensure()
        pid_file = self.root / "pids.json"
        script = self.root / "hanging-runner.py"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(pid_file)!r}, 'w').write(json.dumps({{'runner': os.getpid(), 'child': child.pid}}))\n"
            "print(json.dumps({'event': 'action_start', 'index': 1, 'count': 1, 'title': 'Download'}), flush=True)\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        runner = AglRunner(layout, runner_bin=script)

        def _cancel(_event):
            raise SystemExit(143)

        with self.assertRaises(SystemExit) as ctx:
            runner.sync(
                package_url="https://example.test/package.json",
                game_name="silver_palace",
                on_event=_cancel,
            )
        self.assertEqual(ctx.exception.code, 143)
        pids = json.loads(pid_file.read_text(encoding="utf-8"))
        self._assert_pid_gone(int(pids["runner"]))
        self._assert_pid_gone(int(pids["child"]))

    def test_runner_simple_timeout_kills_descendants(self) -> None:
        layout = AglLayout(self.root)
        layout.ensure()
        pid_file = self.root / "timeout-pids.json"
        script = self.root / "timeout-runner.py"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(pid_file)!r}, 'w').write(json.dumps({{'runner': os.getpid(), 'child': child.pid}}))\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        runner = AglRunner(layout, runner_bin=script)
        with self.assertRaises(AglRunnerError):
            runner.inspect(
                package_url="https://example.test/package.json",
                game_name="silver_palace",
                timeout=0.3,
            )
        pids = json.loads(pid_file.read_text(encoding="utf-8"))
        self._assert_pid_gone(int(pids["runner"]))
        self._assert_pid_gone(int(pids["child"]))

    def test_cli_main_installs_signal_cleanup_and_restores_handlers(self) -> None:
        import signal
        import agl_nas.agl_nas_updater as cli

        before = signal.getsignal(signal.SIGTERM)
        with patch.object(
            cli,
            "_run_main",
            side_effect=SystemExit(143),
        ), patch.object(cli, "terminate_active_subprocesses") as mock_cleanup:
            rc = cli.main([])
        self.assertEqual(rc, 143)
        mock_cleanup.assert_called_once_with()
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_cli_list_json(self) -> None:
        import agl_nas.agl_nas_updater as cli

        with patch.object(cli, "fetch_catalog", return_value=self.games):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["--list", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        rows = {row["id"]: row for row in payload["games"]}
        self.assertEqual(rows["genshin-impact"]["status"], "hoyo_managed")
        self.assertFalse(rows["silver-palace"]["hoyo_managed"])


class TestAglCockpitIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_agl_cockpit_catalog_and_hoyo_redirect_contract(self) -> None:
        cockpit_dir = Path(__file__).resolve().parent / "cockpit"
        sys.path.insert(0, str(cockpit_dir))
        import nas_cockpit_api as api

        html = (cockpit_dir / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="tab-agl"', html)
        self.assertIn('id="panel-agl"', html)
        self.assertIn('id="agl-games-tbody"', html)
        app_js = (cockpit_dir / "app.js").read_text(encoding="utf-8")
        self.assertIn("function renderAglGamesTable", app_js)
        self.assertIn("function onAglTabActivated", app_js)
        self.assertIn("function confirmInstallAgl", app_js)
        self.assertIn('switchTab("hoyo", true)', app_js)
        self.assertIn("game.hoyo_managed", app_js)
        # HoYo games must be redirected and API-side rejected as AGL installs.
        with self.assertRaises(api.ApiError) as ctx:
            api.validate_agl_game("genshin-impact")
        self.assertIn("HoYoPlay tab", str(ctx.exception))

        game = agl_catalog.AglGame(
            id="silver-palace",
            name="silver_palace",
            title="Silver Palace",
            manifest_url="https://example.test/silver/manifest.json",
            package_url="https://example.test/silver/package.json",
            publisher="Elementa",
        )
        with patch("agl_nas.catalog.fetch_catalog", return_value=[game]):
            payload = api.cmd_agl_catalog(
                api.ApiPaths(
                    repo_dir=Path(__file__).resolve().parent,
                    schedule_config=Path("/tmp/unused-schedule"),
                    watcher_config=Path("/tmp/unused-watcher"),
                    systemd_dir=Path("/tmp"),
                    lock_file=Path("/tmp/unused-agl-test.lock"),
                    log_dir=Path("/tmp"),
                    vg="vg_raid0",
                    master_lv="lv_game_master",
                    thinpool_lv="thinpool_game",
                    vm_name="tiny10",
                    mount_dir=Path("/tmp"),
                    run_as_user="nasuser",
                    python_bin=sys.executable,
                    clone_state_dir=Path("/tmp"),
                    maintenance_state_dir=Path("/tmp"),
                )
            )
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["games"][0]["id"], "silver-palace")

    def test_manage_games_accepts_agl_target_specs(self) -> None:
        import manage_games as mg

        parser = mg.build_arg_parser()
        args = parser.parse_args(["--install-agl", "silver-palace,arknights:global"])
        self.assertEqual(args.install_agl, "silver-palace,arknights:global")
        self.assertEqual(
            mg._normalize_agl_target_list("silver-palace,arknights:global"),
            "silver-palace,arknights:global",
        )
        self.assertIsNone(mg._normalize_agl_target_list("../bad"))
        self.assertEqual(mg._normalize_agl_target_list("silver-palace"), "silver-palace")

    def test_update_all_games_only_agl_and_config(self) -> None:
        import update_all_games as uag

        self.assertIn("agl", uag.parse_only_phases("agl"))
        cfg = uag.OrchestratorConfig(agl_subdir="CustomAGL", run_agl=True)
        self.assertEqual(cfg.agl_subdir, "CustomAGL")
        self.assertTrue(cfg.run_agl)
        parser = uag.build_arg_parser()
        args = parser.parse_args(["--only", "agl", "--agl-subdir", "AGLCustom"])
        self.assertEqual(args.only, "agl")
        self.assertEqual(args.agl_subdir, "AGLCustom")
        self.assertTrue(args.skip_agl is False)

    def test_manage_games_agl_cli_install_and_uninstall_paths(self) -> None:
        import manage_games as mg

        mnt = Path(self.tmp.name) / "mnt"
        (mnt / "AnimeGames").mkdir(parents=True)
        cfg = uag_config(mnt)
        captured: list[list[str]] = []

        def fake_interactive(cmd, run_as_user, extra_env=None):
            captured.append(list(cmd))
            return 0

        class FakeMount:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self) -> Path:
                return mnt

            def __exit__(self, *_args) -> None:
                pass

        healthy_pool = nc.LvInfo("vg_raid0", "thinpool_game", "twi-aotz--", "", "", 47.5, 38.2)
        args = mg.build_arg_parser().parse_args(
            ["--install-agl", "silver-palace:global", "--no-refresh-clones"]
        )
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(mg.uag, "MasterVolumeMount", FakeMount),
            patch.object(mg.cs, "verify_master_quiescent", return_value=None),
            patch.object(mg, "run_user_interactive", side_effect=fake_interactive),
        ):
            rc = mg.run_manager(cfg, args, nc.RunLogger(Path(self.tmp.name) / "logs"))
        self.assertEqual(rc, 0)
        self.assertEqual(len(captured), 1)
        cmd = captured[0]
        self.assertTrue(any(str(part).endswith("agl_nas_updater.py") for part in cmd))
        self.assertIn("--install", cmd)
        self.assertIn("silver-palace:global", cmd)
        self.assertIn(str(mnt / "AnimeGames"), cmd)

        captured.clear()
        args = mg.build_arg_parser().parse_args(
            ["--uninstall-agl", "silver-palace", "--no-refresh-clones"]
        )
        with (
            patch.object(mg.os, "geteuid", return_value=0),
            patch.object(nc, "get_lv_info", return_value=healthy_pool),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(mg.uag, "MasterVolumeMount", FakeMount),
            patch.object(mg.cs, "verify_master_quiescent", return_value=None),
            patch.object(mg, "run_user_interactive", side_effect=fake_interactive),
        ):
            rc = mg.run_manager(cfg, args, nc.RunLogger(Path(self.tmp.name) / "logs"))
        self.assertEqual(rc, 0)
        self.assertIn("--uninstall", captured[0])
        self.assertIn("--yes", captured[0])
        self.assertIn("silver-palace", captured[0])


if __name__ == "__main__":
    unittest.main()
