#!/usr/bin/env python3
"""End-to-end unit and PTY integration tests for update_steam_library.py."""

import os
from pathlib import Path
import shlex
import shutil
import stat
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import update_steam_library as usl


class TestSteamLibraryUpdater(unittest.TestCase):
    def test_vdf_parser_escapes_and_comments(self) -> None:
        sample = textwrap.dedent(
            r'''
            // Manifest header comment
            "AppState"
            {
                "appid"     "730"
                "name"      "Counter-Strike \"2\""
                "installdir"    "Counter-Strike Global Offensive"
                "WinPath"   "D:\\SteamLibrary\\"
                "buildid"   "16000000"
                "StateFlags"    "4"
                "UserConfig"
                {
                    "BetaKey"   "public"
                }
            }
            '''
        )
        parsed = usl.parse_vdf(sample)
        app_state = parsed["AppState"]
        self.assertEqual(app_state["appid"], "730")
        self.assertEqual(app_state["name"], 'Counter-Strike "2"')
        self.assertEqual(app_state["WinPath"], "D:\\SteamLibrary\\")
        self.assertEqual(app_state["buildid"], "16000000")

    def test_extract_app_vdf_blocks_handles_ansi_and_inner_braces(self) -> None:
        raw_pty_stream = (
            "\x1b[1mSteam>\x1b[0mapp_info_print 730\r\n"
            'AppID : 730, change number : 12345/0\r\n'
            '"730"\r\n'
            "{\r\n"
            '\t"common"\r\n'
            "\t{\r\n"
            '\t\t"name"\t\t"Game {With Braces} In Name"\r\n'
            "\t}\r\n"
            '\t"depots"\r\n'
            "\t{\r\n"
            '\t\t"branches"\r\n'
            "\t\t{\r\n"
            '\t\t\t"public"\r\n'
            "\t\t\t{\r\n"
            '\t\t\t\t"buildid"\t\t"17000123"\r\n'
            "\t\t\t}\r\n"
            '\t\t\t"staging"\r\n'
            "\t\t\t{\r\n"
            '\t\t\t\t"buildid"\t\t"17999999"\r\n'
            "\t\t\t}\r\n"
            "\t\t}\r\n"
            "\t}\r\n"
            "}\r\n"
        )
        blocks = usl.extract_app_vdf_blocks(raw_pty_stream, {"730"})
        self.assertIn("730", blocks)
        parsed = usl.parse_vdf(blocks["730"])
        self.assertEqual(
            usl.extract_branch_buildid_from_appinfo(parsed["730"], "public"),
            "17000123",
        )
        self.assertEqual(
            usl.extract_branch_buildid_from_appinfo(parsed["730"], "staging"),
            "17999999",
        )

    def test_end_to_end_check_and_update_with_mock_steamcmd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"
            steamapps = lib_dir / "steamapps"
            (steamapps / "common").mkdir(parents=True)

            # Windows libraryfolder.vdf that must be preserved untouched
            win_libfolder = lib_dir / "libraryfolder.vdf"
            win_libfolder_bytes = b'"libraryfolder"\r\n{\r\n\t"label"\t\t"GAMES"\r\n}\r\n'
            win_libfolder.write_bytes(win_libfolder_bytes)

            # Game 1 (730): Up-to-date (buildid 100 == remote 100, StateFlags 4)
            (steamapps / "appmanifest_730.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"CS2"\n'
                '\t"installdir"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"100"\n}\n',
                encoding="utf-8",
            )

            # Game 2 (570): Outdated (buildid 200 != remote 250, StateFlags 4)
            (steamapps / "appmanifest_570.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"570"\n\t"name"\t\t"Dota 2"\n'
                '\t"installdir"\t\t"dota 2 beta"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"200"\n}\n',
                encoding="utf-8",
            )

            # Game 3 (440): Same buildid 300, but StateFlags=6 (incomplete update) on custom beta branch
            (steamapps / "appmanifest_440.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"440"\n\t"name"\t\t"Team Fortress 2"\n'
                '\t"installdir"\t\t"Team Fortress 2"\n\t"StateFlags"\t\t"6"\n\t"buildid"\t\t"300"\n'
                '\t"UserConfig"\n\t{\n\t\t"BetaKey"\t\t"prerelease"\n\t}\n}\n',
                encoding="utf-8",
            )

            # Mock SteamCMD directory & executable script
            steamcmd_root = root / "steamcmd_home"
            (steamcmd_root / "linux32").mkdir(parents=True)
            (steamcmd_root / "linux32" / "steamcmd").write_text("", encoding="utf-8")

            fake_steamcmd = steamcmd_root / "steamcmd.sh"
            mock_code = (
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "from pathlib import Path\n"
                f"steam_root = Path({str(steamcmd_root)!r})\n"
                "content = Path(sys.argv[2]).read_text(encoding='utf-8')\n"
                "if 'app_info_print' in content:\n"
                "    specs = [('730', '100', '100'), ('570', '250', '250'), ('440', '290', '300')]\n"
                "    for appid, pub_bid, beta_bid in specs:\n"
                "        block = (\n"
                "            f'\"{appid}\"\\n{{\\n  \"depots\"\\n  {{\\n    \"branches\"\\n    {{\\n'\n"
                "            f'      \"public\" {{ \"buildid\" \"{pub_bid}\" }}\\n'\n"
                "            f'      \"prerelease\" {{ \"buildid\" \"{beta_bid}\" }}\\n'\n"
                "            f'    }}\\n  }}\\n}}'\n"
                "        )\n"
                "        print(block)\n"
                "if 'app_update' in content:\n"
                "    assert '@sSteamCmdForcePlatformType windows' in content\n"
                "    assert 'app_license_request 570' in content\n"
                "    assert 'app_status 570' in content\n"
                "    sa = steam_root / 'steamapps'\n"
                "    (sa / 'libraryfolders.vdf').write_text('\"libraryfolders\" {}', encoding='utf-8')\n"
                "    if 'app_update 570' in content:\n"
                "        (sa / 'appmanifest_570.acf').write_text(\n"
                "            '\"AppState\"\\n{\\n\\t\"appid\"\\t\\t\"570\"\\n\\t\"name\"\\t\\t\"Dota 2\"\\n'\n"
                "            '\\t\"installdir\"\\t\\t\"dota 2 beta\"\\n\\t\"StateFlags\"\\t\\t\"4\"\\n\\t\"buildid\"\\t\\t\"250\"\\n'\n"
                "            '\\t\"UserConfig\"\\n\\t{\\n\\t\\t\"platform_override_dest\"\\t\\t\"linux\"\\n'\n"
                "            '\\t\\t\"platform_override_source\"\\t\\t\"windows\"\\n\\t}\\n}\\n',\n"
                "            encoding='utf-8',\n"
                "        )\n"
                "    if 'app_update 440 -beta prerelease' in content:\n"
                "        (sa / 'appmanifest_440.acf').write_text(\n"
                "            '\"AppState\"\\n{\\n\\t\"appid\"\\t\\t\"440\"\\n\\t\"name\"\\t\\t\"Team Fortress 2\"\\n'\n"
                "            '\\t\"installdir\"\\t\\t\"Team Fortress 2\"\\n\\t\"StateFlags\"\\t\\t\"4\"\\n\\t\"buildid\"\\t\\t\"300\"\\n'\n"
                "            '\\t\"UserConfig\"\\n\\t{\\n\\t\\t\"BetaKey\"\\t\\t\"prerelease\"\\n\\t}\\n}\\n',\n"
                "            encoding='utf-8',\n"
                "        )\n"
            )
            fake_steamcmd.write_text(mock_code, encoding="utf-8")
            fake_steamcmd.chmod(fake_steamcmd.stat().st_mode | stat.S_IXUSR)

            lock_file = root / "test.lock"

            # 1) Check-only with --fail-on-outdated should return exit code 10 without touching files
            rc_check = usl.main(
                [
                    str(lib_dir),
                    "--steamcmd",
                    str(fake_steamcmd),
                    "--steam-user",
                    "my_nas_user",
                    "--check-method",
                    "steamcmd",
                    "--check-only",
                    "--fail-on-outdated",
                    "--lock-file",
                    str(lock_file),
                ]
            )
            self.assertEqual(rc_check, usl.EXIT_OUTDATED_CHECK_ONLY)

            # 2) Full update run should update 570 and 440, leave 730 untouched,
            #    clean up libraryfolders.vdf, preserve libraryfolder.vdf, and strip platform_override
            rc_update = usl.main(
                [
                    str(lib_dir),
                    "--steamcmd",
                    str(fake_steamcmd),
                    "--steam-user",
                    "my_nas_user",
                    "--check-method",
                    "steamcmd",
                    "--lock-file",
                    str(lock_file),
                ]
            )
            self.assertEqual(rc_update, usl.EXIT_OK_UPDATED)
            self.assertEqual(win_libfolder.read_bytes(), win_libfolder_bytes)
            self.assertFalse((steamapps / "libraryfolders.vdf").exists())

            acf_570_raw = (steamapps / "appmanifest_570.acf").read_text(encoding="utf-8")
            self.assertNotIn("platform_override_dest", acf_570_raw)
            self.assertNotIn("platform_override_source", acf_570_raw)
            acf_570 = usl.parse_manifest_file(steamapps / "appmanifest_570.acf")
            assert acf_570 is not None
            self.assertEqual(acf_570.local_buildid, "250")
            self.assertEqual(acf_570.state_flags, "4")

            # 3) Subsequent check-only with --fail-on-outdated should now return 0 (all up-to-date!)
            rc_after = usl.main(
                [
                    str(lib_dir),
                    "--steamcmd",
                    str(fake_steamcmd),
                    "--steam-user",
                    "my_nas_user",
                    "--check-method",
                    "steamcmd",
                    "--check-only",
                    "--fail-on-outdated",
                    "--lock-file",
                    str(lock_file),
                ]
            )
            self.assertEqual(rc_after, usl.EXIT_OK_NO_UPDATES)

    def test_vdf_parser_handles_quoted_braces_as_values(self) -> None:
        sample = (
            '"730"\n'
            "{\n"
            '\t"launch"\n'
            "\t{\n"
            '\t\t"open"\t\t"{"\n'
            '\t\t"close"\t\t"}"\n'
            "\t}\n"
            '\t"depots"\n'
            "\t{\n"
            '\t\t"branches"\n'
            "\t\t{\n"
            '\t\t\t"public"\n'
            "\t\t\t{\n"
            '\t\t\t\t"buildid"\t\t"999888"\n'
            "\t\t\t}\n"
            "\t\t}\n"
            "\t}\n"
            "}\n"
        )
        parsed = usl.parse_vdf(sample)
        self.assertEqual(parsed["730"]["launch"]["open"], "{")
        self.assertEqual(parsed["730"]["launch"]["close"], "}")
        self.assertEqual(
            usl.extract_branch_buildid_from_appinfo(parsed["730"], "public"),
            "999888",
        )

    def test_extract_app_vdf_blocks_ignores_nested_depot_matching_other_appid(self) -> None:
        raw = (
            '"228980"\n'
            "{\n"
            '\t"depots"\n'
            "\t{\n"
            '\t\t"branches"\n'
            "\t\t{\n"
            '\t\t\t"public"\n'
            "\t\t\t{\n"
            '\t\t\t\t"buildid"\t\t"11111"\n'
            "\t\t\t}\n"
            "\t\t}\n"
            "\t}\n"
            "}\n"
            '"730"\n'
            "{\n"
            '\t"depots"\n'
            "\t{\n"
            '\t\t"228980"\n'
            "\t\t{\n"
            '\t\t\t"sharedinstall"\t\t"1"\n'
            "\t\t}\n"
            '\t\t"branches"\n'
            "\t\t{\n"
            '\t\t\t"public"\n'
            "\t\t\t{\n"
            '\t\t\t\t"buildid"\t\t"22222"\n'
            "\t\t\t}\n"
            "\t\t}\n"
            "\t}\n"
            "}\n"
        )
        blocks = usl.extract_app_vdf_blocks(raw, {"228980", "730"})
        parsed_redist = usl.parse_vdf(blocks["228980"])
        parsed_cs = usl.parse_vdf(blocks["730"])
        self.assertEqual(
            usl.extract_branch_buildid_from_appinfo(parsed_redist["228980"], "public"),
            "11111",
        )
        self.assertEqual(
            usl.extract_branch_buildid_from_appinfo(parsed_cs["730"], "public"),
            "22222",
        )

    def test_run_steamcmd_pty_enforces_timeout_on_silent_hang(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hang_script = Path(tmp) / "hang_steamcmd.sh"
            hang_script.write_text("#!/usr/bin/env bash\nsleep 30\n", encoding="utf-8")
            hang_script.chmod(hang_script.stat().st_mode | stat.S_IXUSR)
            with self.assertRaises(TimeoutError):
                usl.run_steamcmd_pty(hang_script, ["quit"], timeout_sec=1)

    def test_fetch_buildids_raises_when_steamcmd_exits_zero_with_no_results(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_script = Path(tmp) / "empty_steamcmd.sh"
            empty_script.write_text("#!/usr/bin/env bash\necho 'FAILED (Rate Limit Exceeded)'\nexit 0\n", encoding="utf-8")
            empty_script.chmod(empty_script.stat().st_mode | stat.S_IXUSR)
            app = usl.InstalledApp(
                appid="730",
                name="CS2",
                installdir="CS2",
                local_buildid="100",
                state_flags="4",
                branch="public",
                manifest_path=Path(tmp) / "appmanifest_730.acf",
                had_platform_override=False,
            )
            with self.assertRaises(RuntimeError) as ctx:
                usl.fetch_buildids_via_steamcmd(empty_script, [app], "my_user", "windows")
            self.assertIn("Rate Limit Exceeded", str(ctx.exception))

    def test_strip_platform_override_preserves_crlf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            acf = Path(tmp) / "appmanifest_730.acf"
            acf.write_bytes(
                b'"AppState"\r\n{\r\n\t"appid"\t\t"730"\r\n'
                b'\t"UserConfig"\r\n\t{\r\n\t\t"platform_override_dest"\t\t"linux"\r\n'
                b'\t\t"platform_override_source"\t\t"windows"\r\n\t}\r\n}\r\n'
            )
            usl.strip_injected_platform_override(acf)
            raw = acf.read_bytes()
            self.assertNotIn(b"platform_override_dest", raw)
            self.assertIn(b'"AppState"\r\n{\r\n', raw)

    def test_post_update_build_verification_hotfix_and_rollback(self) -> None:
        app = usl.InstalledApp(
            appid="730",
            name="CS2",
            installdir="CS2",
            local_buildid="100",
            state_flags="4",
            branch="public",
            manifest_path=Path("/tmp/appmanifest_730.acf"),
            had_platform_override=False,
        )
        # Valve pushed hotfix 111 while expected was 110 -> should succeed
        item_hotfix = usl.CheckResult(app=app, remote_buildid="110", source="webapi", needs_update=True, reason="outdated")
        self.assertTrue(usl._is_post_update_build_ok(item_hotfix, "111"))
        self.assertFalse(usl._is_post_update_build_ok(item_hotfix, "100"))

        # Valve rolled back from 200 -> 190: staying at 200 must fail; reaching 190 succeeds
        app_rb = usl.InstalledApp(**{**app.__dict__, "local_buildid": "200"})
        item_rb = usl.CheckResult(app=app_rb, remote_buildid="190", source="steamcmd", needs_update=True, reason="rollback")
        self.assertFalse(usl._is_post_update_build_ok(item_rb, "200"))
        self.assertTrue(usl._is_post_update_build_ok(item_rb, "190"))

    def test_evaluate_updates_does_not_fallback_missing_beta_branch_to_public(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            acf = Path(tmp) / "appmanifest_730.acf"
            acf.write_text(
                '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"CS2"\n'
                '\t"installdir"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n'
                '\t"buildid"\t\t"100"\n\t"SizeOnDisk"\t\t"1024"\n}\n',
                encoding="utf-8",
            )
            app = usl.parse_manifest_file(acf)
            assert app is not None
            app.branch = "removed_beta"
            info = usl.RemoteAppInfo(
                appid="730",
                name="CS2",
                app_type="Game",
                buildid=None,
                parent_appid=None,
                is_optional_dlc=False,
                oslist=("windows",),
                dlc_depots_by_dlc={},
                source="steamcmd",
                branches=({"name": "public", "buildid": "200", "pwdrequired": False},),
            )
            with patch.object(usl, "fetch_appinfo_via_steamcmd", return_value={"730": info}) as mock_fetch:
                results = usl.evaluate_updates(
                    [app],
                    check_method="steamcmd",
                    steamcmd_bin=Path("/bin/true"),
                    steam_user="u",
                    platform="windows",
                )
            self.assertFalse(mock_fetch.call_args.kwargs.get("fallback_to_public", True))
            self.assertIsNone(results[0].remote_buildid)

    def test_auto_check_falls_back_to_webapi_and_fails_on_total_outage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steamapps = root / "SteamLibrary" / "steamapps"
            steamapps.mkdir(parents=True)
            (steamapps / "appmanifest_730.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"CS2"\n'
                '\t"installdir"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"100"\n}\n',
                encoding="utf-8",
            )
            lock_file = root / "test.lock"

            # Missing steamcmd with --check-method auto --check-only falls back to webapi
            with (
                patch.object(usl, "find_steamcmd_binary", side_effect=FileNotFoundError("not installed")),
                patch.object(usl, "fetch_buildid_via_webapi", return_value="100"),
            ):
                rc = usl.main([str(root / "SteamLibrary"), "--check-only", "--lock-file", str(lock_file)])
                self.assertEqual(rc, usl.EXIT_OK_NO_UPDATES)

            # Complete remote outage returns EXIT_ERROR rather than falsely claiming up-to-date
            with patch.object(usl, "fetch_buildid_via_webapi", return_value=None):
                rc_err = usl.main(
                    [
                        str(root / "SteamLibrary"),
                        "--check-method",
                        "webapi",
                        "--check-only",
                        "--lock-file",
                        str(lock_file),
                    ]
                )
                self.assertEqual(rc_err, usl.EXIT_ERROR)

    def test_detect_cached_steam_user_from_config_vdf_and_loginusers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            (cfg_dir / "config.vdf").write_text(
                textwrap.dedent(
                    """
                    "InstallConfigStore"
                    {
                        "Software"
                        {
                            "Valve"
                            {
                                "Steam"
                                {
                                    "Accounts"
                                    {
                                        "old_account"
                                        {
                                            "SteamID" "76561198000000001"
                                        }
                                        "cached_gamer"
                                        {
                                            "SteamID" "76561198000000002"
                                        }
                                    }
                                    "ConnectCache"
                                    {
                                        "abcd1234" "deadbeef"
                                    }
                                }
                            }
                        }
                    }
                    """
                ),
                encoding="utf-8",
            )
            (cfg_dir / "loginusers.vdf").write_text(
                textwrap.dedent(
                    """
                    "users"
                    {
                        "76561198000000001"
                        {
                            "AccountName" "old_account"
                            "MostRecent" "0"
                            "Timestamp" "1700000000"
                        }
                        "76561198000000002"
                        {
                            "AccountName" "cached_gamer"
                            "MostRecent" "1"
                            "Timestamp" "1760000000"
                        }
                    }
                    """
                ),
                encoding="utf-8",
            )

            detected = usl.detect_cached_steam_user(steamcmd_root=root, extra_config_dirs=[])
            self.assertIsNotNone(detected)
            assert detected is not None
            self.assertEqual(detected[0], "cached_gamer")
            self.assertEqual(detected[1], (cfg_dir / "config.vdf").resolve())

            # Fallback to loginusers.vdf when config.vdf has no Accounts section
            (cfg_dir / "config.vdf").unlink()
            detected_lu = usl.detect_cached_steam_user(steamcmd_root=root, extra_config_dirs=[])
            self.assertIsNotNone(detected_lu)
            assert detected_lu is not None
            self.assertEqual(detected_lu[0], "cached_gamer")
            self.assertEqual(detected_lu[1], (cfg_dir / "loginusers.vdf").resolve())

            # No cached login anywhere returns None
            (cfg_dir / "loginusers.vdf").unlink()
            self.assertIsNone(usl.detect_cached_steam_user(steamcmd_root=root, extra_config_dirs=[]))

    def test_update_reports_no_license_from_app_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"
            steamapps = lib_dir / "steamapps"
            (steamapps / "common").mkdir(parents=True)
            (steamapps / "appmanifest_4162040.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"4162040"\n\t"name"\t\t"Zenless Zone Zero"\n'
                '\t"installdir"\t\t"Zenless Zone Zero"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"26537137"\n}\n',
                encoding="utf-8",
            )
            steamcmd_root = root / "steamcmd_home"
            (steamcmd_root / "linux32").mkdir(parents=True)
            (steamcmd_root / "linux32" / "steamcmd").write_text("", encoding="utf-8")
            fake_steamcmd = steamcmd_root / "steamcmd.sh"
            fake_steamcmd.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "from pathlib import Path\n"
                "content = Path(sys.argv[2]).read_text(encoding='utf-8')\n"
                "assert 'app_license_request 4162040' in content\n"
                "print(\"Success! App '4162040' already up to date.\")\n"
                "print('App Status 4162040 \"Zenless Zone Zero\":')\n"
                "print(' - license state: no License')\n"
                "print(' - release state: released')\n",
                encoding="utf-8",
            )
            fake_steamcmd.chmod(fake_steamcmd.stat().st_mode | stat.S_IXUSR)

            app = usl.InstalledApp(
                appid="4162040",
                name="Zenless Zone Zero",
                installdir="Zenless Zone Zero",
                local_buildid="26537137",
                state_flags="4",
                branch="public",
                manifest_path=steamapps / "appmanifest_4162040.acf",
                had_platform_override=False,
            )
            outdated = [
                usl.CheckResult(
                    app=app,
                    remote_buildid="26722404",
                    source="steamcmd",
                    needs_update=True,
                    reason="buildid 26537137 -> 26722404",
                )
            ]
            succeeded, failed = usl.update_outdated_apps(
                steamcmd_bin=fake_steamcmd,
                steamcmd_root=steamcmd_root,
                steamapps_dir=steamapps,
                outdated=outdated,
                steam_user="steamuser",
                platform="windows",
                validate=False,
            )
            self.assertEqual(succeeded, [])
            self.assertEqual(len(failed), 1)
            self.assertIn("No license on 'steamuser'", failed[0][1])

    def test_install_new_appid_creates_steamapps_and_installs_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"  # does not exist yet
            steamcmd_root = root / "steamcmd_home"
            (steamcmd_root / "linux32").mkdir(parents=True)
            (steamcmd_root / "linux32" / "steamcmd").write_text("", encoding="utf-8")

            fake_steamcmd = steamcmd_root / "steamcmd.sh"
            fake_steamcmd.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "from pathlib import Path\n"
                f"steam_root = Path({str(steamcmd_root)!r})\n"
                "content = Path(sys.argv[2]).read_text(encoding='utf-8')\n"
                "if 'app_info_print 730' in content:\n"
                "    print('\"730\"\\n{\\n  \"depots\" { \"branches\" { \"public\" { \"buildid\" \"777888\" } } }\\n}')\n"
                "if 'app_update 730' in content:\n"
                "    sa = steam_root / 'steamapps'\n"
                "    (sa / 'appmanifest_730.acf').write_text(\n"
                "        '\"AppState\"\\n{\\n\\t\"appid\"\\t\\t\"730\"\\n\\t\"name\"\\t\\t\"CS2\"\\n'\n"
                "        '\\t\"installdir\"\\t\\t\"CS2\"\\n\\t\"StateFlags\"\\t\\t\"4\"\\n\\t\"buildid\"\\t\\t\"777888\"\\n}\\n',\n"
                "        encoding='utf-8',\n"
                "    )\n",
                encoding="utf-8",
            )
            fake_steamcmd.chmod(fake_steamcmd.stat().st_mode | stat.S_IXUSR)

            lock_file = root / "install.lock"
            rc = usl.main(
                [
                    str(lib_dir),
                    "--install",
                    "730",
                    "--steamcmd",
                    str(fake_steamcmd),
                    "--steam-user",
                    "my_nas_user",
                    "--check-method",
                    "steamcmd",
                    "--lock-file",
                    str(lock_file),
                ]
            )
            self.assertEqual(rc, usl.EXIT_OK_UPDATED)
            acf = usl.parse_manifest_file(lib_dir / "steamapps" / "appmanifest_730.acf")
            self.assertIsNotNone(acf)
            assert acf is not None
            self.assertEqual(acf.local_buildid, "777888")
            self.assertEqual(acf.state_flags, "4")

    def test_shared_redist_skipped_by_default_stateflags_bitmask_and_symlink_cleanup(self) -> None:
        self.assertTrue(usl.is_clean_installed_state("4"))
        self.assertTrue(usl.is_clean_installed_state("68"))
        self.assertFalse(usl.is_clean_installed_state("0"))
        self.assertFalse(usl.is_clean_installed_state("2"))
        self.assertFalse(usl.is_clean_installed_state("6"))
        self.assertFalse(usl.is_clean_installed_state("66"))
        self.assertFalse(usl.is_clean_installed_state("1028"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steamapps = root / "SteamLibrary" / "steamapps"
            (steamapps / "common").mkdir(parents=True)
            (steamapps / "appmanifest_228980.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"228980"\n\t"name"\t\t"Steamworks Common Redistributables"\n'
                '\t"installdir"\t\t"Steamworks Shared"\n\t"StateFlags"\t\t"66"\n\t"buildid"\t\t"100"\n}\n',
                encoding="utf-8",
            )
            (steamapps / "appmanifest_730.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"CS2"\n'
                '\t"installdir"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"500"\n}\n',
                encoding="utf-8",
            )

            # Default scan skips 228980; explicit include_appids targets 228980
            default_apps = usl.scan_installed_apps(steamapps)
            self.assertEqual([a.appid for a in default_apps], ["730"])
            explicit_apps = usl.scan_installed_apps(steamapps, include_appids={"228980"})
            self.assertEqual([a.appid for a in explicit_apps], ["228980"])

            # Verify pre-existing local steamcmd_root/steamapps dir is restored (no dangling symlink)
            # and StateFlags=68 (SharedOnly | FullyInstalled) passes post-update verification
            steamcmd_root = root / "steamcmd_home"
            local_sa = steamcmd_root / "steamapps"
            local_sa.mkdir(parents=True)
            (local_sa / "local_marker.txt").write_text("keep", encoding="utf-8")

            fake_steamcmd = steamcmd_root / "steamcmd.sh"
            fake_steamcmd.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "from pathlib import Path\n"
                f"sa = Path({str(steamcmd_root)!r}) / 'steamapps'\n"
                "assert sa.is_symlink()\n"
                "(sa / 'appmanifest_228980.acf').write_text(\n"
                "    '\"AppState\"\\n{\\n\\t\"appid\"\\t\\t\"228980\"\\n\\t\"name\"\\t\\t\"Steamworks Common Redistributables\"\\n'\n"
                "    '\\t\"installdir\"\\t\\t\"Steamworks Shared\"\\n\\t\"StateFlags\"\\t\\t\"68\"\\n\\t\"buildid\"\\t\\t\"200\"\\n}\\n',\n"
                "    encoding='utf-8',\n"
                ")\n",
                encoding="utf-8",
            )
            fake_steamcmd.chmod(fake_steamcmd.stat().st_mode | stat.S_IXUSR)

            outdated = [
                usl.CheckResult(
                    app=explicit_apps[0],
                    remote_buildid="200",
                    source="steamcmd",
                    needs_update=True,
                    reason="StateFlags=66",
                )
            ]
            succeeded, failed = usl.update_outdated_apps(
                steamcmd_bin=fake_steamcmd,
                steamcmd_root=steamcmd_root,
                steamapps_dir=steamapps,
                outdated=outdated,
                steam_user="steamuser",
                platform="windows",
                validate=False,
            )
            self.assertEqual(len(succeeded), 1)
            self.assertEqual(failed, [])
            self.assertFalse((steamcmd_root / "steamapps").is_symlink())
            self.assertTrue((steamcmd_root / "steamapps" / "local_marker.txt").is_file())
            self.assertEqual(list(steamcmd_root.glob("steamapps.bak.*")), [])

    def test_patch_manifest_user_config_preserves_crlf_and_creates_section_if_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Existing UserConfig with CRLF; MountedConfig must stay untouched
            acf1 = root / "appmanifest_570.acf"
            acf1.write_bytes(
                b'"AppState"\r\n'
                b"{\r\n"
                b'\t"appid"\t\t"570"\r\n'
                b'\t"name"\t\t"Dota 2"\r\n'
                b'\t"StateFlags"\t\t"4"\r\n'
                b'\t"UserConfig"\r\n'
                b"\t{\r\n"
                b'\t\t"language"\t\t"english"\r\n'
                b'\t\t"DisabledDLC"\t\t"476580"\r\n'
                b"\t}\r\n"
                b'\t"MountedConfig"\r\n'
                b"\t{\r\n"
                b'\t\t"language"\t\t"english"\r\n'
                b"\t}\r\n"
                b"}\r\n"
            )
            changed = usl.patch_manifest_user_config(
                acf1, {"optionaldlc": "476580", "DisabledDLC": None}
            )
            self.assertTrue(changed)
            raw_bytes = acf1.read_bytes()
            self.assertIn(b"\r\n", raw_bytes)
            parsed = usl.parse_manifest_file(acf1)
            assert parsed is not None
            self.assertEqual(parsed.user_optional_dlcs, ("476580",))
            self.assertEqual(parsed.mounted_optional_dlcs, ())
            self.assertEqual(parsed.disabled_dlcs, ())

            # 2) Manifest without UserConfig gets a new UserConfig block cleanly
            acf2 = root / "appmanifest_730.acf"
            acf2.write_text(
                '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n}\n',
                encoding="utf-8",
            )
            changed2 = usl.patch_manifest_user_config(acf2, {"optionaldlc": "313250,476580"})
            self.assertTrue(changed2)
            parsed2 = usl.parse_manifest_file(acf2)
            assert parsed2 is not None
            self.assertEqual(parsed2.user_optional_dlcs, ("313250", "476580"))

    def test_install_optional_dlc_for_installed_parent_and_auto_validate_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"
            steamapps = lib_dir / "steamapps"
            (steamapps / "common").mkdir(parents=True)

            # Installed Dota 2 (570) already up-to-date on build 27217480, no Vulkan DLC yet
            acf_570_path = steamapps / "appmanifest_570.acf"
            acf_570_path.write_bytes(
                b'"AppState"\r\n'
                b"{\r\n"
                b'\t"appid"\t\t"570"\r\n'
                b'\t"name"\t\t"Dota 2"\r\n'
                b'\t"installdir"\t\t"dota 2 beta"\r\n'
                b'\t"StateFlags"\t\t"4"\r\n'
                b'\t"buildid"\t\t"27217480"\r\n'
                b'\t"InstalledDepots"\r\n'
                b"\t{\r\n"
                b'\t\t"373301"\r\n'
                b"\t\t{\r\n"
                b'\t\t\t"manifest"\t\t"1111111111111"\r\n'
                b"\t\t}\r\n"
                b"\t}\r\n"
                b'\t"UserConfig"\r\n'
                b"\t{\r\n"
                b'\t\t"language"\t\t"english"\r\n'
                b"\t}\r\n"
                b'\t"MountedConfig"\r\n'
                b"\t{\r\n"
                b'\t\t"language"\t\t"english"\r\n'
                b"\t}\r\n"
                b"}\r\n"
            )

            steamcmd_root = root / "steamcmd_home"
            (steamcmd_root / "linux32").mkdir(parents=True)
            (steamcmd_root / "linux32" / "steamcmd").write_text("", encoding="utf-8")
            log_file = root / "steamcmd_calls.log"

            fake_steamcmd = steamcmd_root / "steamcmd.sh"
            mock_code = (
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "from pathlib import Path\n"
                f"steam_root = Path({str(steamcmd_root)!r})\n"
                f"call_log = Path({str(log_file)!r})\n"
                "content = Path(sys.argv[2]).read_text(encoding='utf-8')\n"
                "with call_log.open('a', encoding='utf-8') as fp:\n"
                "    fp.write('=== CALL ===\\n' + content + '\\n')\n"
                "if 'app_info_print 476580' in content:\n"
                "    print('\"476580\"')\n"
                "    print('{')\n"
                "    print('  \"common\" { \"name\" \"Dota 2 - Vulkan support\" \"type\" \"DLC\" \"parent\" \"570\" \"oslist\" \"windows\" }')\n"
                "    print('  \"extended\" { \"dlcforappid\" \"570\" \"optionaldlc\" \"1\" }')\n"
                "    print('}')\n"
                "if 'app_info_print 570' in content:\n"
                "    print('\"570\"')\n"
                "    print('{')\n"
                "    print('  \"common\" { \"name\" \"Dota 2\" \"type\" \"Game\" }')\n"
                "    print('  \"depots\" {')\n"
                "    print('    \"401535\" { \"dlcappid\" \"476580\" \"config\" { \"oslist\" \"windows\" } \"manifests\" { \"public\" { \"gid\" \"9001\" } } }')\n"
                "    print('    \"401536\" { \"dlcappid\" \"476580\" \"config\" { \"oslist\" \"windows\" \"osarch\" \"64\" } \"manifests\" { \"public\" { \"gid\" \"9002\" } } }')\n"
                "    print('    \"401537\" { \"dlcappid\" \"476580\" \"config\" { \"oslist\" \"linux\" } \"manifests\" { \"public\" { \"gid\" \"9003\" } } }')\n"
                "    print('    \"branches\" { \"public\" { \"buildid\" \"27217480\" } }')\n"
                "    print('  }')\n"
                "    print('}')\n"
                "if 'app_update' in content:\n"
                "    assert 'app_update 476580' not in content, 'must never app_update DLC directly'\n"
                "    assert 'app_license_request 476580' in content\n"
                "    assert 'app_license_request 570' in content\n"
                "    assert 'app_set_config 570 optionaldlc 476580' in content\n"
                "    print('App Status 476580 \"Dota 2 - Vulkan support\":')\n"
                "    print(' - license state: Subscribed,Free,Permanent,Legacy Free Sub')\n"
                "    sa = steam_root / 'steamapps'\n"
                "    if 'app_update 570 validate' in content:\n"
                "        (sa / 'appmanifest_570.acf').write_bytes(\n"
                "            b'\"AppState\"\\r\\n{\\r\\n\\t\"appid\"\\t\\t\"570\"\\r\\n\\t\"name\"\\t\\t\"Dota 2\"\\r\\n'\n"
                "            b'\\t\"installdir\"\\t\\t\"dota 2 beta\"\\r\\n\\t\"StateFlags\"\\t\\t\"4\"\\r\\n\\t\"buildid\"\\t\\t\"27217480\"\\r\\n'\n"
                "            b'\\t\"InstalledDepots\"\\r\\n\\t{\\r\\n\\t\\t\"373301\"\\r\\n\\t\\t{\\r\\n\\t\\t\\t\"manifest\"\\t\\t\"1111111111111\"\\r\\n\\t\\t}\\r\\n'\n"
                "            b'\\t\\t\"401535\"\\r\\n\\t\\t{\\r\\n\\t\\t\\t\"manifest\"\\t\\t\"9001\"\\r\\n\\t\\t\\t\"dlcappid\"\\t\\t\"476580\"\\r\\n\\t\\t}\\r\\n'\n"
                "            b'\\t\\t\"401536\"\\r\\n\\t\\t{\\r\\n\\t\\t\\t\"manifest\"\\t\\t\"9002\"\\r\\n\\t\\t\\t\"dlcappid\"\\t\\t\"476580\"\\r\\n\\t\\t}\\r\\n\\t}\\r\\n'\n"
                "            b'\\t\"UserConfig\"\\r\\n\\t{\\r\\n\\t\\t\"language\"\\t\\t\"english\"\\r\\n\\t\\t\"optionaldlc\"\\t\\t\"476580\"\\r\\n'\n"
                "            b'\\t\\t\"platform_override_dest\"\\t\\t\"linux\"\\r\\n\\t\\t\"platform_override_source\"\\t\\t\"windows\"\\r\\n\\t}\\r\\n'\n"
                "            b'\\t\"MountedConfig\"\\r\\n\\t{\\r\\n\\t\\t\"language\"\\t\\t\"english\"\\r\\n\\t\\t\"optionaldlc\"\\t\\t\"476580\"\\r\\n\\t}\\r\\n}\\r\\n'\n"
                "        )\n"
                "    else:\n"
                "        # Simulate SteamCMD skipping optionaldlc without validate on pass 1\n"
                "        print(\"Success! App '570' already up to date.\")\n"
            )
            fake_steamcmd.write_text(mock_code, encoding="utf-8")
            fake_steamcmd.chmod(fake_steamcmd.stat().st_mode | stat.S_IXUSR)

            lock_file = root / "dlc.lock"
            rc = usl.main(
                [
                    str(lib_dir),
                    "--install",
                    "476580",
                    "--steamcmd",
                    str(fake_steamcmd),
                    "--steam-user",
                    "steamuser",
                    "--check-method",
                    "steamcmd",
                    "--lock-file",
                    str(lock_file),
                ]
            )
            self.assertEqual(rc, usl.EXIT_OK_UPDATED)

            # Verify manifest has Vulkan DLC mounted & depots installed, and platform_override stripped
            acf_raw = acf_570_path.read_text(encoding="utf-8")
            self.assertNotIn("platform_override_dest", acf_raw)
            parsed = usl.parse_manifest_file(acf_570_path)
            assert parsed is not None
            self.assertEqual(parsed.user_optional_dlcs, ("476580",))
            self.assertEqual(parsed.mounted_optional_dlcs, ("476580",))
            self.assertIn("476580", parsed.installed_dlc_appids)
            self.assertIn("401535", parsed.installed_depots)
            self.assertIn("401536", parsed.installed_depots)

            # Verify pass 1 ran without validate and auto-retried pass 2 with validate
            calls_text = log_file.read_text(encoding="utf-8")
            self.assertIn("app_update 570\n", calls_text)
            self.assertIn("app_update 570 validate\n", calls_text)

            # Running --install 476580 a second time sees DLC already installed -> no app_update!
            log_file.write_text("", encoding="utf-8")
            rc2 = usl.main(
                [
                    str(lib_dir),
                    "--install",
                    "476580",
                    "--steamcmd",
                    str(fake_steamcmd),
                    "--steam-user",
                    "steamuser",
                    "--check-method",
                    "steamcmd",
                    "--lock-file",
                    str(lock_file),
                ]
            )
            self.assertEqual(rc2, usl.EXIT_OK_NO_UPDATES)
            self.assertNotIn("app_update", log_file.read_text(encoding="utf-8"))

    def test_install_optional_dlc_merges_existing_optionaldlc_and_clears_disabled_dlc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"
            steamapps = lib_dir / "steamapps"
            (steamapps / "common").mkdir(parents=True)

            acf_570_path = steamapps / "appmanifest_570.acf"
            acf_570_path.write_text(
                '"AppState"\n{\n\t"appid"\t\t"570"\n\t"name"\t\t"Dota 2"\n'
                '\t"installdir"\t\t"dota 2 beta"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"27217480"\n'
                '\t"UserConfig"\n\t{\n\t\t"language"\t\t"english"\n'
                '\t\t"optionaldlc"\t\t"313250"\n\t\t"DisabledDLC"\t\t"476580,999000"\n\t}\n'
                '\t"MountedConfig"\n\t{\n\t\t"language"\t\t"english"\n\t\t"optionaldlc"\t\t"313250"\n\t}\n}\n',
                encoding="utf-8",
            )

            steamcmd_root = root / "steamcmd_home"
            (steamcmd_root / "linux32").mkdir(parents=True)
            (steamcmd_root / "linux32" / "steamcmd").write_text("", encoding="utf-8")
            fake_steamcmd = steamcmd_root / "steamcmd.sh"
            fake_steamcmd.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "from pathlib import Path\n"
                f"steam_root = Path({str(steamcmd_root)!r})\n"
                "content = Path(sys.argv[2]).read_text(encoding='utf-8')\n"
                "if 'app_info_print 476580' in content:\n"
                "    print('\"476580\"\\n{\\n  \"common\" { \"name\" \"Dota 2 - Vulkan support\" \"type\" \"DLC\" \"parent\" \"570\" \"oslist\" \"windows\" }\\n  \"extended\" { \"dlcforappid\" \"570\" \"optionaldlc\" \"1\" }\\n}')\n"
                "if 'app_info_print 570' in content:\n"
                "    print('\"570\"\\n{\\n  \"depots\" { \"401535\" { \"dlcappid\" \"476580\" \"config\" { \"oslist\" \"windows\" } } \"branches\" { \"public\" { \"buildid\" \"27217480\" } } }\\n}')\n"
                "if 'app_update 570' in content:\n"
                "    assert 'app_set_config 570 optionaldlc 313250,476580' in content\n"
                "    assert 'app_set_config 570 DisabledDLC 999000' in content\n"
                "    assert 'validate' not in content\n"
                "    sa = steam_root / 'steamapps'\n"
                "    (sa / 'appmanifest_570.acf').write_text(\n"
                "        '\"AppState\"\\n{\\n\\t\"appid\"\\t\\t\"570\"\\n\\t\"name\"\\t\\t\"Dota 2\"\\n'\n"
                "        '\\t\"installdir\"\\t\\t\"dota 2 beta\"\\n\\t\"StateFlags\"\\t\\t\"4\"\\n\\t\"buildid\"\\t\\t\"27217480\"\\n'\n"
                "        '\\t\"InstalledDepots\"\\n\\t{\\n\\t\\t\"401535\"\\n\\t\\t{\\n\\t\\t\\t\"manifest\"\\t\\t\"9001\"\\n\\t\\t\\t\"dlcappid\"\\t\\t\"476580\"\\n\\t\\t}\\n\\t}\\n'\n"
                "        '\\t\"UserConfig\"\\n\\t{\\n\\t\\t\"language\"\\t\\t\"english\"\\n\\t\\t\"optionaldlc\"\\t\\t\"313250,476580\"\\n\\t\\t\"DisabledDLC\"\\t\\t\"999000\"\\n\\t}\\n'\n"
                "        '\\t\"MountedConfig\"\\n\\t{\\n\\t\\t\"language\"\\t\\t\"english\"\\n\\t\\t\"optionaldlc\"\\t\\t\"313250,476580\"\\n\\t\\t\"DisabledDLC\"\\t\\t\"999000\"\\n\\t}\\n}\\n',\n"
                "        encoding='utf-8',\n"
                "    )\n",
                encoding="utf-8",
            )
            fake_steamcmd.chmod(fake_steamcmd.stat().st_mode | stat.S_IXUSR)

            rc = usl.main(
                [
                    str(lib_dir),
                    "--install",
                    "476580",
                    "--steamcmd",
                    str(fake_steamcmd),
                    "--steam-user",
                    "steamuser",
                    "--check-method",
                    "steamcmd",
                    "--lock-file",
                    str(root / "merge.lock"),
                ]
            )
            self.assertEqual(rc, usl.EXIT_OK_UPDATED)
            parsed = usl.parse_manifest_file(acf_570_path)
            assert parsed is not None
            self.assertEqual(parsed.user_optional_dlcs, ("313250", "476580"))
            self.assertEqual(parsed.disabled_dlcs, ("999000",))

    def test_install_dlc_no_license_fails_cleanly_and_reverts_user_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"
            steamapps = lib_dir / "steamapps"
            (steamapps / "common").mkdir(parents=True)

            acf_570_path = steamapps / "appmanifest_570.acf"
            acf_570_path.write_text(
                '"AppState"\n{\n\t"appid"\t\t"570"\n\t"name"\t\t"Dota 2"\n'
                '\t"installdir"\t\t"dota 2 beta"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"27217480"\n'
                '\t"UserConfig"\n\t{\n\t\t"language"\t\t"english"\n\t\t"optionaldlc"\t\t"313250"\n\t}\n'
                '\t"MountedConfig"\n\t{\n\t\t"language"\t\t"english"\n\t\t"optionaldlc"\t\t"313250"\n\t}\n}\n',
                encoding="utf-8",
            )

            steamcmd_root = root / "steamcmd_home"
            (steamcmd_root / "linux32").mkdir(parents=True)
            (steamcmd_root / "linux32" / "steamcmd").write_text("", encoding="utf-8")
            update_count_file = root / "update_count.txt"
            fake_steamcmd = steamcmd_root / "steamcmd.sh"
            fake_steamcmd.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "from pathlib import Path\n"
                f"cnt_file = Path({str(update_count_file)!r})\n"
                "content = Path(sys.argv[2]).read_text(encoding='utf-8')\n"
                "if 'app_info_print 476580' in content:\n"
                "    print('\"476580\"\\n{\\n  \"common\" { \"name\" \"Paid DLC\" \"type\" \"DLC\" \"parent\" \"570\" \"oslist\" \"windows\" }\\n  \"extended\" { \"dlcforappid\" \"570\" \"optionaldlc\" \"1\" }\\n}')\n"
                "if 'app_info_print 570' in content:\n"
                "    print('\"570\"\\n{\\n  \"depots\" { \"401535\" { \"dlcappid\" \"476580\" \"config\" { \"oslist\" \"windows\" } } \"branches\" { \"public\" { \"buildid\" \"27217480\" } } }\\n}')\n"
                "if 'app_update 570' in content:\n"
                "    n = int(cnt_file.read_text()) if cnt_file.exists() else 0\n"
                "    cnt_file.write_text(str(n + 1))\n"
                "    print(\"Success! App '570' already up to date.\")\n"
                "    print('App Status 476580 \"Paid DLC\":')\n"
                "    print(' - license state: no License')\n",
                encoding="utf-8",
            )
            fake_steamcmd.chmod(fake_steamcmd.stat().st_mode | stat.S_IXUSR)

            rc = usl.main(
                [
                    str(lib_dir),
                    "--install",
                    "476580",
                    "--steamcmd",
                    str(fake_steamcmd),
                    "--steam-user",
                    "steamuser",
                    "--check-method",
                    "steamcmd",
                    "--lock-file",
                    str(root / "nolic.lock"),
                ]
            )
            self.assertEqual(rc, usl.EXIT_ERROR)
            # Must NOT trigger pass 2 validate retry when DLC has no license
            self.assertEqual(update_count_file.read_text(encoding="utf-8"), "1")
            # Pre-patched optionaldlc must be reverted cleanly back to original ("313250",)
            parsed = usl.parse_manifest_file(acf_570_path)
            assert parsed is not None
            self.assertEqual(parsed.user_optional_dlcs, ("313250",))

    def test_install_dlc_installs_missing_parent_and_rejects_unsupported_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"
            steamcmd_root = root / "steamcmd_home"
            (steamcmd_root / "linux32").mkdir(parents=True)
            (steamcmd_root / "linux32" / "steamcmd").write_text("", encoding="utf-8")

            fake_steamcmd = steamcmd_root / "steamcmd.sh"
            fake_steamcmd.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "from pathlib import Path\n"
                f"steam_root = Path({str(steamcmd_root)!r})\n"
                "content = Path(sys.argv[2]).read_text(encoding='utf-8')\n"
                "if 'app_info_print 476580' in content:\n"
                "    print('\"476580\"\\n{\\n  \"common\" { \"name\" \"Dota 2 - Vulkan support\" \"type\" \"DLC\" \"parent\" \"570\" \"oslist\" \"windows\" }\\n  \"extended\" { \"dlcforappid\" \"570\" \"optionaldlc\" \"1\" }\\n}')\n"
                "if 'app_info_print 999888' in content:\n"
                "    print('\"999888\"\\n{\\n  \"common\" { \"name\" \"Linux Only Pack\" \"type\" \"DLC\" \"parent\" \"570\" \"oslist\" \"linux\" }\\n  \"extended\" { \"dlcforappid\" \"570\" \"optionaldlc\" \"1\" }\\n}')\n"
                "if 'app_info_print 570' in content:\n"
                "    print('\"570\"\\n{\\n  \"common\" { \"name\" \"Dota 2\" \"type\" \"Game\" }\\n  \"depots\" { \"401535\" { \"dlcappid\" \"476580\" \"config\" { \"oslist\" \"windows\" } } \"branches\" { \"public\" { \"buildid\" \"27217480\" } } }\\n}')\n"
                "if 'app_update 570' in content:\n"
                "    assert 'app_set_config 570 optionaldlc 476580' in content\n"
                "    sa = steam_root / 'steamapps'\n"
                "    (sa / 'appmanifest_570.acf').write_text(\n"
                "        '\"AppState\"\\n{\\n\\t\"appid\"\\t\\t\"570\"\\n\\t\"name\"\\t\\t\"Dota 2\"\\n'\n"
                "        '\\t\"installdir\"\\t\\t\"dota 2 beta\"\\n\\t\"StateFlags\"\\t\\t\"4\"\\n\\t\"buildid\"\\t\\t\"27217480\"\\n'\n"
                "        '\\t\"InstalledDepots\"\\n\\t{\\n\\t\\t\"401535\"\\n\\t\\t{\\n\\t\\t\\t\"manifest\"\\t\\t\"9001\"\\n\\t\\t\\t\"dlcappid\"\\t\\t\"476580\"\\n\\t\\t}\\n\\t}\\n'\n"
                "        '\\t\"UserConfig\"\\n\\t{\\n\\t\\t\"optionaldlc\"\\t\\t\"476580\"\\n\\t}\\n'\n"
                "        '\\t\"MountedConfig\"\\n\\t{\\n\\t\\t\"optionaldlc\"\\t\\t\"476580\"\\n\\t}\\n}\\n',\n"
                "        encoding='utf-8',\n"
                "    )\n",
                encoding="utf-8",
            )
            fake_steamcmd.chmod(fake_steamcmd.stat().st_mode | stat.S_IXUSR)

            # A) Linux-only DLC on --platform windows fails cleanly before app_update
            rc_bad_os = usl.main(
                [
                    str(lib_dir),
                    "--install",
                    "999888",
                    "--platform",
                    "windows",
                    "--steamcmd",
                    str(fake_steamcmd),
                    "--steam-user",
                    "steamuser",
                    "--check-method",
                    "steamcmd",
                    "--lock-file",
                    str(root / "os.lock"),
                ]
            )
            self.assertEqual(rc_bad_os, usl.EXIT_ERROR)
            self.assertFalse((lib_dir / "steamapps" / "appmanifest_570.acf").exists())

            # B) Installing 476580 into empty library installs parent 570 + optional DLC 476580
            rc_fresh = usl.main(
                [
                    str(lib_dir),
                    "--install",
                    "476580",
                    "--platform",
                    "windows",
                    "--steamcmd",
                    str(fake_steamcmd),
                    "--steam-user",
                    "steamuser",
                    "--check-method",
                    "steamcmd",
                    "--lock-file",
                    str(root / "fresh.lock"),
                ]
            )
            self.assertEqual(rc_fresh, usl.EXIT_OK_UPDATED)
            parsed = usl.parse_manifest_file(lib_dir / "steamapps" / "appmanifest_570.acf")
            assert parsed is not None
            self.assertEqual(parsed.appid, "570")
            self.assertEqual(parsed.mounted_optional_dlcs, ("476580",))
            self.assertIn("476580", parsed.installed_dlc_appids)

    def test_build_arg_parser_reads_dotenv_and_env_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dot_env = Path(tmpdir) / ".env"
            dot_env.write_text(
                'STEAM_USER="dotenv_steam"\nSTEAM_LIBRARY_PATH=/mnt/test/SteamLibrary\n'
                "STEAM_DOWNLOAD_STAGING=/mnt/steam-staging\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"NAS_ENV_FILE": str(dot_env)}, clear=False):
                os.environ.pop("STEAM_USER", None)
                os.environ.pop("STEAM_LIBRARY_PATH", None)
                os.environ.pop("STEAM_DOWNLOAD_STAGING", None)
                args_dotenv = usl.build_arg_parser().parse_args([])
                self.assertEqual(args_dotenv.steam_user, "dotenv_steam")
                self.assertEqual(args_dotenv.library_path, "/mnt/test/SteamLibrary")
                self.assertEqual(args_dotenv.download_staging, "/mnt/steam-staging")

                os.environ["STEAM_USER"] = "process_steam"
                os.environ["STEAM_DOWNLOAD_STAGING"] = "/mnt/override-staging"
                args_env = usl.build_arg_parser().parse_args([])
                self.assertEqual(args_env.steam_user, "process_steam")
                self.assertEqual(args_env.download_staging, "/mnt/override-staging")

            with patch.dict(os.environ, {"NAS_ENV_FILE": ""}, clear=False):
                os.environ.pop("STEAM_USER", None)
                os.environ.pop("STEAM_DOWNLOAD_STAGING", None)
                args_none = usl.build_arg_parser().parse_args(["/tmp/lib"])
                self.assertEqual(args_none.steam_user, "auto")
                self.assertIsNone(args_none.download_staging)

    def test_size_on_disk_and_safe_uninstall_app(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"
            steamapps = lib_dir / "steamapps"
            common = steamapps / "common"
            (common / "CS2").mkdir(parents=True)
            (common / "CS2" / "cs2.exe").write_text("exe", encoding="utf-8")
            (common / "KeepGame").mkdir(parents=True)
            (common / "SharedGame").mkdir(parents=True)

            # Staging / workshop artifacts for 730
            (steamapps / "downloading" / "730").mkdir(parents=True)
            (steamapps / "downloading" / "state_730_1.patch").write_text("p", encoding="utf-8")
            (steamapps / "temp" / "730").mkdir(parents=True)
            (steamapps / "shadercache" / "730").mkdir(parents=True)
            (steamapps / "workshop" / "content" / "730").mkdir(parents=True)
            (steamapps / "workshop" / "appworkshop_730.acf").write_text("ws", encoding="utf-8")

            acf_730 = steamapps / "appmanifest_730.acf"
            acf_730.write_text(
                '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"Counter-Strike 2"\n'
                '\t"installdir"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"100"\n'
                '\t"SizeOnDisk"\t\t"38654705664"\n}\n',
                encoding="utf-8",
            )
            (steamapps / "appmanifest_570.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"570"\n\t"name"\t\t"Keep Game"\n'
                '\t"installdir"\t\t"KeepGame"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"200"\n}\n',
                encoding="utf-8",
            )
            (steamapps / "appmanifest_101.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"101"\n\t"name"\t\t"Shared One"\n'
                '\t"installdir"\t\t"SharedGame"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"1"\n}\n',
                encoding="utf-8",
            )
            (steamapps / "appmanifest_102.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"102"\n\t"name"\t\t"Shared Two"\n'
                '\t"installdir"\t\t"SharedGame"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"1"\n}\n',
                encoding="utf-8",
            )
            (steamapps / "appmanifest_228980.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"228980"\n\t"name"\t\t"Steamworks Common Redistributables"\n'
                '\t"installdir"\t\t"Steamworks Shared"\n\t"StateFlags"\t\t"4"\n}\n',
                encoding="utf-8",
            )

            parsed_730 = usl.parse_manifest_file(acf_730)
            assert parsed_730 is not None
            self.assertEqual(parsed_730.size_on_disk, 38654705664)

            # 1. Shared installdir preserved when uninstalling 101
            shared_res = usl.uninstall_app(steamapps, "101")
            self.assertTrue(shared_res["shared_installdir"])
            self.assertFalse(shared_res["removed_game_dir"])
            self.assertFalse((steamapps / "appmanifest_101.acf").exists())
            self.assertTrue((common / "SharedGame").is_dir())

            # 2. Normal uninstall via CLI removes manifest, unshared game dir, and staging
            rc = usl.main(
                [str(lib_dir), "--uninstall", "730", "--lock-file", str(root / "u.lock")]
            )
            self.assertEqual(rc, usl.EXIT_OK_UPDATED)
            self.assertFalse(acf_730.exists())
            self.assertFalse((common / "CS2").exists())
            self.assertFalse((steamapps / "downloading" / "730").exists())
            self.assertFalse((steamapps / "downloading" / "state_730_1.patch").exists())
            self.assertFalse((steamapps / "temp" / "730").exists())
            self.assertFalse((steamapps / "shadercache" / "730").exists())
            self.assertFalse((steamapps / "workshop" / "content" / "730").exists())
            self.assertFalse((steamapps / "workshop" / "appworkshop_730.acf").exists())
            self.assertTrue((common / "KeepGame").is_dir())

            # 3. Refuses Steamworks Common Redistributables (228980) and unsafe paths
            with self.assertRaises(ValueError):
                usl.uninstall_app(steamapps, "228980")

            (steamapps / "appmanifest_999.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"999"\n\t"name"\t\t"Bad"\n'
                '\t"installdir"\t\t"../outside"\n\t"StateFlags"\t\t"4"\n}\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                usl.uninstall_app(steamapps, "999")
            self.assertTrue((steamapps / "appmanifest_999.acf").exists())

            # 4. A failure while removing the game dir keeps the manifest registered
            (common / "LinkedGame").symlink_to(common / "KeepGame", target_is_directory=True)
            (steamapps / "appmanifest_998.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"998"\n\t"name"\t\t"Linked"\n'
                '\t"installdir"\t\t"LinkedGame"\n\t"StateFlags"\t\t"4"\n}\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                usl.uninstall_app(steamapps, "998")
            self.assertTrue((steamapps / "appmanifest_998.acf").exists())

    def test_download_staging_redirects_and_cleans_after_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steamapps = root / "ntfs" / "SteamLibrary" / "steamapps"
            steamapps.mkdir(parents=True)
            (steamapps / "downloading").mkdir()
            (steamapps / "temp").mkdir()
            staging = root / "ext4" / "steam-staging"

            ctl = usl.DownloadStaging(steamapps, staging)
            ctl.prepare()
            self.assertTrue((steamapps / "downloading").is_symlink())
            self.assertTrue((steamapps / "temp").is_symlink())
            self.assertEqual(
                (steamapps / "downloading").resolve(),
                (staging / "downloading").resolve(),
            )

            ctl.finalize(success=True)
            self.assertFalse((steamapps / "downloading").is_symlink())
            self.assertFalse((steamapps / "temp").is_symlink())
            self.assertTrue((steamapps / "downloading").is_dir())
            self.assertTrue((steamapps / "temp").is_dir())
            self.assertFalse(staging.exists())

    def test_download_staging_keeps_partial_data_on_failure_and_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steamapps = root / "SteamLibrary" / "steamapps"
            steamapps.mkdir(parents=True)
            (steamapps / "downloading").mkdir()
            (steamapps / "temp").mkdir()
            staging = root / "ext4" / "steam-staging"

            ctl = usl.DownloadStaging(steamapps, staging)
            ctl.prepare()
            chunk = staging / "downloading" / "4125930" / "chunk.bin"
            chunk.parent.mkdir(parents=True)
            chunk.write_text("partial", encoding="utf-8")
            ctl.finalize(success=False)

            # Staged data stays on ext4, but the NTFS library is restored to a
            # normal real directory so Windows clients never see the symlink.
            self.assertFalse((steamapps / "downloading").is_symlink())
            self.assertTrue((steamapps / "downloading").is_dir())
            self.assertTrue(chunk.is_file())
            self.assertTrue((staging / "downloading").is_dir())

            # The next run re-links the same staging root and can resume.
            ctl2 = usl.DownloadStaging(steamapps, staging)
            ctl2.prepare()
            self.assertTrue((steamapps / "downloading").is_symlink())
            self.assertEqual(
                (steamapps / "downloading" / "4125930" / "chunk.bin").read_text(
                    encoding="utf-8"
                ),
                "partial",
            )

            other = staging / "downloading" / "99999" / "chunk.bin"
            other.parent.mkdir(parents=True)
            other.write_text("other-app", encoding="utf-8")
            ctl2.finalize(success=True, appids=["4125930"])
            self.assertFalse((staging / "downloading" / "4125930").exists())
            self.assertTrue(other.is_file())
            self.assertFalse((steamapps / "downloading").is_symlink())

            ctl2.prepare()
            shutil.rmtree(staging / "downloading" / "99999")
            ctl2.finalize(success=True, appids=["4125930"])
            self.assertFalse((steamapps / "downloading").is_symlink())
            self.assertFalse(staging.exists())

    def test_download_staging_cleans_succeeded_apps_on_partial_batch_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steamapps = root / "SteamLibrary" / "steamapps"
            (steamapps / "downloading").mkdir(parents=True)
            (steamapps / "temp").mkdir()
            staging = root / "ext4" / "steam-staging"
            ctl = usl.DownloadStaging(steamapps, staging)
            ctl.prepare()
            ok_dir = staging / "downloading" / "730"
            fail_dir = staging / "downloading" / "570"
            ok_dir.mkdir(parents=True)
            fail_dir.mkdir(parents=True)
            (ok_dir / "chunk.bin").write_text("done", encoding="utf-8")
            (fail_dir / "chunk.bin").write_text("partial", encoding="utf-8")
            ctl.finalize(success=False, appids=["730"])
            self.assertFalse(ok_dir.exists())
            self.assertTrue((fail_dir / "chunk.bin").is_file())
            self.assertFalse((steamapps / "downloading").is_symlink())
            self.assertTrue((steamapps / "downloading").is_dir())

    def test_download_staging_migration_rolls_back_on_mid_move_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "downloading"
            dst = root / "staging" / "downloading"
            (src / "a").mkdir(parents=True)
            (src / "b").mkdir()
            (src / "a" / "data.bin").write_text("A", encoding="utf-8")
            (src / "b" / "data.bin").write_text("B", encoding="utf-8")
            (dst / "b").mkdir(parents=True)
            (dst / "b" / "existing.bin").write_text("X", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                usl.DownloadStaging._migrate_existing(src, dst)
            self.assertTrue((src / "a" / "data.bin").is_file())
            self.assertTrue((src / "b" / "data.bin").is_file())

    def test_download_staging_migrates_existing_partial_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steamapps = root / "SteamLibrary" / "steamapps"
            steamapps.mkdir(parents=True)
            (steamapps / "downloading" / "730").mkdir(parents=True)
            (steamapps / "downloading" / "730" / "chunk.bin").write_text(
                "on-ntfs", encoding="utf-8"
            )
            (steamapps / "temp").mkdir()
            staging = root / "ext4" / "steam-staging"

            ctl = usl.DownloadStaging(steamapps, staging)
            ctl.prepare()
            self.assertTrue((steamapps / "downloading").is_symlink())
            self.assertEqual(
                (staging / "downloading" / "730" / "chunk.bin").read_text(encoding="utf-8"),
                "on-ntfs",
            )

    def test_download_staging_rejects_foreign_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steamapps = root / "SteamLibrary" / "steamapps"
            steamapps.mkdir(parents=True)
            (steamapps / "temp").mkdir()
            other = root / "elsewhere"
            other.mkdir()
            (steamapps / "downloading").symlink_to(other, target_is_directory=True)

            ctl = usl.DownloadStaging(steamapps, root / "ext4" / "steam-staging")
            with self.assertRaises(RuntimeError):
                ctl.prepare()
            self.assertEqual((steamapps / "downloading").resolve(), other.resolve())

    def test_uninstall_cleans_symlinked_download_staging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steamapps = root / "SteamLibrary" / "steamapps"
            (steamapps / "common" / "CS2").mkdir(parents=True)
            (steamapps / "appmanifest_730.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"CS2"\n'
                '\t"installdir"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"100"\n}\n',
                encoding="utf-8",
            )
            ext = root / "ext4" / "downloading"
            (ext / "730").mkdir(parents=True)
            (ext / "730" / "chunk.bin").write_text("x", encoding="utf-8")
            (ext / "state_730_1.patch").write_text("p", encoding="utf-8")
            (steamapps / "downloading").symlink_to(ext, target_is_directory=True)
            (steamapps / "temp").mkdir()

            summary = usl.uninstall_app(steamapps, "730", staging_root=root / "ext4")
            self.assertEqual(summary["appid"], "730")
            self.assertFalse((ext / "730").exists())
            self.assertFalse((ext / "state_730_1.patch").exists())
            self.assertFalse((steamapps / "common" / "CS2").exists())
            # Uninstall must not break the active staging redirection.
            self.assertTrue((steamapps / "downloading").is_symlink())

    def test_uninstall_does_not_follow_staging_symlink_without_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steamapps = root / "SteamLibrary" / "steamapps"
            (steamapps / "common" / "CS2").mkdir(parents=True)
            (steamapps / "appmanifest_730.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"CS2"\n'
                '\t"installdir"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"100"\n}\n',
                encoding="utf-8",
            )
            ext = root / "ext4" / "downloading"
            (ext / "730").mkdir(parents=True)
            (ext / "730" / "chunk.bin").write_text("x", encoding="utf-8")
            (steamapps / "downloading").symlink_to(ext, target_is_directory=True)
            (steamapps / "temp").mkdir()

            # Without an explicit staging root, external symlinks are not followed.
            usl.uninstall_app(steamapps, "730")
            self.assertTrue((ext / "730" / "chunk.bin").is_file())
            self.assertFalse((steamapps / "common" / "CS2").exists())

    def test_main_uses_download_staging_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"
            steamapps = lib_dir / "steamapps"
            steamapps.mkdir(parents=True)
            (steamapps / "appmanifest_730.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"CS2"\n'
                '\t"installdir"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"100"\n}\n',
                encoding="utf-8",
            )
            fake_steamcmd = root / "steamcmd_home" / "steamcmd.sh"
            (root / "steamcmd_home" / "linux32").mkdir(parents=True)
            (root / "steamcmd_home" / "linux32" / "steamcmd").write_text("", encoding="utf-8")
            fake_steamcmd.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            fake_steamcmd.chmod(fake_steamcmd.stat().st_mode | stat.S_IXUSR)
            staging = root / "ext4" / "steam-staging"

            app = usl.parse_manifest_file(steamapps / "appmanifest_730.acf")
            assert app is not None
            outdated_res = [
                usl.CheckResult(
                    app=app,
                    remote_buildid="200",
                    source="webapi",
                    needs_update=True,
                    reason="buildid 100 -> 200",
                )
            ]
            seen: dict[str, object] = {}

            def fake_update(**kwargs):
                downloading = kwargs["steamapps_dir"] / "downloading"
                seen["is_symlink"] = downloading.is_symlink()
                seen["target"] = downloading.resolve()
                return (kwargs["outdated"], [])

            with (
                patch.object(usl, "evaluate_updates", return_value=outdated_res),
                patch.object(usl, "update_outdated_apps", side_effect=fake_update),
            ):
                rc = usl.main(
                    [
                        str(lib_dir),
                        "--steamcmd",
                        str(fake_steamcmd),
                        "--steam-user",
                        "steamuser",
                        "--check-method",
                        "webapi",
                        "--download-staging",
                        str(staging),
                        "--lock-file",
                        str(root / "steam.lock"),
                    ]
                )

            self.assertEqual(rc, usl.EXIT_OK_UPDATED)
            self.assertTrue(seen["is_symlink"])
            self.assertEqual(seen["target"], (staging / "downloading").resolve())
            self.assertFalse((steamapps / "downloading").is_symlink())
            self.assertTrue((steamapps / "downloading").is_dir())
            self.assertFalse(staging.exists())

    def test_extract_branches_and_list_branches_cli(self) -> None:
        import io
        import json
        from contextlib import redirect_stdout

        app_node = {
            "common": {"name": "Counter-Strike 2", "type": "Game"},
            "depots": {
                "branches": {
                    "legacy_1_0": {
                        "buildid": "11000",
                        "description": "Legacy build",
                        "timeupdated": "1700000000",
                        "pwdrequired": "1",
                    },
                    "beta": {
                        "buildid": "22000",
                        "description": "Public Beta",
                        "timeupdated": "1760000000",
                    },
                    "public": {
                        "buildid": "21000",
                        "timeupdated": "1750000000",
                    },
                }
            },
        }
        branches = usl.extract_branches_from_appinfo(app_node)
        self.assertEqual([b["name"] for b in branches], ["public", "beta", "legacy_1_0"])
        self.assertEqual(branches[0]["buildid"], "21000")
        self.assertFalse(branches[1]["pwdrequired"])
        self.assertTrue(branches[2]["pwdrequired"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steamcmd_root = root / "steamcmd_home"
            (steamcmd_root / "linux32").mkdir(parents=True)
            (steamcmd_root / "linux32" / "steamcmd").write_text("", encoding="utf-8")
            fake_steamcmd = steamcmd_root / "steamcmd.sh"
            fake_steamcmd.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "from pathlib import Path\n"
                "content = Path(sys.argv[2]).read_text(encoding='utf-8')\n"
                "if 'app_info_print 730' in content:\n"
                "    print('\"730\"')\n"
                "    print('{')\n"
                "    print('  \"common\" { \"name\" \"Counter-Strike 2\" \"type\" \"Game\" }')\n"
                "    print('  \"depots\" { \"branches\" {')\n"
                "    print('    \"public\" { \"buildid\" \"21000\" \"timeupdated\" \"1750000000\" }')\n"
                "    print('    \"beta\" { \"buildid\" \"22000\" \"description\" \"Beta\" \"timeupdated\" \"1760000000\" }')\n"
                "    print('  } }')\n"
                "    print('}')\n",
                encoding="utf-8",
            )
            fake_steamcmd.chmod(fake_steamcmd.stat().st_mode | stat.S_IXUSR)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = usl.main(
                    [
                        "--list-branches",
                        "730",
                        "--steamcmd",
                        str(fake_steamcmd),
                        "--steam-user",
                        "steamuser",
                        "--check-method",
                        "steamcmd",
                        "--json",
                    ]
                )
            self.assertEqual(rc, usl.EXIT_OK_NO_UPDATES)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["appid"], "730")
            self.assertEqual(payload["game_name"], "Counter-Strike 2")
            self.assertEqual([b["name"] for b in payload["branches"]], ["public", "beta"])

    def test_switch_branch_forward_back_to_public_password_and_dlc_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"
            steamapps = lib_dir / "steamapps"
            (steamapps / "common").mkdir(parents=True)

            acf_path = steamapps / "appmanifest_730.acf"
            acf_path.write_text(
                '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"CS2"\n'
                '\t"installdir"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"100"\n}\n',
                encoding="utf-8",
            )

            steamcmd_root = root / "steamcmd_home"
            (steamcmd_root / "linux32").mkdir(parents=True)
            (steamcmd_root / "linux32" / "steamcmd").write_text("", encoding="utf-8")
            calls_log = root / "calls.log"
            fake_steamcmd = steamcmd_root / "steamcmd.sh"
            fake_steamcmd.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys\n"
                "from pathlib import Path\n"
                f"steam_root = Path({str(steamcmd_root)!r})\n"
                f"calls_log = Path({str(calls_log)!r})\n"
                "content = Path(sys.argv[2]).read_text(encoding='utf-8')\n"
                "with calls_log.open('a', encoding='utf-8') as fp:\n"
                "    fp.write(content + '\\n---\\n')\n"
                "if 'app_info_print 730' in content:\n"
                "    print('\"730\"')\n"
                "    print('{')\n"
                "    print('  \"common\" { \"name\" \"CS2\" \"type\" \"Game\" }')\n"
                "    print('  \"depots\" {')\n"
                "    print('    \"731\" { \"dlcappid\" \"7301\" \"config\" { \"oslist\" \"windows\" } \"manifests\" { \"public\" { \"gid\" \"1\" } } }')\n"
                "    print('    \"branches\" {')\n"
                "    print('      \"public\" { \"buildid\" \"100\" }')\n"
                "    print('      \"beta\" { \"buildid\" \"100\" \"description\" \"Same build beta\" }')\n"
                "    print('      \"secret\" { \"buildid\" \"90\" \"pwdrequired\" \"1\" }')\n"
                "    print('    }')\n"
                "    print('  }')\n"
                "    print('}')\n"
                "if 'app_info_print 7301' in content:\n"
                "    print('\"7301\"')\n"
                "    print('{\"common\" {\"name\" \"CS2 DLC\" \"type\" \"DLC\" \"parent\" \"730\" \"oslist\" \"windows\"} \"extended\" {\"dlcforappid\" \"730\" \"optionaldlc\" \"1\"}}')\n"
                "sa = steam_root / 'steamapps'\n"
                "if 'app_update 730 -beta beta' in content:\n"
                "    (sa / 'appmanifest_730.acf').write_text(\n"
                "        '\"AppState\"\\n{\\n\\t\"appid\"\\t\\t\"730\"\\n\\t\"name\"\\t\\t\"CS2\"\\n'\n"
                "        '\\t\"installdir\"\\t\\t\"CS2\"\\n\\t\"StateFlags\"\\t\\t\"4\"\\n\\t\"buildid\"\\t\\t\"100\"\\n'\n"
                "        '\\t\"UserConfig\"\\n\\t{\\n\\t\\t\"BetaKey\"\\t\\t\"beta\"\\n\\t}\\n'\n"
                "        '\\t\"MountedConfig\"\\n\\t{\\n\\t\\t\"BetaKey\"\\t\\t\"beta\"\\n\\t}\\n}\\n',\n"
                "        encoding='utf-8',\n"
                "    )\n"
                "elif 'app_update 730 -beta secret -betapassword topsecret' in content:\n"
                "    print('echo app_update 730 -beta secret -betapassword topsecret')\n"
                "    (sa / 'appmanifest_730.acf').write_text(\n"
                "        '\"AppState\"\\n{\\n\\t\"appid\"\\t\\t\"730\"\\n\\t\"name\"\\t\\t\"CS2\"\\n'\n"
                "        '\\t\"installdir\"\\t\\t\"CS2\"\\n\\t\"StateFlags\"\\t\\t\"4\"\\n\\t\"buildid\"\\t\\t\"90\"\\n'\n"
                "        '\\t\"UserConfig\"\\n\\t{\\n\\t\\t\"BetaKey\"\\t\\t\"secret\"\\n\\t}\\n'\n"
                "        '\\t\"MountedConfig\"\\n\\t{\\n\\t\\t\"BetaKey\"\\t\\t\"secret\"\\n\\t}\\n}\\n',\n"
                "        encoding='utf-8',\n"
                "    )\n"
                "elif 'app_update 730 -beta public' in content:\n"
                "    if not os.environ.get('FAIL_PUBLIC_SWITCH'):\n"
                "        (sa / 'appmanifest_730.acf').write_text(\n"
                "            '\"AppState\"\\n{\\n\\t\"appid\"\\t\\t\"730\"\\n\\t\"name\"\\t\\t\"CS2\"\\n'\n"
                "            '\\t\"installdir\"\\t\\t\"CS2\"\\n\\t\"StateFlags\"\\t\\t\"4\"\\n\\t\"buildid\"\\t\\t\"100\"\\n}\\n',\n"
                "            encoding='utf-8',\n"
                "        )\n",
                encoding="utf-8",
            )
            fake_steamcmd.chmod(fake_steamcmd.stat().st_mode | stat.S_IXUSR)
            lock_file = root / "branch.lock"

            # 1) Unknown branch rejected before update
            rc_bad = usl.main(
                [
                    str(lib_dir),
                    "--install",
                    "730",
                    "--branch",
                    "no_such_branch",
                    "--steamcmd",
                    str(fake_steamcmd),
                    "--steam-user",
                    "steamuser",
                    "--check-method",
                    "steamcmd",
                    "--lock-file",
                    str(lock_file),
                ]
            )
            self.assertEqual(rc_bad, usl.EXIT_ERROR)
            self.assertNotIn("app_update", calls_log.read_text(encoding="utf-8"))

            # 2) Switch public -> beta even though both have buildid 100
            rc_beta = usl.main(
                [
                    str(lib_dir),
                    "--install",
                    "730",
                    "--branch",
                    "beta",
                    "--steamcmd",
                    str(fake_steamcmd),
                    "--steam-user",
                    "steamuser",
                    "--check-method",
                    "steamcmd",
                    "--lock-file",
                    str(lock_file),
                ]
            )
            self.assertEqual(rc_beta, usl.EXIT_OK_UPDATED)
            parsed = usl.parse_manifest_file(acf_path)
            assert parsed is not None
            self.assertEqual(parsed.branch, "beta")

            # 3) Installing DLC 7301 without --branch preserves parent's 'beta' branch
            targets, _dlcs, _info = usl.resolve_install_targets(
                steamapps_dir=steamapps,
                install_ids={"7301"},
                default_branch="public",
                check_method="steamcmd",
                steamcmd_bin=fake_steamcmd,
                steam_user="steamuser",
                platform="windows",
                explicit_branch=False,
            )
            self.assertEqual(targets[0].branch, "beta")

            # 4) Failed switch back to public restores UserConfig.BetaKey
            with patch.dict(os.environ, {"FAIL_PUBLIC_SWITCH": "1"}):
                rc_fail_pub = usl.main(
                    [
                        str(lib_dir),
                        "--install",
                        "730",
                        "--branch",
                        "public",
                        "--steamcmd",
                        str(fake_steamcmd),
                        "--steam-user",
                        "steamuser",
                        "--check-method",
                        "steamcmd",
                        "--lock-file",
                        str(lock_file),
                    ]
                )
            self.assertEqual(rc_fail_pub, usl.EXIT_ERROR)
            parsed_reverted = usl.parse_manifest_file(acf_path)
            assert parsed_reverted is not None
            self.assertEqual(parsed_reverted.branch, "beta")

            # 5) Successful switch back to public clears BetaKey
            rc_pub = usl.main(
                [
                    str(lib_dir),
                    "--install",
                    "730",
                    "--branch",
                    "public",
                    "--steamcmd",
                    str(fake_steamcmd),
                    "--steam-user",
                    "steamuser",
                    "--check-method",
                    "steamcmd",
                    "--lock-file",
                    str(lock_file),
                ]
            )
            self.assertEqual(rc_pub, usl.EXIT_OK_UPDATED)
            self.assertIn("app_update 730 -beta public", calls_log.read_text(encoding="utf-8"))
            parsed_pub = usl.parse_manifest_file(acf_path)
            assert parsed_pub is not None
            self.assertEqual(parsed_pub.branch, "public")

            # 6) Password-protected branch sends -betapassword and redacts password from stdout
            import io
            from contextlib import redirect_stdout

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_sec = usl.main(
                    [
                        str(lib_dir),
                        "--install",
                        "730",
                        "--branch",
                        "secret",
                        "--beta-password",
                        "topsecret",
                        "--steamcmd",
                        str(fake_steamcmd),
                        "--steam-user",
                        "steamuser",
                        "--check-method",
                        "steamcmd",
                        "--lock-file",
                        str(lock_file),
                    ]
                )
            self.assertEqual(rc_sec, usl.EXIT_OK_UPDATED)
            self.assertNotIn("topsecret", buf.getvalue())
            parsed_sec = usl.parse_manifest_file(acf_path)
            assert parsed_sec is not None
            self.assertEqual(parsed_sec.branch, "secret")
            self.assertEqual(parsed_sec.local_buildid, "90")

    def test_changed_exit_code_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"
            steamapps = lib_dir / "steamapps"
            steamapps.mkdir(parents=True)
            (steamapps / "appmanifest_730.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"CS2"\n'
                '\t"installdir"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"100"\n}\n',
                encoding="utf-8",
            )

            steamcmd_root = root / "steamcmd_home"
            (steamcmd_root / "linux32").mkdir(parents=True)
            (steamcmd_root / "linux32" / "steamcmd").write_text("", encoding="utf-8")
            fake_steamcmd = steamcmd_root / "steamcmd.sh"
            fake_steamcmd.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            fake_steamcmd.chmod(fake_steamcmd.stat().st_mode | stat.S_IXUSR)
            lock_file = root / "steam.lock"

            for bad in ("1", "10", "126", "-1"):
                with self.assertRaises(SystemExit) as ctx:
                    usl.main([str(lib_dir), "--changed-exit-code", bad])
                self.assertEqual(ctx.exception.code, 2)

            app = usl.parse_manifest_file(steamapps / "appmanifest_730.acf")
            assert app is not None
            noop_res = [
                usl.CheckResult(
                    app=app,
                    remote_buildid="100",
                    source="webapi",
                    needs_update=False,
                    reason="up-to-date",
                )
            ]
            with patch.object(usl, "evaluate_updates", return_value=noop_res):
                rc_noop = usl.main(
                    [
                        str(lib_dir),
                        "--steamcmd",
                        str(fake_steamcmd),
                        "--steam-user",
                        "steamuser",
                        "--check-method",
                        "webapi",
                        "--lock-file",
                        str(lock_file),
                        "--changed-exit-code",
                        "20",
                    ]
                )
            self.assertEqual(rc_noop, usl.EXIT_OK_NO_UPDATES)

            outdated_res = [
                usl.CheckResult(
                    app=app,
                    remote_buildid="200",
                    source="webapi",
                    needs_update=True,
                    reason="buildid 100 -> 200",
                )
            ]
            with (
                patch.object(usl, "evaluate_updates", return_value=outdated_res),
                patch.object(usl, "update_outdated_apps", side_effect=lambda **kw: (kw["outdated"], [])),
            ):
                rc_updated = usl.main(
                    [
                        str(lib_dir),
                        "--steamcmd",
                        str(fake_steamcmd),
                        "--steam-user",
                        "steamuser",
                        "--check-method",
                        "webapi",
                        "--lock-file",
                        str(lock_file),
                        "--changed-exit-code",
                        "20",
                    ]
                )
            self.assertEqual(rc_updated, 20)

    def test_language_only_depots_auto_select_and_zero_byte_failure_handling(self) -> None:
        """Language-gated games (like AppID 4125930) select a language and fail on 0-byte stubs."""
        pgr_appinfo = {
            "common": {
                "name": "Punishing: Gray Raven",
                "type": "Game",
                "oslist": "windows",
                "baselanguages": "english,koreana,tchinese,japanese",
            },
            "config": {"installdir": "Punishing Gray Raven"},
            "depots": {
                "branches": {"public": {"buildid": "26260993"}},
                "4125931": {
                    "config": {"oslist": "windows", "language": "english"},
                    "manifests": {"public": {"gid": "1", "size": "68400000000", "download": "32000000000"}},
                },
                "4125934": {
                    "config": {"oslist": "windows", "language": "japanese"},
                    "manifests": {"public": {"gid": "2", "size": "68400000000", "download": "32000000000"}},
                },
            },
        }
        parsed_remote = usl.parse_remote_appinfo("4125930", pgr_appinfo, "public", "windows", "webapi")
        self.assertTrue(parsed_remote.requires_language)
        self.assertIn("english", parsed_remote.available_languages())
        self.assertIn("japanese", parsed_remote.available_languages())
        self.assertTrue(parsed_remote.has_any_platform_depot_bytes("public"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"
            steamapps = lib_dir / "steamapps"
            steamapps.mkdir(parents=True)
            mode_file = root / "steam_mode.txt"
            mode_file.write_text("require_language", encoding="utf-8")
            script_log = root / "scripts.log"
            fake_steamcmd = root / "steamcmd.sh"
            fake_steamcmd.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "SCRIPT=\"\"\n"
                "while [[ $# -gt 0 ]]; do\n"
                "  if [[ \"$1\" == \"+runscript\" ]]; then SCRIPT=\"$2\"; shift 2; continue; fi\n"
                "  shift\n"
                "done\n"
                "cat \"$SCRIPT\" >> " + shlex.quote(str(script_log)) + "\n"
                "echo \"---\" >> " + shlex.quote(str(script_log)) + "\n"
                "MODE=$(cat " + shlex.quote(str(mode_file)) + ")\n"
                "STEAMAPPS=\"$HOME/.steam/steam/steamapps\"\n"
                "if [[ -L \"$HOME/.local/share/Steam/steamapps\" ]]; then STEAMAPPS=\"$HOME/.local/share/Steam/steamapps\"; fi\n"
                "if [[ \"$MODE\" == \"always_empty\" ]]; then\n"
                "  cat > \"$STEAMAPPS/appmanifest_4125930.acf\" <<'EOF'\n"
                "\"AppState\" {\n"
                "  \"appid\" \"4125930\"\n"
                "  \"name\" \"Punishing: Gray Raven\"\n"
                "  \"installdir\" \"Punishing Gray Raven\"\n"
                "  \"StateFlags\" \"4\"\n"
                "  \"buildid\" \"26260993\"\n"
                "  \"SizeOnDisk\" \"0\"\n"
                "  \"InstalledDepots\" {}\n"
                "}\n"
                "EOF\n"
                "  echo \"Success! App '4125930' fully installed.\"\n"
                "  exit 0\n"
                "fi\n"
                "if grep -q -- '-language ' \"$SCRIPT\"; then\n"
                "  LANG=$(grep -oE -- '-language [a-z0-9_-]+' \"$SCRIPT\" | head -n1 | awk '{print $2}')\n"
                "  DEPOT=$([[ \"$LANG\" == \"japanese\" ]] && echo 4125934 || echo 4125931)\n"
                "  mkdir -p \"$STEAMAPPS/common/Punishing Gray Raven\"\n"
                "  printf 'gamebytes' > \"$STEAMAPPS/common/Punishing Gray Raven/PGR.exe\"\n"
                "  printf '\\rUpdate state (0x61) downloading, progress: 50.00 (500 / 1000)\\rUpdate state (0x61) downloading, progress: 100.00 (1000 / 1000)\\n'\n"
                "  cat > \"$STEAMAPPS/appmanifest_4125930.acf\" <<EOF\n"
                "\"AppState\" {\n"
                "  \"appid\" \"4125930\"\n"
                "  \"name\" \"Punishing: Gray Raven\"\n"
                "  \"installdir\" \"Punishing Gray Raven\"\n"
                "  \"StateFlags\" \"4\"\n"
                "  \"buildid\" \"26260993\"\n"
                "  \"SizeOnDisk\" \"68400000000\"\n"
                "  \"InstalledDepots\" { \"$DEPOT\" { \"manifest\" \"1\" \"size\" \"68400000000\" } }\n"
                "  \"UserConfig\" { \"language\" \"$LANG\" }\n"
                "}\n"
                "EOF\n"
                "  echo \"Success! App '4125930' fully installed.\"\n"
                "fi\n",
                encoding="utf-8",
            )
            fake_steamcmd.chmod(0o755)
            lock_file = root / "updater.lock"

            # 1) Fresh install with fake SteamCMD that refuses to download if no depots matched (0 bytes)
            mode_file.write_text("always_empty", encoding="utf-8")
            with (
                patch.dict(os.environ, {"HOME": str(root / "home")}, clear=False),
                patch.object(usl, "fetch_appinfo_via_webapi", return_value=usl.parse_remote_appinfo("4125930", pgr_appinfo, "public", "windows", "webapi")),
            ):
                Path(root / "home").mkdir(exist_ok=True)
                rc_empty = usl.main(
                    [
                        str(lib_dir),
                        "--steamcmd",
                        str(fake_steamcmd),
                        "--steam-user",
                        "steamuser",
                        "--check-method",
                        "webapi",
                        "--install",
                        "4125930",
                        "--lock-file",
                        str(lock_file),
                    ]
                )
            self.assertEqual(rc_empty, usl.EXIT_ERROR)
            # Empty 0-byte manifest stub must NOT be left behind after failed fresh install
            self.assertFalse((steamapps / "appmanifest_4125930.acf").exists())
            scripts_text = script_log.read_text(encoding="utf-8")
            # Both -language auto-selection and pass-2 validate retry should have run
            self.assertIn("app_update 4125930 -language english\n", scripts_text)
            self.assertIn("app_update 4125930 -language english validate\n", scripts_text)

            # 2) Pre-existing broken 0-byte manifest (StateFlags=4, buildid matches 26260993, SizeOnDisk=0)
            script_log.unlink()
            mode_file.write_text("require_language", encoding="utf-8")
            (steamapps / "appmanifest_4125930.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"4125930"\n\t"name"\t\t"Punishing: Gray Raven"\n'
                '\t"installdir"\t\t"Punishing Gray Raven"\n\t"StateFlags"\t\t"4"\n'
                '\t"buildid"\t\t"26260993"\n\t"SizeOnDisk"\t\t"0"\n\t"InstalledDepots"\t{}\n}\n',
                encoding="utf-8",
            )
            with (
                patch.dict(os.environ, {"HOME": str(root / "home")}, clear=False),
                patch.object(usl, "fetch_appinfo_via_webapi", return_value=usl.parse_remote_appinfo("4125930", pgr_appinfo, "public", "windows", "webapi")),
            ):
                # Must detect missing content during regular update check and repair cleanly with validate!
                rc_repair = usl.main(
                    [
                        str(lib_dir),
                        "--steamcmd",
                        str(fake_steamcmd),
                        "--steam-user",
                        "steamuser",
                        "--check-method",
                        "webapi",
                        "--lock-file",
                        str(lock_file),
                    ]
                )
            self.assertEqual(rc_repair, usl.EXIT_OK_UPDATED)
            repaired_app = usl.parse_manifest_file(steamapps / "appmanifest_4125930.acf")
            assert repaired_app is not None
            self.assertEqual(repaired_app.size_on_disk, 68400000000)
            self.assertIn("4125931", repaired_app.installed_depots)
            self.assertEqual(repaired_app.language, "english")
            self.assertIn("app_update 4125930 -language english validate", script_log.read_text(encoding="utf-8"))

            # 3) Explicit --language japanese switches depot language
            script_log.unlink()
            with (
                patch.dict(os.environ, {"HOME": str(root / "home")}, clear=False),
                patch.object(usl, "fetch_appinfo_via_webapi", return_value=usl.parse_remote_appinfo("4125930", pgr_appinfo, "public", "windows", "webapi")),
            ):
                rc_jp = usl.main(
                    [
                        str(lib_dir),
                        "--steamcmd",
                        str(fake_steamcmd),
                        "--steam-user",
                        "steamuser",
                        "--check-method",
                        "webapi",
                        "--install",
                        "4125930",
                        "--language",
                        "japanese",
                        "--lock-file",
                        str(lock_file),
                    ]
                )
            self.assertEqual(rc_jp, usl.EXIT_OK_UPDATED)
            jp_app = usl.parse_manifest_file(steamapps / "appmanifest_4125930.acf")
            assert jp_app is not None
            self.assertIn("4125934", jp_app.installed_depots)
            self.assertEqual(jp_app.language, "japanese")
            # Switching language must force validate even when --validate was not passed.
            self.assertIn(
                "app_update 4125930 -language japanese validate\n",
                script_log.read_text(encoding="utf-8"),
            )

            # 4) Explicit --language english switches back to English
            script_log.unlink()
            with (
                patch.dict(os.environ, {"HOME": str(root / "home")}, clear=False),
                patch.object(usl, "fetch_appinfo_via_webapi", return_value=usl.parse_remote_appinfo("4125930", pgr_appinfo, "public", "windows", "webapi")),
            ):
                rc_en = usl.main(
                    [
                        str(lib_dir),
                        "--steamcmd",
                        str(fake_steamcmd),
                        "--steam-user",
                        "steamuser",
                        "--check-method",
                        "webapi",
                        "--install",
                        "4125930",
                        "--language",
                        "english",
                        "--lock-file",
                        str(lock_file),
                    ]
                )
            self.assertEqual(rc_en, usl.EXIT_OK_UPDATED)
            en_app = usl.parse_manifest_file(steamapps / "appmanifest_4125930.acf")
            assert en_app is not None
            self.assertIn("4125931", en_app.installed_depots)
            self.assertEqual(en_app.language, "english")
            self.assertIn(
                "app_update 4125930 -language english validate\n",
                script_log.read_text(encoding="utf-8"),
            )


    def test_extract_licensed_depots_and_pick_regional_language(self) -> None:
        raw = textwrap.dedent(
            """
            License packageID 1513600:
             - State   : Active (flags 0x0) - Purchased : Fri Dec 11 13:12:19 2026 in "JP", Complimentary
             - Apps    : 4125930,  (1 in total)
             - Depots  : 4125934,  (1 in total)
            License packageID 0:
             - State   : Active (flags 0x200)
             - Apps    : 5, 7,  (2 in total)
             - Depots  : 1, 2, 4125931,  (3 in total)
            """
        )
        owned = usl._extract_licensed_depots(raw)
        self.assertEqual(owned, frozenset({"1", "2", "4125931", "4125934"}))

        pgr_appinfo = {
            "common": {"name": "Punishing: Gray Raven", "type": "Game", "oslist": "windows"},
            "config": {"installdir": "Punishing Gray Raven"},
            "depots": {
                "branches": {"public": {"buildid": "26260993"}},
                "4125931": {
                    "config": {"oslist": "windows", "language": "english"},
                    "manifests": {"public": {"gid": "1", "size": "68418932663"}},
                },
                "4125934": {
                    "config": {"oslist": "windows", "language": "japanese"},
                    "manifests": {"public": {"gid": "2", "size": "68370425868"}},
                },
            },
        }
        info = usl.parse_remote_appinfo("4125930", pgr_appinfo, "public", "windows", "webapi")

        # Account owns both depots: English stays preferred.
        chosen, langs = usl._pick_licensed_language(info, owned, "english")
        self.assertEqual(chosen, "english")
        self.assertEqual(langs, ("english", "japanese"))

        # JP-only package: English is not licensed, so fall back to Japanese.
        chosen, langs = usl._pick_licensed_language(info, frozenset({"4125934"}), "english")
        self.assertEqual(chosen, "japanese")
        self.assertEqual(langs, ("japanese",))

        # No base depot owned at all: caller must fail instead of hanging on validate.
        chosen, langs = usl._pick_licensed_language(info, frozenset({"999999"}), "english")
        self.assertIsNone(chosen)
        self.assertEqual(langs, ())

    def test_regional_language_fallback_downloads_licensed_depot(self) -> None:
        """AppID 4125930 with a JP-only license must switch from english to japanese."""
        pgr_appinfo = {
            "common": {
                "name": "Punishing: Gray Raven",
                "type": "Game",
                "oslist": "windows",
                "baselanguages": "english,koreana,tchinese,japanese",
            },
            "config": {"installdir": "Punishing Gray Raven"},
            "depots": {
                "branches": {"public": {"buildid": "26260993"}},
                "4125931": {
                    "config": {"oslist": "windows", "language": "english"},
                    "manifests": {"public": {"gid": "1", "size": "68418932663"}},
                },
                "4125934": {
                    "config": {"oslist": "windows", "language": "japanese"},
                    "manifests": {"public": {"gid": "2", "size": "68370425868"}},
                },
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"
            steamapps = lib_dir / "steamapps"
            steamapps.mkdir(parents=True)
            script_log = root / "scripts.log"
            fake_steamcmd = root / "steamcmd.sh"
            fake_steamcmd.write_text(
                textwrap.dedent(
                    f"""\
                    #!/usr/bin/env bash
                    set -euo pipefail
                    SCRIPT=""
                    while [[ $# -gt 0 ]]; do
                      if [[ "$1" == "+runscript" ]]; then SCRIPT="$2"; shift 2; continue; fi
                      shift
                    done
                    cat "$SCRIPT" >> {shlex.quote(str(script_log))}
                    echo "---" >> {shlex.quote(str(script_log))}
                    STEAMAPPS="$HOME/.local/share/Steam/steamapps"
                    if grep -qx 'licenses_print' "$SCRIPT"; then
                      echo "License packageID 1513600:"
                      echo " - Apps    : 4125930,  (1 in total)"
                      echo " - Depots  : 4125934,  (1 in total)"
                    fi
                    if grep -q -- '-language english' "$SCRIPT"; then
                      cat > "$STEAMAPPS/appmanifest_4125930.acf" <<'EOF'
                    "AppState" {{
                      "appid" "4125930"
                      "name" "Punishing: Gray Raven"
                      "installdir" "Punishing Gray Raven"
                      "StateFlags" "4"
                      "buildid" "26260993"
                      "SizeOnDisk" "0"
                      "InstalledDepots" {{}}
                      "UserConfig" {{ "language" "english" }}
                    }}
                    EOF
                      echo "Success! App '4125930' fully installed."
                      exit 0
                    fi
                    if grep -q -- '-language japanese' "$SCRIPT"; then
                      mkdir -p "$STEAMAPPS/common/Punishing Gray Raven"
                      printf 'gamebytes' > "$STEAMAPPS/common/Punishing Gray Raven/PGR.exe"
                      cat > "$STEAMAPPS/appmanifest_4125930.acf" <<'EOF'
                    "AppState" {{
                      "appid" "4125930"
                      "name" "Punishing: Gray Raven"
                      "installdir" "Punishing Gray Raven"
                      "StateFlags" "4"
                      "buildid" "26260993"
                      "SizeOnDisk" "68370425868"
                      "InstalledDepots" {{ "4125934" {{ "manifest" "2" "size" "68370425868" }} }}
                      "UserConfig" {{ "language" "japanese" }}
                    }}
                    EOF
                      echo "Success! App '4125930' fully installed."
                      exit 0
                    fi
                    exit 1
                    """
                ),
                encoding="utf-8",
            )
            fake_steamcmd.chmod(0o755)
            lock_file = root / "updater.lock"

            with (
                patch.dict(os.environ, {"HOME": str(root / "home")}, clear=False),
                patch.object(
                    usl,
                    "fetch_appinfo_via_webapi",
                    return_value=usl.parse_remote_appinfo(
                        "4125930", pgr_appinfo, "public", "windows", "webapi"
                    ),
                ),
            ):
                Path(root / "home").mkdir(exist_ok=True)
                rc = usl.main(
                    [
                        str(lib_dir),
                        "--steamcmd",
                        str(fake_steamcmd),
                        "--steam-user",
                        "steamuser",
                        "--check-method",
                        "webapi",
                        "--install",
                        "4125930",
                        "--lock-file",
                        str(lock_file),
                    ]
                )

            self.assertEqual(rc, usl.EXIT_OK_UPDATED)
            installed = usl.parse_manifest_file(steamapps / "appmanifest_4125930.acf")
            assert installed is not None
            self.assertIn("4125934", installed.installed_depots)
            self.assertEqual(installed.language, "japanese")
            scripts_text = script_log.read_text(encoding="utf-8")
            self.assertIn("app_update 4125930 -language english\n", scripts_text)
            self.assertIn("app_update 4125930 -language japanese validate\n", scripts_text)

            # Explicit English must not be silently replaced with Japanese when
            # the account only licenses the Japanese depot.
            manifest_path = steamapps / "appmanifest_4125930.acf"
            manifest_path.unlink()
            shutil.rmtree(
                steamapps / "common" / "Punishing Gray Raven", ignore_errors=True
            )
            script_log.unlink()
            with (
                patch.dict(os.environ, {"HOME": str(root / "home")}, clear=False),
                patch.object(
                    usl,
                    "fetch_appinfo_via_webapi",
                    return_value=usl.parse_remote_appinfo(
                        "4125930", pgr_appinfo, "public", "windows", "webapi"
                    ),
                ),
            ):
                rc_explicit = usl.main(
                    [
                        str(lib_dir),
                        "--steamcmd",
                        str(fake_steamcmd),
                        "--steam-user",
                        "steamuser",
                        "--check-method",
                        "webapi",
                        "--install",
                        "4125930",
                        "--language",
                        "english",
                        "--lock-file",
                        str(lock_file),
                    ]
                )
            self.assertEqual(rc_explicit, usl.EXIT_ERROR)
            self.assertFalse(manifest_path.exists())
            explicit_scripts = script_log.read_text(encoding="utf-8")
            self.assertIn("app_update 4125930 -language english\n", explicit_scripts)
            self.assertNotIn("-language japanese", explicit_scripts)

    def test_f2p_license_claimed_during_run_refreshes_licensed_language(self) -> None:
        """A free-to-play license claimed in this run must be visible to the retry decision."""
        pgr_appinfo = {
            "common": {
                "name": "Punishing: Gray Raven",
                "type": "Game",
                "oslist": "windows",
                "baselanguages": "english,koreana,tchinese,japanese",
            },
            "config": {"installdir": "Punishing Gray Raven"},
            "depots": {
                "branches": {"public": {"buildid": "26260993"}},
                "4125931": {
                    "config": {"oslist": "windows", "language": "english"},
                    "manifests": {"public": {"gid": "1", "size": "68418932663"}},
                },
                "4125934": {
                    "config": {"oslist": "windows", "language": "japanese"},
                    "manifests": {"public": {"gid": "2", "size": "68370425868"}},
                },
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"
            steamapps = lib_dir / "steamapps"
            steamapps.mkdir(parents=True)
            (root / "home").mkdir()
            state = root / "licensed"
            script_log = root / "scripts.log"
            fake_steamcmd = root / "steamcmd.sh"
            fake_steamcmd.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys\n"
                "from pathlib import Path\n"
                "script = Path(sys.argv[sys.argv.index('+runscript') + 1]).read_text(encoding='utf-8')\n"
                f"script_log = Path({str(script_log)!r})\n"
                "with script_log.open('a', encoding='utf-8') as f:\n"
                "    f.write(script + '\\n---\\n')\n"
                f"state = Path({str(state)!r})\n"
                "steamapps = Path(os.environ['HOME']) / '.local/share/Steam/steamapps'\n"
                "manifest = steamapps / 'appmanifest_4125930.acf'\n"
                "for line in script.splitlines():\n"
                "    if line.startswith('app_license_request 4125930'):\n"
                "        state.write_text('1')\n"
                "    elif line == 'licenses_print':\n"
                "        print('License packageID 0:')\n"
                "        print(' - Apps    : 5,  (1 in total)')\n"
                "        depots = '4125931,' if state.exists() else '1,'\n"
                "        print(f' - Depots  : {depots}  (1 in total)')\n"
                "    elif line.startswith('app_update 4125930'):\n"
                "        if 'validate' in line:\n"
                "            (steamapps / 'common' / 'Punishing Gray Raven').mkdir(parents=True, exist_ok=True)\n"
                "            (steamapps / 'common' / 'Punishing Gray Raven' / 'PGR.exe').write_text('x')\n"
                "            manifest.write_text(\n"
                "                '\"AppState\"\\n{\\n\\t\"appid\"\\t\\t\"4125930\"\\n'\n"
                "                '\\t\"name\"\\t\\t\"Punishing: Gray Raven\"\\n'\n"
                "                '\\t\"installdir\"\\t\\t\"Punishing Gray Raven\"\\n'\n"
                "                '\\t\"StateFlags\"\\t\\t\"4\"\\n\\t\"buildid\"\\t\\t\"26260993\"\\n'\n"
                "                '\\t\"SizeOnDisk\"\\t\\t\"68418932663\"\\n'\n"
                "                '\\t\"InstalledDepots\"\\n\\t{\\n\\t\\t\"4125931\"\\n\\t\\t{\\n'\n"
                "                '\\t\\t\\t\"manifest\"\\t\\t\"1\"\\n\\t\\t\\t\"size\"\\t\\t\"68418932663\"\\n\\t\\t}\\n\\t}\\n'\n"
                "                '\\t\"UserConfig\"\\t\\t{ \"language\" \"english\" }\\n}\\n'\n"
                "            )\n"
                "        elif not manifest.exists():\n"
                "            manifest.write_text(\n"
                "                '\"AppState\"\\n{\\n\\t\"appid\"\\t\\t\"4125930\"\\n'\n"
                "                '\\t\"name\"\\t\\t\"Punishing: Gray Raven\"\\n'\n"
                "                '\\t\"installdir\"\\t\\t\"Punishing Gray Raven\"\\n'\n"
                "                '\\t\"StateFlags\"\\t\\t\"4\"\\n\\t\"buildid\"\\t\\t\"26260993\"\\n'\n"
                "                '\\t\"SizeOnDisk\"\\t\\t\"0\"\\n\\t\"InstalledDepots\"\\n\\t{\\n\\t}\\n}\\n'\n"
                "            )\n"
                "print(\"Success! App '4125930' fully installed.\")\n",
                encoding="utf-8",
            )
            fake_steamcmd.chmod(0o755)
            lock_file = root / "updater.lock"

            with (
                patch.dict(os.environ, {"HOME": str(root / "home")}, clear=False),
                patch.object(
                    usl,
                    "fetch_appinfo_via_webapi",
                    return_value=usl.parse_remote_appinfo(
                        "4125930", pgr_appinfo, "public", "windows", "webapi"
                    ),
                ),
            ):
                rc = usl.main(
                    [
                        str(lib_dir),
                        "--steamcmd",
                        str(fake_steamcmd),
                        "--steam-user",
                        "steamuser",
                        "--check-method",
                        "webapi",
                        "--install",
                        "4125930",
                        "--language",
                        "english",
                        "--lock-file",
                        str(lock_file),
                    ]
                )

            self.assertEqual(rc, usl.EXIT_OK_UPDATED)
            installed = usl.parse_manifest_file(steamapps / "appmanifest_4125930.acf")
            assert installed is not None
            self.assertIn("4125931", installed.installed_depots)
            self.assertEqual(installed.language, "english")
            scripts = script_log.read_text(encoding="utf-8")
            self.assertIn("licenses_print\n", scripts)
            self.assertIn("app_update 4125930 -language english validate\n", scripts)

    def test_explicit_language_not_applied_to_existing_install_fails_cleanly(self) -> None:
        """Changing to an unlicensed language must not leave the manifest claiming English."""
        pgr_appinfo = {
            "common": {
                "name": "Punishing: Gray Raven",
                "type": "Game",
                "oslist": "windows",
                "baselanguages": "english,koreana,tchinese,japanese",
            },
            "config": {"installdir": "Punishing Gray Raven"},
            "depots": {
                "branches": {"public": {"buildid": "26260993"}},
                "4125931": {
                    "config": {"oslist": "windows", "language": "english"},
                    "manifests": {"public": {"gid": "1", "size": "68418932663"}},
                },
                "4125934": {
                    "config": {"oslist": "windows", "language": "japanese"},
                    "manifests": {"public": {"gid": "2", "size": "68370425868"}},
                },
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"
            steamapps = lib_dir / "steamapps"
            steamapps.mkdir(parents=True)
            manifest_path = steamapps / "appmanifest_4125930.acf"
            manifest_path.write_text(
                '"AppState"\n{\n\t"appid"\t\t"4125930"\n'
                '\t"name"\t\t"Punishing: Gray Raven"\n'
                '\t"installdir"\t\t"Punishing Gray Raven"\n'
                '\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"26260993"\n'
                '\t"SizeOnDisk"\t\t"68370425868"\n'
                '\t"InstalledDepots"\n\t{\n\t\t"4125934"\n\t\t{\n'
                '\t\t\t"manifest"\t\t"7173092091246870009"\n'
                '\t\t\t"size"\t\t"68370425868"\n\t\t}\n\t}\n'
                '\t"UserConfig"\t\t{ "language" "japanese" }\n'
                '\t"MountedConfig"\t\t{ "language" "japanese" }\n}\n',
                encoding="utf-8",
            )
            script_log = root / "scripts.log"
            fake_steamcmd = root / "steamcmd.sh"
            fake_steamcmd.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "SCRIPT=\"\"\n"
                "while [[ $# -gt 0 ]]; do\n"
                "  if [[ \"$1\" == \"+runscript\" ]]; then SCRIPT=\"$2\"; shift 2; continue; fi\n"
                "  shift\n"
                "done\n"
                "cat \"$SCRIPT\" >> " + shlex.quote(str(script_log)) + "\n"
                "echo \"---\" >> " + shlex.quote(str(script_log)) + "\n"
                "if grep -qx 'licenses_print' \"$SCRIPT\"; then\n"
                "  echo \"License packageID 1513600:\"\n"
                "  echo \" - Apps    : 4125930,  (1 in total)\"\n"
                "  echo \" - Depots  : 4125934,  (1 in total)\"\n"
                "fi\n"
                "echo \"Success! App '4125930' fully installed.\"\n",
                encoding="utf-8",
            )
            fake_steamcmd.chmod(0o755)
            lock_file = root / "updater.lock"

            with (
                patch.dict(os.environ, {"HOME": str(root / "home")}, clear=False),
                patch.object(
                    usl,
                    "fetch_appinfo_via_webapi",
                    return_value=usl.parse_remote_appinfo(
                        "4125930", pgr_appinfo, "public", "windows", "webapi"
                    ),
                ),
            ):
                Path(root / "home").mkdir(exist_ok=True)
                rc = usl.main(
                    [
                        str(lib_dir),
                        "--steamcmd",
                        str(fake_steamcmd),
                        "--steam-user",
                        "steamuser",
                        "--check-method",
                        "webapi",
                        "--install",
                        "4125930",
                        "--language",
                        "english",
                        "--lock-file",
                        str(lock_file),
                    ]
                )

            self.assertEqual(rc, usl.EXIT_ERROR)
            # The stale English UserConfig patch must be reverted to the real depot language.
            refreshed = usl.parse_manifest_file(manifest_path)
            assert refreshed is not None
            self.assertEqual(refreshed.language, "japanese")
            self.assertIn("4125934", refreshed.installed_depots)
            scripts = script_log.read_text(encoding="utf-8")
            self.assertIn("app_update 4125930 -language english validate\n", scripts)
            self.assertNotIn("-language japanese", scripts)

    def test_extract_language_depots_auto_language_and_license_results(self) -> None:
        pgr_appinfo = {
            "common": {
                "name": "Punishing: Gray Raven",
                "type": "Game",
                "oslist": "windows",
                "baselanguages": "english,koreana,tchinese,japanese",
            },
            "config": {"installdir": "Punishing Gray Raven"},
            "depots": {
                "branches": {"public": {"buildid": "26260993"}},
                "4125931": {
                    "config": {"oslist": "windows", "language": "english"},
                    "manifests": {"public": {"gid": "1", "size": "68418932663"}},
                },
                "4125934": {
                    "config": {"oslist": "windows", "language": "japanese"},
                    "manifests": {"public": {"gid": "2", "size": "68370425868"}},
                },
            },
        }
        info = usl.parse_remote_appinfo("4125930", pgr_appinfo, "public", "windows", "webapi")
        self.assertEqual(
            usl.extract_language_depots(info),
            [
                {"language": "english", "depot": "4125931", "size": 68418932663},
                {"language": "japanese", "depot": "4125934", "size": 68370425868},
            ],
        )

        self.assertEqual(usl._validate_steam_language("auto"), "")
        self.assertEqual(usl._validate_steam_language("AUTO"), "")

        raw = (
            "Requesting license for AppID 1172470 ... Success.\n"
            "Failed getting license for appID 4125931\n"
        )
        self.assertEqual(
            usl._extract_license_request_results(raw),
            {"1172470": "success", "4125931": "failed"},
        )

    def test_free_license_request_runs_before_app_update(self) -> None:
        app = usl.InstalledApp(
            appid="4125930",
            name="Punishing: Gray Raven",
            installdir="Punishing Gray Raven",
            local_buildid="0",
            state_flags="0",
            branch="public",
            manifest_path=Path("/tmp/appmanifest_4125930.acf"),
            had_platform_override=False,
        )
        app.target_language = "japanese"
        item = usl.CheckResult(
            app=app,
            remote_buildid="26260993",
            source="steamcmd",
            needs_update=True,
            reason="test",
        )
        lines = usl._build_item_runscript_lines(item, "steamuser", validate=False)
        self.assertIn("app_status 4125930", lines)
        self.assertIn("app_license_request 4125930", lines)
        self.assertIn("app_info_update 1", lines)
        license_idx = lines.index("app_license_request 4125930")
        update_idx = next(
            idx
            for idx, line in enumerate(lines)
            if line.startswith("app_update 4125930")
        )
        self.assertLess(license_idx, update_idx)

        anon_lines = usl._build_item_runscript_lines(item, "anonymous", validate=False)
        self.assertNotIn("app_license_request 4125930", anon_lines)

    def test_bare_beta_password_redaction_gzip_webapi_and_explicit_language_type(self) -> None:
        import gzip
        import json

        app = usl.InstalledApp(
            appid="730",
            name="CS2",
            installdir="CS2",
            local_buildid="1",
            state_flags="4",
            branch="beta",
            manifest_path=Path("/tmp/appmanifest_730.acf"),
            had_platform_override=False,
        )
        self.assertIsInstance(app.explicit_language, str)
        self.assertEqual(app.explicit_language, "")

        # Bare beta_password echo (not only "-betapassword <pw>") is redacted in PTY/line relay
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib_dir = root / "SteamLibrary"
            steamapps = lib_dir / "steamapps"
            steamapps.mkdir(parents=True)
            acf_path = steamapps / "appmanifest_730.acf"
            acf_path.write_text(
                '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"CS2"\n'
                '\t"installdir"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"10"\n}\n',
                encoding="utf-8",
            )
            steamcmd_root = root / "steamcmd_home"
            (steamcmd_root / "linux32").mkdir(parents=True)
            (steamcmd_root / "linux32" / "steamcmd").write_text("", encoding="utf-8")
            (steamcmd_root / "steamapps").symlink_to(steamapps)
            fake_steamcmd = steamcmd_root / "steamcmd.sh"
            fake_steamcmd.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "from pathlib import Path\n"
                f"acf = Path({str(acf_path)!r})\n"
                "script = Path(sys.argv[2]).read_text(encoding='utf-8')\n"
                "if 'app_info_print 730' in script:\n"
                "    print('\"730\"')\n"
                "    print('{')\n"
                "    print('  \"common\" { \"name\" \"CS2\" \"type\" \"Game\" }')\n"
                "    print('  \"depots\" { \"branches\" { \"beta\" { \"buildid\" \"20\" \"pwdrequired\" \"1\" } } }')\n"
                "    print('}')\n"
                "if 'app_update 730' in script:\n"
                "    print('Checking beta password baresecret99 ok')\n"
                "    acf.write_text(\n"
                "        '\"AppState\"\\n{\\n\\t\"appid\"\\t\\t\"730\"\\n\\t\"name\"\\t\\t\"CS2\"\\n'\n"
                "        '\\t\"installdir\"\\t\\t\"CS2\"\\n\\t\"StateFlags\"\\t\\t\"4\"\\n'\n"
                "        '\\t\"buildid\"\\t\\t\"20\"\\n\\t\"SizeOnDisk\"\\t\\t\"1024\"\\n'\n"
                "        '\\t\"UserConfig\"\\n\\t{\\n\\t\\t\"BetaKey\"\\t\\t\"beta\"\\n\\t}\\n'\n"
                "        '\\t\"MountedConfig\"\\n\\t{\\n\\t\\t\"BetaKey\"\\t\\t\"beta\"\\n\\t}\\n}\\n',\n"
                "        encoding='utf-8',\n"
                "    )\n"
                "    print(\"Success! App '730' fully installed.\")\n",
                encoding="utf-8",
            )
            fake_steamcmd.chmod(fake_steamcmd.stat().st_mode | stat.S_IXUSR)
            import io
            from contextlib import redirect_stdout

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = usl.main(
                    [
                        str(lib_dir),
                        "--install",
                        "730",
                        "--branch",
                        "beta",
                        "--beta-password",
                        "baresecret99",
                        "--steamcmd",
                        str(fake_steamcmd),
                        "--steam-user",
                        "steamuser",
                        "--check-method",
                        "steamcmd",
                        "--lock-file",
                        str(root / "l.lock"),
                    ]
                )
            self.assertEqual(rc, usl.EXIT_OK_UPDATED)
            self.assertNotIn("baresecret99", buf.getvalue())

        # Gzip-compressed fetch_appinfo_via_webapi response
        raw_payload = json.dumps(
            {
                "data": {
                    "730": {
                        "common": {"name": "CS2", "type": "Game", "oslist": "windows"},
                        "config": {"installdir": "CS2"},
                        "depots": {"branches": {"public": {"buildid": "424242"}}},
                    }
                }
            }
        ).encode("utf-8")
        gz_bytes = gzip.compress(raw_payload)

        class FakeGzipResp:
            headers = {"Content-Encoding": "gzip"}

            def read(self) -> bytes:
                return gz_bytes

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=None):
            self.assertEqual(req.headers.get("Accept-encoding") or req.headers.get("Accept-Encoding"), "gzip")
            return FakeGzipResp()

        with patch.object(usl.urllib.request, "urlopen", side_effect=fake_urlopen):
            info = usl.fetch_appinfo_via_webapi("730", "public")
        assert info is not None
        self.assertEqual(info.buildid, "424242")

    def test_cli_rejects_check_only_with_install_or_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lib = Path(td)
            (lib / "steamapps" / "common").mkdir(parents=True)
            (lib / "steamapps" / "appmanifest_570.acf").write_text(
                '"AppState"\n{\n\t"appid"\t\t"570"\n\t"installdir"\t\t"Game"\n}\n',
                encoding="utf-8",
            )
            for conflicting in (["--uninstall", "570"], ["--install", "570"]):
                with self.assertRaises(SystemExit) as ctx:
                    usl.main([str(lib), "--check-only", *conflicting, "--lock-file", str(lib / "x.lock")])
                self.assertEqual(ctx.exception.code, 2)
            self.assertTrue((lib / "steamapps" / "appmanifest_570.acf").exists())

    def test_cli_batch_uninstall_removes_multiple_and_continues_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lib = Path(td)
            sa = lib / "steamapps"
            common = sa / "common"
            (common / "GameA").mkdir(parents=True)
            (common / "GameB").mkdir(parents=True)
            (sa / "appmanifest_570.acf").write_text(
                '"AppState"\n{\n\t"appid"\t"570"\n\t"name"\t"Dota 2"\n\t"installdir"\t"GameA"\n}\n',
                encoding="utf-8",
            )
            (sa / "appmanifest_730.acf").write_text(
                '"AppState"\n{\n\t"appid"\t"730"\n\t"name"\t"CS2"\n\t"installdir"\t"GameB"\n}\n',
                encoding="utf-8",
            )
            lock_p = lib / "steam.lock"
            rc_ok = usl.main([str(lib), "--uninstall", "570,730,570", "--lock-file", str(lock_p)])
            self.assertEqual(rc_ok, usl.EXIT_OK_UPDATED)
            self.assertFalse((sa / "appmanifest_570.acf").exists())
            self.assertFalse((sa / "appmanifest_730.acf").exists())
            self.assertFalse((common / "GameA").exists())
            self.assertFalse((common / "GameB").exists())

            # Partial error (228980 refused) still removes valid 440 and exits EXIT_ERROR
            (common / "GameC").mkdir(parents=True)
            (sa / "appmanifest_440.acf").write_text(
                '"AppState"\n{\n\t"appid"\t"440"\n\t"name"\t"TF2"\n\t"installdir"\t"GameC"\n}\n',
                encoding="utf-8",
            )
            rc_partial = usl.main([str(lib), "--uninstall", "228980,440", "--lock-file", str(lock_p)])
            self.assertEqual(rc_partial, usl.EXIT_ERROR)
            self.assertFalse((sa / "appmanifest_440.acf").exists())

    def test_detect_login_error_markers_and_fetch_appinfo_rejects_stale_cached_vdf(self) -> None:
        for marker in (
            "Enter the current code from your Steam Guard Mobile Authenticator app:",
            "Logging in user 'u' to Steam Public...FAILED (No Connection)",
            "Logging in user 'u' to Steam Public...FAILED (Service Unavailable)",
            "Logging in user 'u' to Steam Public...FAILED (Timeout)",
            "ERROR! Not logged on.",
            "Logging in user 'u' to Steam Public...FAILED (Account Locked)",
        ):
            self.assertIsNotNone(usl._detect_login_error(marker), msg=marker)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_steamcmd = root / "steamcmd.sh"
            fake_steamcmd.write_text(
                "#!/usr/bin/env python3\n"
                "print(\"Logging in user 'my_user' to Steam Public...FAILED (No Connection)\")\n"
                "print('\"730\"')\n"
                "print('{')\n"
                "print('  \"depots\" { \"branches\" { \"public\" { \"buildid\" \"999999\" } } }')\n"
                "print('}')\n",
                encoding="utf-8",
            )
            fake_steamcmd.chmod(fake_steamcmd.stat().st_mode | stat.S_IXUSR)
            app = usl.InstalledApp(
                appid="730",
                name="CS2",
                installdir="CS2",
                local_buildid="100",
                state_flags="4",
                branch="public",
                manifest_path=root / "appmanifest_730.acf",
                had_platform_override=False,
            )
            with self.assertRaises(RuntimeError) as ctx:
                usl.fetch_appinfo_via_steamcmd(fake_steamcmd, [app], "my_user", "windows")
            self.assertIn("FAILED (No Connection)", str(ctx.exception))

    def test_update_outdated_apps_rejects_failed_validate_login_error_and_prepatched_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steamapps = root / "SteamLibrary" / "steamapps"
            (steamapps / "common" / "CS2").mkdir(parents=True)
            (steamapps / "common" / "CS2" / "cs2.exe").write_text("x", encoding="utf-8")
            acf_path = steamapps / "appmanifest_730.acf"
            acf_path.write_text(
                '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"CS2"\n'
                '\t"installdir"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"100"\n'
                '\t"SizeOnDisk"\t\t"1024"\n'
                '\t"InstalledDepots"\n\t{\n\t\t"731"\n\t\t{\n\t\t\t"manifest"\t\t"1"\n\t\t\t"size"\t\t"1024"\n\t\t}\n\t}\n}\n',
                encoding="utf-8",
            )
            steamcmd_root = root / "steamcmd_home"
            (steamcmd_root / "linux32").mkdir(parents=True)
            fake_steamcmd = steamcmd_root / "steamcmd.sh"
            fake_steamcmd.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_steamcmd.chmod(0o755)

            app = usl.parse_manifest_file(acf_path)
            assert app is not None
            remote_info = usl.RemoteAppInfo(
                appid="730",
                name="CS2",
                app_type="Game",
                buildid="100",
                parent_appid=None,
                is_optional_dlc=False,
                oslist=("windows",),
                dlc_depots_by_dlc={},
                source="webapi",
                has_untagged_platform_depot=True,
            )
            item = usl.CheckResult(
                app=app,
                remote_buildid="100",
                source="webapi",
                needs_update=True,
                reason="validate requested",
                had_manifest_before=True,
                remote_info=remote_info,
            )

            # 1) --validate failures with pre-existing StateFlags=4 must NOT report success
            for ret_code, out_text in (
                (0, "ERROR! Failed to install app '730' (Disk write failure)\n"),
                (0, "Steam>Error! App '730' state is 0x202 after update job.\n"),
                (7, "Downloading...\n"),
                (0, "Nothing printed\n"),
                (0, "Logging in user 'u' to Steam Public...FAILED (No Connection)\n"),
            ):
                with patch.object(usl, "run_steamcmd_pty", return_value=(ret_code, out_text)):
                    succ, fail = usl.update_outdated_apps(
                        steamcmd_bin=fake_steamcmd,
                        steamcmd_root=steamcmd_root,
                        steamapps_dir=steamapps,
                        outdated=[item],
                        steam_user="steamuser",
                        platform="windows",
                        validate=True,
                    )
                self.assertEqual(succ, [], msg=(ret_code, out_text))
                self.assertEqual(len(fail), 1, msg=(ret_code, out_text))

            # Clean --validate with explicit Success! line succeeds
            with patch.object(
                usl,
                "run_steamcmd_pty",
                return_value=(0, "Success! App '730' fully installed.\n"),
            ):
                succ_ok, fail_ok = usl.update_outdated_apps(
                    steamcmd_bin=fake_steamcmd,
                    steamcmd_root=steamcmd_root,
                    steamapps_dir=steamapps,
                    outdated=[item],
                    steam_user="steamuser",
                    platform="windows",
                    validate=True,
                )
            self.assertEqual(len(succ_ok), 1)
            self.assertEqual(fail_ok, [])

            # 2) Failed pre-patched branch switch to public (same buildid, NO MountedConfig)
            acf_path.write_text(
                '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"CS2"\n'
                '\t"installdir"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"100"\n'
                '\t"SizeOnDisk"\t\t"1024"\n'
                '\t"UserConfig"\n\t{\n\t\t"BetaKey"\t\t"beta"\n\t}\n}\n',
                encoding="utf-8",
            )
            beta_app = usl.parse_manifest_file(acf_path)
            assert beta_app is not None
            beta_app.branch = "public"
            beta_item = usl.CheckResult(
                app=beta_app,
                remote_buildid="100",
                source="steamcmd",
                needs_update=True,
                reason="branch beta -> public",
                remote_info=remote_info,
            )
            with patch.object(
                usl,
                "run_steamcmd_pty",
                return_value=(0, "ERROR! Failed to install app '730' (No subscription)\n"),
            ):
                succ_br, fail_br = usl.update_outdated_apps(
                    steamcmd_bin=fake_steamcmd,
                    steamcmd_root=steamcmd_root,
                    steamapps_dir=steamapps,
                    outdated=[beta_item],
                    steam_user="steamuser",
                    platform="windows",
                    validate=False,
                )
            self.assertEqual(succ_br, [])
            self.assertEqual(len(fail_br), 1)
            reverted_br = usl.parse_manifest_file(acf_path)
            assert reverted_br is not None
            self.assertEqual(reverted_br.branch, "beta")

            # 3) Failed pre-patched language switch on game with requires_language == False
            acf_path.write_text(
                '"AppState"\n{\n\t"appid"\t\t"730"\n\t"name"\t\t"CS2"\n'
                '\t"installdir"\t\t"CS2"\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"100"\n'
                '\t"SizeOnDisk"\t\t"1024"\n'
                '\t"UserConfig"\n\t{\n\t\t"language"\t\t"english"\n\t}\n}\n',
                encoding="utf-8",
            )
            lang_app = usl.parse_manifest_file(acf_path)
            assert lang_app is not None
            lang_app.target_language = "japanese"
            lang_item = usl.CheckResult(
                app=lang_app,
                remote_buildid="100",
                source="steamcmd",
                needs_update=True,
                reason="language english -> japanese",
                remote_info=remote_info,
            )
            self.assertFalse(remote_info.requires_language)
            with patch.object(
                usl,
                "run_steamcmd_pty",
                return_value=(1, "FAILED (No Connection)\n"),
            ):
                succ_lg, fail_lg = usl.update_outdated_apps(
                    steamcmd_bin=fake_steamcmd,
                    steamcmd_root=steamcmd_root,
                    steamapps_dir=steamapps,
                    outdated=[lang_item],
                    steam_user="steamuser",
                    platform="windows",
                    validate=False,
                )
            self.assertEqual(succ_lg, [])
            self.assertEqual(len(fail_lg), 1)
            reverted_lg = usl.parse_manifest_file(acf_path)
            assert reverted_lg is not None
            self.assertEqual(reverted_lg.language, "english")

    def test_fetch_appinfo_via_webapi_catches_http_exception(self) -> None:
        import http.client

        for exc in (
            http.client.IncompleteRead(b"partial"),
            http.client.RemoteDisconnected("closed"),
            http.client.BadStatusLine("bad"),
        ):
            with patch.object(usl.urllib.request, "urlopen", side_effect=exc):
                self.assertIsNone(usl.fetch_appinfo_via_webapi("730", "public"))

    def test_resolve_target_language_prefers_installed_base_depot_language(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            acf = Path(tmp) / "appmanifest_4125930.acf"
            acf.write_text('"AppState"\n{\n\t"appid"\t"4125930"\n}\n', encoding="utf-8")
            app = usl.InstalledApp(
                appid="4125930",
                name="Region Game",
                installdir="RegionGame",
                local_buildid="100",
                state_flags="4",
                branch="public",
                manifest_path=acf,
                had_platform_override=False,
                installed_depots=frozenset({"1002"}),
                language="",
                explicit_language="",
            )
            info = usl.RemoteAppInfo(
                appid="4125930",
                name="Region Game",
                app_type="Game",
                buildid="100",
                parent_appid=None,
                is_optional_dlc=False,
                platform_depot_languages=("english", "japanese"),
                platform_depots={
                    "1001": {"language": "english"},
                    "1002": {"language": "japanese"},
                },
            )
            self.assertTrue(info.requires_language)
            self.assertEqual(usl._resolve_target_language(app, info), "japanese")

    def test_download_staging_mixed_case_and_post_update_manifest_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            steamapps = root / "SteamLibrary" / "steamapps"
            steamapps.mkdir(parents=True)
            staging_root = root / "staging"
            (steamapps / "Downloading").mkdir()
            (steamapps / "Downloading" / "state_730_1.patch").write_text("p", encoding="utf-8")
            (steamapps / "Temp").mkdir()

            staging = usl.DownloadStaging(steamapps, staging_root)
            staging.prepare()
            self.assertFalse((steamapps / "Downloading").exists())
            self.assertTrue((steamapps / "downloading").is_symlink())
            self.assertTrue((staging_root / "downloading" / "state_730_1.patch").is_file())
            staging.finalize(success=True, appids=["730"])
            self.assertTrue((steamapps / "downloading").is_dir())
            self.assertFalse((steamapps / "downloading").is_symlink())
            self.assertFalse((steamapps / "Downloading").exists())

            orig_acf = steamapps / "AppManifest_730.acf"
            orig_acf.write_text('"AppState"\n{\n\t"appid"\t"730"\n}\n', encoding="utf-8")
            canon_acf = steamapps / "appmanifest_730.acf"
            canon_acf.write_text('"AppState"\n{\n\t"appid"\t"730"\n}\n', encoding="utf-8")
            os.utime(orig_acf, (1000, 1000))
            os.utime(canon_acf, (2000, 2000))
            app = usl.InstalledApp(
                appid="730",
                name="CS2",
                installdir="CS2",
                local_buildid="100",
                state_flags="4",
                branch="public",
                manifest_path=orig_acf,
                had_platform_override=False,
            )
            item = usl.CheckResult(
                app=app,
                remote_buildid="100",
                source="steamcmd",
                needs_update=False,
                reason="ok",
            )
            resolved = usl._resolve_post_update_manifest(steamapps, item)
            self.assertEqual(resolved, canon_acf)
            self.assertFalse(orig_acf.exists())

    def test_extract_dlc_depots_from_appinfo_language_filter(self) -> None:
        app_node = {
            "common": {"name": "Game", "type": "Game"},
            "depots": {
                "1001": {
                    "dlcappid": "7301",
                    "config": {"oslist": "windows", "language": "japanese"},
                    "manifests": {"public": {"gid": "1"}},
                }
            },
        }
        self.assertEqual(
            usl.extract_dlc_depots_from_appinfo(app_node, "public", "windows"),
            {},
        )
        self.assertEqual(
            usl.extract_dlc_depots_from_appinfo(app_node, "public", "windows", language="japanese"),
            {"7301": frozenset({"1001"})},
        )
        self.assertEqual(
            usl.extract_dlc_depots_from_appinfo(app_node, "public", "windows", language=None),
            {"7301": frozenset({"1001"})},
        )
        self.assertEqual(
            usl.extract_dlc_depots_from_appinfo(app_node, "public", "windows", language="*"),
            {"7301": frozenset({"1001"})},
        )
        info = usl.parse_remote_appinfo("730", app_node, "public", "windows", source="webapi")
        self.assertEqual(info.dlc_depots_by_dlc, {"7301": frozenset({"1001"})})

    def test_corrupted_vdf_handling_in_manifest_and_user_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deep = '"a"\n' + "{\n" * 80 + "}\n" * 80
            bad_acf = root / "appmanifest_730.acf"
            bad_acf.write_text(deep, encoding="utf-8")
            self.assertIsNone(usl.parse_manifest_file(bad_acf))

            cfg_dir = root / "config"
            cfg_dir.mkdir()
            (cfg_dir / "loginusers.vdf").write_text(deep, encoding="utf-8")
            (cfg_dir / "config.vdf").write_text(deep, encoding="utf-8")
            self.assertIsNone(usl.detect_cached_steam_user(extra_config_dirs=[cfg_dir]))

    def test_patch_manifest_user_config_single_line_multi_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            acf = Path(tmp) / "appmanifest_730.acf"
            acf.write_text(
                '"AppState"\n{\n\t"appid"\t"730"\n\t"UserConfig" { "language" "english" "BetaKey" "beta" "Other" "BetaKey" }\n}\n',
                encoding="utf-8",
            )
            changed = usl.patch_manifest_user_config(acf, {"BetaKey": "next"})
            self.assertTrue(changed)
            parsed = usl.parse_vdf(acf.read_text(encoding="utf-8"))
            uc = usl.get_ci(usl.get_ci(parsed, "AppState"), "UserConfig")
            self.assertEqual(uc["BetaKey"], "next")
            self.assertEqual(uc["Other"], "BetaKey")

            changed2 = usl.patch_manifest_user_config(acf, {"BetaKey": None, "language": None})
            self.assertTrue(changed2)
            parsed2 = usl.parse_vdf(acf.read_text(encoding="utf-8"))
            uc2 = usl.get_ci(usl.get_ci(parsed2, "AppState"), "UserConfig")
            self.assertNotIn("BetaKey", uc2)
            self.assertNotIn("language", uc2)
            self.assertEqual(uc2["Other"], "BetaKey")


if __name__ == "__main__":
    unittest.main()
