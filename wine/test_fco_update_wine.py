#!/usr/bin/env python3
"""Unit and workflow tests for wine/fco_update_wine.py and Wine setup/wrapper scripts."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image

REPO_DIR = Path(__file__).resolve().parent.parent
WINE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO_DIR))
sys.path.insert(0, str(WINE_DIR))

import fco_update_wine as fcow


class TestFcoWineHelpers(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_resolve_prefix_root_and_ensure_drive_e(self) -> None:
        flat = self.root / "flat_pfx"
        (flat / "drive_c").mkdir(parents=True)
        self.assertEqual(fcow.resolve_prefix_root(flat), flat)

        heroic = self.root / "heroic_pfx"
        (heroic / "pfx" / "drive_c").mkdir(parents=True)
        self.assertEqual(fcow.resolve_prefix_root(heroic), heroic / "pfx")

        mount_dir = self.root / "mnt_master"
        mount_dir.mkdir()
        link = fcow.ensure_drive_e(flat, mount_dir)
        self.assertTrue(link.is_symlink())
        self.assertEqual(os.readlink(link), os.path.realpath(str(mount_dir)))
        # Idempotent call succeeds
        self.assertEqual(fcow.ensure_drive_e(flat, mount_dir), link)

        # Refuses to overwrite non-empty real directory
        bad_pfx = self.root / "bad_pfx"
        (bad_pfx / "dosdevices" / "e:").mkdir(parents=True)
        (bad_pfx / "dosdevices" / "e:" / "keep.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            fcow.ensure_drive_e(bad_pfx, mount_dir)

    def test_resolve_wine_runtime_umu_and_wine(self) -> None:
        fake_umu = self.root / "umu-run"
        fake_umu.write_text("#!/bin/sh\n", encoding="utf-8")
        fake_umu.chmod(0o755)
        fake_proton = self.root / "GE-Proton-10"
        (fake_proton / "files" / "bin").mkdir(parents=True)
        fake_ws = fake_proton / "files" / "bin" / "wineserver"
        fake_ws.write_text("#!/bin/sh\n", encoding="utf-8")
        fake_ws.chmod(0o755)

        rt = fcow.resolve_wine_runtime("umu", umu_bin=str(fake_umu), proton_dir=str(fake_proton))
        self.assertEqual(rt.kind, "umu")
        self.assertEqual(rt.executable, str(fake_umu))
        self.assertEqual(rt.proton_path, str(fake_proton))
        self.assertEqual(rt.wineserver_bin, str(fake_ws))
        env = rt.build_env(self.root / "pfx", winepath="C:\\a;C:\\b", display=":99")
        self.assertEqual(env["GAMEID"], "umu-0")
        self.assertEqual(env["PROTONFIXES_DISABLE"], "1")
        self.assertEqual(env["PROTON_USE_WINED3D"], "1")
        self.assertEqual(env["PROTONPATH"], str(fake_proton))
        self.assertEqual(env["WINEPATH"], "C:\\a;C:\\b")
        self.assertEqual(env["DISPLAY"], ":99")

        # Built-in tool lookup resolves .exe paths for umu-run when present
        sys32 = self.root / "pfx" / "drive_c" / "windows" / "system32"
        sys32.mkdir(parents=True)
        wf_exe = sys32 / "winefile.exe"
        wf_exe.write_bytes(b"MZ")
        self.assertEqual(rt.build_tool_command("winefile", prefix_root=self.root / "pfx"), [str(fake_umu), str(wf_exe)])
        self.assertEqual(rt.build_tool_command("reg", "export", prefix_root=self.root / "pfx"), [str(fake_umu), "reg.exe", "export"])

        fake_wine = self.root / "wine"
        fake_wine.write_text("#!/bin/sh\n", encoding="utf-8")
        fake_wine.chmod(0o755)
        rt_wine = fcow.resolve_wine_runtime("wine", wine_bin=str(fake_wine))
        self.assertEqual(rt_wine.kind, "wine")
        self.assertEqual(rt_wine.executable, str(fake_wine))

    def test_find_latest_gxxupdate_and_build_winepath(self) -> None:
        pfx = self.root / "pfx"
        garena = pfx / fcow.GARENA_REL_DIR
        v_old = garena / "2.0.1909.900"
        v_new = garena / "2.0.1909.2618"
        (v_old).mkdir(parents=True)
        (v_new / "libs" / "platforms").mkdir(parents=True)
        (v_old / "gxxupdate.exe").write_bytes(b"MZ")
        (v_new / "gxxupdate.exe").write_bytes(b"MZ")
        (v_new / "libs" / "Qt5Core.dll").write_bytes(b"DLL")
        (v_new / "libs" / "platforms" / "qwindows.dll").write_bytes(b"DLL")

        latest = fcow.find_latest_gxxupdate(pfx)
        self.assertEqual(latest, v_new / "gxxupdate.exe")

        winepath = fcow.build_winepath(v_new, pfx)
        parts = winepath.split(";")
        self.assertIn(r"C:\Program Files (x86)\Garena\Garena\2.0.1909.2618", parts)
        self.assertIn(r"C:\Program Files (x86)\Garena\Garena\2.0.1909.2618\libs", parts)
        self.assertIn(r"C:\Program Files (x86)\Garena\Garena\2.0.1909.2618\libs\platforms", parts)

    def test_detect_ui_state_ocr_and_button_geometry(self) -> None:
        img = Image.new("RGB", (1280, 720), color=(30, 30, 30))
        rect = (340, 210, 940, 510)  # 600x300 window

        # Button center above action bar is clamped back to bottom bar center
        self.assertEqual(fcow.resolve_update_button(rect, (640, 300)), (640, 489))
        # Button center inside bottom action bar is preserved
        self.assertEqual(fcow.resolve_update_button(rect, (660, 490)), (660, 490))

        with patch.object(
            fcow,
            "_ocr_image_tsv",
            return_value=(
                "garena update no app needs to update!",
                [],
            ),
        ):
            st, btn = fcow.detect_ui_state(img, win_rect=rect)
        self.assertEqual(st, "NO_UPDATE")
        self.assertIsNone(btn)

        tsv_words = [
            {"text": "update", "left": 220, "top": 270, "width": 50, "height": 18},
            {"text": "app", "left": 276, "top": 270, "width": 30, "height": 18},
            {"text": "selected", "left": 312, "top": 270, "width": 68, "height": 18},
        ]
        with patch.object(
            fcow,
            "_ocr_image_tsv",
            return_value=("fc online pending update app selected", tsv_words),
        ):
            st2, btn2 = fcow.detect_ui_state(img, win_rect=rect)
        self.assertEqual(st2, "UPDATING")
        # Offset (340, 210) + center of [220..380, 270..288] = (340+300, 210+279) = (640, 489)
        self.assertEqual(btn2, (640, 489))

        with patch.object(
            fcow,
            "_ocr_image_tsv",
            return_value=("congratulations! 1 app updated", []),
        ):
            st3, _ = fcow.detect_ui_state(img, win_rect=rect)
        self.assertEqual(st3, "UPDATED")

    def test_click_update_button_verifies_pixel_change_and_saves_diag_on_fail(self) -> None:
        img_before = Image.new("RGB", (1280, 720), color=(20, 20, 20))
        img_after = Image.new("RGB", (1280, 720), color=(250, 250, 250))
        diag_dir = self.root / "diag"

        with (
            patch.object(fcow.shutil, "which", return_value="/usr/bin/xdotool"),
            patch.object(fcow, "_find_updater_window", return_value=("101", (340, 210, 940, 510))),
            patch.object(fcow, "_activate_window"),
            patch.object(fcow, "capture_display_image", side_effect=[img_before, img_before, img_after]),
            patch.object(fcow, "detect_ui_state", side_effect=[("UPDATING", (640, 490)), (None, None)]),
            patch.object(fcow.subprocess, "run"),
            patch.object(fcow.time, "sleep"),
        ):
            ok = fcow.click_update_button(":99", diag_dir=diag_dir)
        self.assertTrue(ok)

        # Unchanged pixels across all retries -> returns False and writes diagnostic PNG
        with (
            patch.object(fcow.shutil, "which", return_value="/usr/bin/xdotool"),
            patch.object(fcow, "_find_updater_window", return_value=("101", (340, 210, 940, 510))),
            patch.object(fcow, "_activate_window"),
            patch.object(fcow, "capture_display_image", return_value=img_before),
            patch.object(fcow, "detect_ui_state", return_value=("UPDATING", (640, 490))),
            patch.object(fcow.subprocess, "run"),
            patch.object(fcow.time, "sleep"),
        ):
            fail = fcow.click_update_button(":99", diag_dir=diag_dir, max_attempts=2)
        self.assertFalse(fail)
        self.assertTrue((diag_dir / "last_click_failed.png").is_file())

    def test_activate_window_never_clicks_titlebar_and_click_rejects_window_drag(self) -> None:
        cmds: list[list[str]] = []

        def record_run(cmd, **_kwargs):
            cmds.append(list(cmd))
            return MagicMock(returncode=0)

        # On-screen window: raises/activates/focuses without any title-bar mouse click or windowmove
        with (
            patch.object(fcow.shutil, "which", return_value="/usr/bin/xdotool"),
            patch.object(fcow.subprocess, "run", side_effect=record_run),
            patch.object(fcow.time, "sleep"),
        ):
            fcow._activate_window(":99", "101", (340, 210, 940, 510))

        flat = [" ".join(c) for c in cmds]
        self.assertFalse(any("click" in c or "mousedown" in c for c in flat), msg=str(flat))
        self.assertFalse(any("windowmove" in c for c in flat), msg=str(flat))
        self.assertFalse(any("--sync" in c for c in flat), msg=str(flat))
        self.assertTrue(any("windowactivate 101" in c for c in flat), msg=str(flat))

        # Off-screen dragged window (e.g. y=478..778 on 1280x720): moved back to center (339, 210)
        cmds.clear()
        with (
            patch.object(fcow.shutil, "which", return_value="/usr/bin/xdotool"),
            patch.object(fcow.subprocess, "run", side_effect=record_run),
            patch.object(fcow.time, "sleep"),
        ):
            fcow._activate_window(":99", "101", (439, 478, 1041, 778))
        flat_off = [" ".join(c) for c in cmds]
        self.assertTrue(any("windowmove 101 339 210" in c for c in flat_off), msg=str(flat_off))
        self.assertFalse(any("--sync" in c for c in flat_off), msg=str(flat_off))

        # Regression: if the window moves during a click attempt (stuck WM move grab),
        # pixel differences in the old crop must NOT be accepted as a button click;
        # attempt 1 recenters and attempt 2 clicks the restored window cleanly.
        img_before = Image.new("RGB", (1280, 720), color=(20, 20, 20))
        img_dragged = Image.new("RGB", (1280, 720), color=(180, 180, 180))
        img_clicked = Image.new("RGB", (1280, 720), color=(250, 250, 250))
        rects = iter(
            [
                # Attempt 1: initial, post-activate, post-click (dragged down to 440, 478!)
                ("101", (340, 210, 940, 510)),
                ("101", (340, 210, 940, 510)),
                ("101", (440, 478, 1040, 778)),
                # Attempt 2: recentered at (340, 210), stays at (340, 210) after click
                ("101", (340, 210, 940, 510)),
                ("101", (340, 210, 940, 510)),
                ("101", (340, 210, 940, 510)),
            ]
        )
        cmds.clear()
        with (
            patch.object(fcow.shutil, "which", return_value="/usr/bin/xdotool"),
            patch.object(fcow, "_find_updater_window", side_effect=lambda _d: next(rects)),
            patch.object(
                fcow,
                "capture_display_image",
                side_effect=[img_before, img_dragged, img_before, img_before, img_clicked],
            ),
            patch.object(
                fcow,
                "detect_ui_state",
                side_effect=[("UPDATING", (639, 490)), ("UPDATING", (639, 490)), (None, None)],
            ),
            patch.object(fcow.subprocess, "run", side_effect=record_run),
            patch.object(fcow.time, "sleep"),
        ):
            ok_after_recover = fcow.click_update_button(":99", max_attempts=2)
        self.assertTrue(ok_after_recover)
        flat_recover = [" ".join(c) for c in cmds]
        self.assertTrue(
            any("windowmove 101 340 210" in c for c in flat_recover),
            msg=str(flat_recover),
        )
        # Regression: xdotool mousemove must NEVER use --sync (hangs forever when already at target)
        self.assertFalse(any("--sync" in c for c in flat_recover), msg=str(flat_recover))

        # Minor 2-LSB hover fade-in tail must NOT count as a UI reaction
        img_hover_tail = Image.new("RGB", (1280, 720), color=(22, 22, 22))
        self.assertFalse(fcow._region_changed(img_before, img_hover_tail, (580, 315, 356, 191)))
        self.assertTrue(fcow._region_changed(img_before, img_clicked, (580, 315, 356, 191)))

        # Unstarted pending check distinguishes idle Pending screen from active Downloading screen
        with patch.object(
            fcow,
            "_ocr_image_tsv",
            return_value=("garena update games status 32837 pending update app selected", []),
        ):
            self.assertTrue(fcow._is_update_still_unstarted(img_before, (340, 210, 940, 510)))
        with patch.object(
            fcow,
            "_ocr_image_tsv",
            return_value=("garena update games status 32837 downloading 12% update app selected", []),
        ):
            self.assertFalse(fcow._is_update_still_unstarted(img_before, (340, 210, 940, 510)))

    def test_sync_and_import_garena_metadata_guards_empty_source(self) -> None:
        pfx = self.root / "pfx"
        mnt = self.root / "mnt"
        mnt.mkdir()
        (pfx / fcow.GARENA_PDATA_REL).mkdir(parents=True)
        # Empty source must NOT overwrite existing master metadata
        (mnt / fcow.GAME_PDATA_DIR_NAME).mkdir()
        sentinel = mnt / fcow.GAME_PDATA_DIR_NAME / "existing.db"
        sentinel.write_text("keep", encoding="utf-8")

        self.assertFalse(fcow.sync_pdata_to_master(pfx, mnt))
        self.assertTrue(sentinel.is_file())

        # Non-empty source mirrors into _garena_pdata while keeping _garena_reg.reg
        reg_file = mnt / fcow.GAME_PDATA_DIR_NAME / fcow.REG_EXPORT_FILENAME
        reg_file.write_text("Windows Registry Editor Version 5.00\r\n", encoding="utf-8")
        (pfx / fcow.GARENA_PDATA_REL / "gxx.db").write_text("new-db", encoding="utf-8")
        with patch.object(fcow.shutil, "which", return_value=None):
            self.assertTrue(fcow.sync_pdata_to_master(pfx, mnt))
        self.assertTrue((mnt / fcow.GAME_PDATA_DIR_NAME / "gxx.db").is_file())
        self.assertFalse(sentinel.exists())
        self.assertTrue(reg_file.is_file())

        # Import restores metadata, _garena_app, and runs regedit /S
        pfx2 = self.root / "pfx2"
        pfx2.mkdir()
        app_bk = mnt / fcow.GAME_PDATA_DIR_NAME / fcow.APP_BACKUP_DIR_NAME
        app_bk.mkdir()
        (app_bk / "Garena.exe").write_bytes(b"MZ")
        rt = fcow.WineRuntime(kind="wine", executable="/usr/bin/wine")
        with (
            patch.object(fcow.shutil, "which", return_value=None),
            patch.object(fcow.subprocess, "run") as mock_run,
        ):
            self.assertTrue(fcow.import_from_master(rt, pfx2, mnt))
        self.assertTrue((pfx2 / fcow.GARENA_PDATA_REL / "gxx.db").is_file())
        self.assertTrue((pfx2 / fcow.GARENA_REL_DIR / "Garena.exe").is_file())
        reg_calls = [c.args[0] for c in mock_run.call_args_list]
        self.assertTrue(any("regedit" in cmd for cmd in reg_calls))

    def test_run_update_workflow_exit_codes_and_live_artifacts(self) -> None:
        pfx = self.root / "pfx"
        mnt = self.root / "mnt"
        mnt.mkdir()
        (pfx / fcow.GARENA_PDATA_REL).mkdir(parents=True)
        (pfx / fcow.GARENA_PDATA_REL / "meta.dat").write_text("v1", encoding="utf-8")
        live_frame = self.root / "live.jpg"
        sess_file = self.root / "session.json"
        status_log = self.root / "status.log"
        video_dir = self.root / "videos"
        arch_dir = self.root / "arch"

        img = Image.new("RGB", (1280, 720), color=(40, 80, 120))
        rt = fcow.WineRuntime(kind="umu", executable="/usr/bin/umu-run", proton_path="UMU-Proton")

        class FakeVDisp:
            def __init__(self, **kwargs) -> None:
                self.display = ":99"
                self.live_frame_path = kwargs.get("live_frame_path")
                self.session_file = kwargs.get("session_file")

            def __enter__(self):
                if self.session_file:
                    fcow._atomic_write_json(self.session_file, {"active": True, "display": ":99"})
                return self

            def publish_live_frame(self, image) -> None:
                if self.live_frame_path and image is not None:
                    image.save(self.live_frame_path, format="JPEG")

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                if self.session_file:
                    fcow._atomic_write_json(self.session_file, {"active": False, "display": ":99"})

        fake_proc = MagicMock()
        fake_proc.poll.return_value = None

        # 1) NO_UPDATE -> exit 0
        with (
            patch.object(fcow, "has_ui_detector", return_value=(True, "tesseract OCR")),
            patch.object(fcow, "resolve_wine_runtime", return_value=rt),
            patch.object(fcow, "wait_for_internet", return_value=True),
            patch.object(fcow, "VirtualDisplaySession", FakeVDisp),
            patch.object(fcow, "launch_gxxupdate", return_value=fake_proc),
            patch.object(fcow, "_find_updater_window", return_value=("10", (100, 100, 700, 400))),
            patch.object(fcow, "capture_display_image", return_value=img),
            patch.object(fcow, "detect_ui_state", return_value=("NO_UPDATE", None)),
            patch.object(fcow, "stop_wineserver") as mock_ws,
            patch.object(fcow.time, "sleep"),
        ):
            rc_no = fcow.main(
                [
                    "--mode",
                    "update",
                    "--game-mount",
                    str(mnt),
                    "--prefix",
                    str(pfx),
                    "--live-frame",
                    str(live_frame),
                    "--session-file",
                    str(sess_file),
                    "--status-log",
                    str(status_log),
                    "--video-dir",
                    str(video_dir),
                    "--archive-log-dir",
                    str(arch_dir),
                ]
            )
        self.assertEqual(rc_no, 0)
        mock_ws.assert_called_once()
        self.assertTrue(live_frame.is_file())
        self.assertFalse(json.loads(sess_file.read_text(encoding="utf-8"))["active"])
        self.assertIn("STATUS=NO_UPDATE", status_log.read_text(encoding="utf-8"))
        self.assertEqual(len(list(arch_dir.glob("fco-wine-*.log"))), 1)

        # 2) UPDATING -> click -> UPDATED -> exit 20 and sync metadata
        with (
            patch.object(fcow, "has_ui_detector", return_value=(True, "tesseract OCR")),
            patch.object(fcow, "resolve_wine_runtime", return_value=rt),
            patch.object(fcow, "wait_for_internet", return_value=True),
            patch.object(fcow, "VirtualDisplaySession", FakeVDisp),
            patch.object(fcow, "launch_gxxupdate", return_value=fake_proc),
            patch.object(fcow, "_find_updater_window", return_value=("10", (100, 100, 700, 400))),
            patch.object(fcow, "capture_display_image", return_value=img),
            patch.object(
                fcow,
                "detect_ui_state",
                side_effect=[("UPDATING", (400, 380)), ("UPDATED", None)],
            ),
            patch.object(fcow, "click_update_button", return_value=True),
            patch.object(fcow, "sync_pdata_to_master", return_value=True) as mock_sync,
            patch.object(fcow, "stop_wineserver"),
            patch.object(fcow.time, "sleep"),
        ):
            rc_upd = fcow.main(
                [
                    "--mode",
                    "update",
                    "--game-mount",
                    str(mnt),
                    "--prefix",
                    str(pfx),
                    "--live-frame",
                    str(live_frame),
                    "--session-file",
                    str(sess_file),
                    "--status-log",
                    str(status_log),
                    "--video-dir",
                    str(video_dir),
                ]
            )
        self.assertEqual(rc_upd, fcow.CHANGED_EXIT_CODE)
        mock_sync.assert_called_once()
        self.assertIn("STATUS=UPDATED", status_log.read_text(encoding="utf-8"))

    def test_run_setup_workflow_flushes_metadata_even_on_sigterm_abort(self) -> None:
        pfx = self.root / "pfx_setup"
        mnt = self.root / "mnt_setup"
        mnt.mkdir()
        (pfx / fcow.GARENA_REL_DIR).mkdir(parents=True)
        (pfx / fcow.GARENA_REL_DIR / "Garena.exe").write_bytes(b"MZ")
        (pfx / fcow.GARENA_PDATA_REL).mkdir(parents=True)
        (pfx / fcow.GARENA_PDATA_REL / "fc.db").write_text("linked", encoding="utf-8")

        rt = fcow.WineRuntime(kind="wine", executable="/usr/bin/wine")
        fake_garena = MagicMock()
        poll_calls = {"n": 0}

        def fake_poll():
            poll_calls["n"] += 1
            if poll_calls["n"] == 2:
                raise SystemExit(143)
            return None

        # Simulate user clicking "Finish & Save Setup" (SIGTERM -> SystemExit(143)) while Garena runs
        fake_garena.poll.side_effect = fake_poll

        class FakeVDisp:
            def __init__(self, **kwargs) -> None:
                self.display = ":99"

            def __enter__(self):
                return self

            def publish_live_frame(self, _img) -> None:
                pass

            def __exit__(self, exc_type, exc_val, exc_tb) -> None:
                pass

        with (
            patch.object(fcow, "resolve_wine_runtime", return_value=rt),
            patch.object(fcow, "VirtualDisplaySession", FakeVDisp),
            patch.object(fcow.subprocess, "Popen", return_value=fake_garena),
            patch.object(fcow, "capture_display_image", return_value=None),
            patch.object(fcow, "sync_pdata_to_master", return_value=True) as mock_sync,
            patch.object(fcow, "export_garena_registry", return_value=True) as mock_reg,
            patch.object(fcow, "stop_wineserver") as mock_ws,
            patch.object(fcow.time, "sleep"),
        ):
            with self.assertRaises(SystemExit) as ctx:
                fcow.main(
                    [
                        "--mode",
                        "setup",
                        "--game-mount",
                        str(mnt),
                        "--prefix",
                        str(pfx),
                        "--status-log",
                        "none",
                    ]
                )
        self.assertEqual(ctx.exception.code, 143)
        mock_sync.assert_called_once()
        mock_reg.assert_called_once()
        self.assertGreaterEqual(mock_ws.call_count, 2)

        # Failed installer does not fall through to winefile or return 0
        pfx_fail = self.root / "pfx_fail"
        inst_exe = self.root / "Garena.exe"
        inst_exe.write_bytes(b"MZ")
        fail_proc = MagicMock()
        fail_proc.poll.return_value = 1
        fail_proc.returncode = 1
        with (
            patch.object(fcow, "resolve_wine_runtime", return_value=rt),
            patch.object(fcow, "VirtualDisplaySession", FakeVDisp),
            patch.object(fcow.subprocess, "Popen", return_value=fail_proc) as mock_popen,
            patch.object(fcow, "capture_display_image", return_value=None),
            patch.object(fcow, "stop_wineserver"),
            patch.object(fcow.time, "sleep"),
        ):
            rc_fail = fcow.main(
                [
                    "--mode",
                    "setup",
                    "--game-mount",
                    str(mnt),
                    "--prefix",
                    str(pfx_fail),
                    "--installer",
                    str(inst_exe),
                    "--status-log",
                    "none",
                ]
            )
        self.assertEqual(rc_fail, 1)
        mock_popen.assert_called_once()

    def test_prune_old_recordings_and_shell_scripts_cli(self) -> None:
        vdir = self.root / "rec"
        vdir.mkdir()
        for idx in range(5):
            p = vdir / f"fco-2026122{idx}-040000-update.mp4"
            p.write_bytes(b"mp4")
            os.utime(p, (1000 + idx, 1000 + idx))
        fcow.prune_old_recordings(vdir, 2)
        remaining = sorted(p.name for p in vdir.glob("*.mp4"))
        self.assertEqual(
            remaining,
            ["fco-20261223-040000-update.mp4", "fco-20261224-040000-update.mp4"],
        )

        deps_sh = WINE_DIR / "install_wine_deps.sh"
        res_deps_print = subprocess.run(
            ["bash", str(deps_sh), "--print"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("xvfb", res_deps_print.stdout)
        self.assertIn("tesseract-ocr", res_deps_print.stdout)
        self.assertIn("umu-run", res_deps_print.stdout)

        res_deps_check = subprocess.run(
            ["bash", str(deps_sh), "--check"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("FC Online Wine System Dependencies Check", res_deps_check.stdout)

        setup_sh = WINE_DIR / "setup_wine.sh"
        res_print = subprocess.run(
            ["bash", str(setup_sh), "--print"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("# Mode: user setup", res_print.stdout)

        res_check = subprocess.run(
            ["bash", str(setup_sh), "--check"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("FC Online Wine User Setup Check:", res_check.stdout)

        # User-mode setup_wine.sh fails cleanly if dependencies are missing (and never requires root)
        if os.geteuid() != 0:
            empty_bin = self.root / "empty_bin"
            empty_bin.mkdir()
            for sys_cmd in ("id", "grep", "chmod", "mkdir", "dirname"):
                real_p = shutil.which(sys_cmd)
                if real_p:
                    (empty_bin / sys_cmd).symlink_to(real_p)
            res_missing = subprocess.run(
                ["/bin/bash", str(setup_sh), "--prefix", str(self.root / "user_pfx")],
                env={"PATH": str(empty_bin), "HOME": str(self.root), "PYTHON_BIN": sys.executable},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res_missing.returncode, 0)
            self.assertIn("install_wine_deps.sh", res_missing.stderr)

            # With required tools on PATH, setup_wine.sh initializes prefix + .env as normal user
            tool_bin = self.root / "tool_bin"
            tool_bin.mkdir()
            for tool in ("Xvfb", "openbox", "xdotool", "x11vnc", "ffmpeg", "tesseract", "rsync", "umu-run", "grep", "id"):
                p = tool_bin / tool
                p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                p.chmod(0o755)
            # Symlink real id & grep so id -un works in isolated PATH
            for sys_cmd in ("id", "grep", "chmod", "mkdir", "dirname"):
                real_p = shutil.which(sys_cmd)
                if real_p:
                    (tool_bin / sys_cmd).unlink(missing_ok=True)
                    (tool_bin / sys_cmd).symlink_to(real_p)
            env_file = self.root / "user_test.env"
            user_pfx = self.root / "ok_user_pfx"
            res_user = subprocess.run(
                [
                    "/bin/bash",
                    str(setup_sh),
                    "--prefix",
                    str(user_pfx),
                ],
                env={
                    "PATH": str(tool_bin),
                    "HOME": str(self.root),
                    "PYTHON_BIN": sys.executable,
                    "NAS_ENV_FILE": str(env_file),
                    "SYSTEMD_VM_SERVICE": str(self.root / "nonexistent.service"),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_user.returncode, 0, msg=res_user.stdout + res_user.stderr)
            self.assertTrue(user_pfx.is_dir())
            self.assertIn("FCO_BACKEND=wine", env_file.read_text(encoding="utf-8"))

    def test_virtual_display_session_launches_vnc_novnc_ffmpeg_and_cleans_up(self) -> None:
        vdir = self.root / "videos"
        live_jpg = self.root / "live.jpg"
        sess_json = self.root / "session.json"
        spawned: list[list[str]] = []
        stopped: list[int] = []

        class FakeProc:
            def __init__(self, cmd: list[str]) -> None:
                self.cmd = list(cmd)
                self.returncode = None
                self.stdin = None

            def poll(self):
                return self.returncode

            def send_signal(self, sig) -> None:
                stopped.append(int(sig))
                self.returncode = 0

            def terminate(self) -> None:
                self.returncode = 0

            def wait(self, timeout=None) -> int:
                self.returncode = 0
                return 0

            def kill(self) -> None:
                self.returncode = -9

        def fake_popen(cmd, **_kwargs):
            spawned.append(list(cmd))
            return FakeProc(list(cmd))

        sock_exists_calls = {"n": 0}
        orig_exists = Path.exists

        def fake_exists(path_obj: Path) -> bool:
            s = str(path_obj)
            if s.startswith("/tmp/.X"):
                if s.endswith("-lock"):
                    return False
                sock_exists_calls["n"] += 1
                return sock_exists_calls["n"] >= 2
            return orig_exists(path_obj)

        def fake_which(name: str):
            mapping = {
                "Xvfb": "/usr/bin/Xvfb",
                "openbox": "/usr/bin/openbox",
                "x11vnc": "/usr/bin/x11vnc",
                "websockify": "/usr/bin/websockify",
                "ffmpeg": "/usr/bin/ffmpeg",
            }
            return mapping.get(name)

        novnc_dir = self.root / "novnc"
        novnc_dir.mkdir()
        (novnc_dir / "vnc.html").write_text("<html></html>", encoding="utf-8")

        with (
            patch.object(fcow.shutil, "which", side_effect=fake_which),
            patch.object(fcow, "NOVNC_WEB_DIRS", (novnc_dir,)),
            patch.object(fcow.subprocess, "Popen", side_effect=fake_popen),
            patch.object(Path, "exists", fake_exists),
            patch.object(fcow.time, "sleep"),
        ):
            with fcow.VirtualDisplaySession(
                preferred_display=115,
                vnc_port=5999,
                vnc_bind="127.0.0.1",
                vnc_viewonly=True,
                novnc_port=6080,
                record_video=True,
                video_dir=vdir,
                live_frame_path=live_jpg,
                session_file=sess_json,
                mode="update",
            ) as vdisp:
                self.assertEqual(vdisp.display, ":115")
                self.assertEqual(vdisp.vnc_active_port, 5999)
                self.assertEqual(vdisp.novnc_active_port, 6080)
                self.assertIsNotNone(vdisp.video_path)
                sess_active = json.loads(sess_json.read_text(encoding="utf-8"))
                self.assertTrue(sess_active["active"])
                self.assertTrue(sess_active["vnc_viewonly"])
                vdisp.publish_live_frame(Image.new("RGB", (64, 36), color=(10, 20, 30)))
                self.assertTrue(live_jpg.is_file())

        self.assertFalse(json.loads(sess_json.read_text(encoding="utf-8"))["active"])
        flat_cmds = [" ".join(c) for c in spawned]
        self.assertTrue(any("/usr/bin/Xvfb :115" in c for c in flat_cmds))
        self.assertTrue(any("-localhost" in c and "-viewonly" in c for c in flat_cmds))
        self.assertTrue(any("websockify" in c and "127.0.0.1:6080" in c for c in flat_cmds))
        self.assertTrue(any("x11grab" in c and "+frag_keyframe+empty_moov" in c for c in flat_cmds))
        self.assertTrue(stopped)

    def test_wine_host_session_mounts_quiesces_and_bumps_master_gen(self) -> None:
        import wine_host_session as whs
        import nas_common as nc

        mnt = self.root / "mnt_host"
        mnt.mkdir()
        rt_dir = self.root / "run_nas"
        events: list[str] = []

        class FakeQuiesce:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self):
                events.append("quiesce")
                return self

            def __exit__(self, *_a):
                events.append("unquiesce")

        class FakeMount:
            def __init__(self, _cfg, _logger) -> None:
                self.skip_fstrim_reason = None

            def __enter__(self) -> Path:
                events.append("mount")
                return mnt

            def __exit__(self, *_a):
                events.append(f"unmount:skip={self.skip_fstrim_reason}")

        with (
            patch.object(whs.os, "geteuid", return_value=0),
            patch.object(whs, "RUNTIME_DIR", rt_dir),
            patch.object(whs, "ensure_runtime_dir_for_user", return_value=rt_dir),
            patch.object(nc, "check_thinpool_headroom", return_value=None),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(whs.cs, "MasterIscsiQuiesce", FakeQuiesce),
            patch.object(whs.uag, "MasterVolumeMount", FakeMount),
            patch.object(nc, "build_user_command", side_effect=lambda cmd, run_as_user, extra_env=None: (cmd, {})),
            patch.object(nc, "run_streaming", return_value=0),
            patch.object(whs.mcc, "bump_master_generation") as mock_bump,
        ):
            rc = whs.main(
                [
                    "--mode",
                    "setup",
                    "--run-as",
                    "nasuser",
                    "--mount-dir",
                    str(mnt),
                    "--lock-file",
                    str(self.root / "host.lock"),
                    "--log-dir",
                    str(self.root / "logs"),
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(events, ["quiesce", "mount", "unmount:skip=None", "unquiesce"])
        mock_bump.assert_called_once()

    def test_ensure_fsfilesystem_metadata_limit_patches_idempotently_with_backup(self) -> None:
        ver_dir = self.root / "2.0.1909.2618"
        libs_dir = ver_dir / "libs"
        libs_dir.mkdir(parents=True)
        dll_path = libs_dir / "FSFileSytem.dll"

        # Construct minimal valid PE32 header (CheckSum at 0x80 + 24 + 64 = 0xD8) + opcode anchor
        pe = bytearray(0x200)
        pe[0:2] = b"MZ"
        struct.pack_into("<I", pe, 0x3C, 0x80)
        pe[0x80:0x84] = b"PE\x00\x00"
        struct.pack_into("<I", pe, 0x80 + 24 + 64, 0x12345678)
        payload = (
            bytes(pe)
            + b"\x90" * 32
            + fcow._FSFILESYSTEM_PATCH_PREFIX
            + struct.pack("<I", 100 * 1024 * 1024)
            + fcow._FSFILESYSTEM_PATCH_SUFFIX
            + b"\x90" * 32
        )
        dll_path.write_bytes(payload)

        # First call patches 100 MiB -> 512 MiB, writes .orig backup, updates PE checksum
        res1 = fcow.ensure_fsfilesystem_metadata_limit(ver_dir)
        self.assertEqual(res1, "patched")
        backup = libs_dir / "FSFileSytem.dll.orig"
        self.assertTrue(backup.is_file())
        self.assertEqual(backup.read_bytes(), payload)

        patched_bytes = dll_path.read_bytes()
        imm_off = len(pe) + 32 + len(fcow._FSFILESYSTEM_PATCH_PREFIX)
        self.assertEqual(struct.unpack_from("<I", patched_bytes, imm_off)[0], fcow.GARENA_METADATA_LIMIT_BYTES)
        new_csum = struct.unpack_from("<I", patched_bytes, 0x80 + 24 + 64)[0]
        self.assertNotEqual(new_csum, 0x12345678)
        # Re-running checksum on patched image produces the same checksum
        verify_buf = bytearray(patched_bytes)
        fcow._update_pe_checksum(verify_buf)
        self.assertEqual(struct.unpack_from("<I", verify_buf, 0x80 + 24 + 64)[0], new_csum)

        # Second call is idempotent and leaves original backup intact
        res2 = fcow.ensure_fsfilesystem_metadata_limit(ver_dir)
        self.assertEqual(res2, "already_ok")
        self.assertEqual(backup.read_bytes(), payload)

        # Duplicate / missing pattern must leave DLL untouched
        dup_dir = self.root / "dup"
        (dup_dir / "libs").mkdir(parents=True)
        dup_dll = dup_dir / "libs" / "FSFileSytem.dll"
        dup_bytes = payload + payload
        dup_dll.write_bytes(dup_bytes)
        self.assertEqual(fcow.ensure_fsfilesystem_metadata_limit(dup_dir), "pattern_not_found")
        self.assertEqual(dup_dll.read_bytes(), dup_bytes)

        # Symlinked DLL is refused
        sym_dir = self.root / "sym"
        (sym_dir / "libs").mkdir(parents=True)
        (sym_dir / "libs" / "FSFileSytem.dll").symlink_to(dll_path)
        self.assertEqual(fcow.ensure_fsfilesystem_metadata_limit(sym_dir), "skipped_symlink")

        # Invalid limits are rejected
        with self.assertRaises(ValueError):
            fcow.ensure_fsfilesystem_metadata_limit(ver_dir, min_limit_bytes=0x80000000)

    def test_detect_ui_state_error_and_garena_log_error_detection(self) -> None:
        img = Image.new("RGB", (1280, 720), color=(30, 30, 30))
        rect = (340, 210, 940, 510)

        close_words = [
            {"text": "32837", "left": 180, "top": 110, "width": 40, "height": 16},
            {"text": "error", "left": 350, "top": 110, "width": 36, "height": 16},
            {"text": "close", "left": 280, "top": 270, "width": 40, "height": 18},
        ]
        with patch.object(
            fcow,
            "_ocr_image_tsv",
            return_value=("garena update games status 32837 error close", close_words),
        ):
            st, btn = fcow.detect_ui_state(img, win_rect=rect)
        self.assertEqual(st, "ERROR")
        self.assertEqual(btn, (340 + 300, 210 + 279))

        # Active progress screen with '%' must not false-trigger ERROR
        with patch.object(
            fcow,
            "_ocr_image_tsv",
            return_value=("garena update 32837 optimize resource 10%", []),
        ):
            st_prog, _ = fcow.detect_ui_state(img, win_rect=rect)
        self.assertIsNone(st_prog)

        # Log monitor ignores historical errors before snapshot and detects newly appended install_failed
        pfx = self.root / "pfx_logs"
        log_dir = pfx / fcow.GARENA_LOG_REL
        log_dir.mkdir(parents=True)
        upd_log = log_dir / "gxxupdate.exe.log"
        svc_log = log_dir / "gxxsvc.exe.log"
        tor_log = log_dir / "torrent_common.log"
        upd_log.write_text("2026-12-29 4:40:00 ERROR GxxAppUpdate install_failed|app=32837, err=5\n", encoding="utf-8")
        svc_log.write_text("2026-12-29 4:40:00 INFO GasPipeClient job_error|app=32837, job=4, err=5, act=3\n", encoding="utf-8")
        tor_log.write_text("2026-12-29 4:40:00 http_connection: finished http://cdn/metadata=1 File too large\n", encoding="utf-8")

        offsets = fcow._snapshot_garena_log_offsets(pfx)
        self.assertIsNone(fcow._detect_garena_log_error(pfx, offsets))

        with upd_log.open("a", encoding="utf-8") as fp:
            fp.write("2026-12-29 4:57:03 ERROR GxxAppUpdate install_failed|app=32837, err=5\n")
        with svc_log.open("a", encoding="utf-8") as fp:
            fp.write("2026-12-29 4:57:02 INFO GasPipeClient job_error|app=32837, job=4, err=5, act=3\n")
        with tor_log.open("a", encoding="utf-8") as fp:
            fp.write("2026-12-29 4:56:40 http_connection: finished http://cdn/metadata=1 File too large\n")

        err_msg = fcow._detect_garena_log_error(pfx, offsets)
        self.assertIsNotNone(err_msg)
        self.assertIn("app=32837, err=5", err_msg)
        self.assertIn("job=4", err_msg)
        self.assertIn("File too large", err_msg)

    def test_run_update_workflow_fails_fast_and_clicks_close_on_error_ui(self) -> None:
        pfx = self.root / "pfx_err"
        mnt = self.root / "mnt_err"
        mnt.mkdir()
        (pfx / fcow.GARENA_PDATA_REL).mkdir(parents=True)
        (pfx / fcow.GARENA_PDATA_REL / "meta.dat").write_text("v1", encoding="utf-8")
        status_log = self.root / "status_err.log"
        diag_dir = self.root / "diag_err"

        img = Image.new("RGB", (1280, 720), color=(40, 40, 40))
        rt = fcow.WineRuntime(kind="umu", executable="/usr/bin/umu-run", proton_path="UMU-Proton")

        class FakeVDisp:
            def __init__(self, **kwargs) -> None:
                self.display = ":99"

            def __enter__(self):
                return self

            def publish_live_frame(self, _img) -> None:
                pass

            def __exit__(self, *_a) -> None:
                pass

        fake_proc = MagicMock()
        fake_proc.poll.return_value = None

        # UPDATING -> clicked -> Optimize resource (None) -> Error (2 consecutive polls) -> Close & fail fast
        with (
            patch.object(fcow, "has_ui_detector", return_value=(True, "tesseract OCR")),
            patch.object(fcow, "resolve_wine_runtime", return_value=rt),
            patch.object(fcow, "wait_for_internet", return_value=True),
            patch.object(fcow, "VirtualDisplaySession", FakeVDisp),
            patch.object(fcow, "launch_gxxupdate", return_value=fake_proc),
            patch.object(fcow, "_find_updater_window", return_value=("10", (340, 210, 940, 510))),
            patch.object(fcow, "capture_display_image", return_value=img),
            patch.object(
                fcow,
                "detect_ui_state",
                side_effect=[
                    ("UPDATING", (640, 490)),
                    (None, None),
                    ("ERROR", None),
                    ("ERROR", None),
                ],
            ),
            patch.object(fcow, "click_update_button", return_value=True),
            patch.object(fcow, "click_close_button", return_value=True) as mock_close,
            patch.object(fcow, "stop_wineserver"),
            patch.object(fcow.time, "sleep"),
        ):
            rc = fcow.main(
                [
                    "--mode",
                    "update",
                    "--game-mount",
                    str(mnt),
                    "--prefix",
                    str(pfx),
                    "--status-log",
                    str(status_log),
                    "--video-dir",
                    str(diag_dir),
                ]
            )
        self.assertEqual(rc, 1)
        mock_close.assert_called_once()
        self.assertTrue((diag_dir / "last_error.png").is_file())
        log_txt = status_log.read_text(encoding="utf-8")
        self.assertIn("STATUS=ERROR_UPDATER_FAILED", log_txt)

    def test_vnc_lan_uses_passwdfile_without_argv_password_leak(self) -> None:
        vdir = self.root / "videos_lan"
        live_jpg = self.root / "live_lan.jpg"
        sess_json = self.root / "session_lan.json"
        spawned: list[list[str]] = []
        pw_files_seen: list[tuple[Path, int, str]] = []

        class FakeProc:
            def __init__(self, cmd: list[str]) -> None:
                self.cmd = cmd
                self.pid = 77777
                self._rc: int | None = None

            def poll(self):
                return self._rc

            def terminate(self):
                self._rc = 0

            def wait(self, timeout=None):
                return 0

            def kill(self):
                self._rc = -9

        def fake_popen(cmd, **_kwargs):
            cmd_list = list(cmd)
            spawned.append(cmd_list)
            if "-passwdfile" in cmd_list:
                p = Path(cmd_list[cmd_list.index("-passwdfile") + 1])
                mode = p.stat().st_mode & 0o777
                pw_files_seen.append((p, mode, p.read_text(encoding="utf-8").strip()))
            return FakeProc(cmd_list)

        sock_exists_calls = {"n": 0}
        orig_exists = Path.exists

        def fake_exists(path_obj: Path) -> bool:
            s = str(path_obj)
            if s.startswith("/tmp/.X"):
                if s.endswith("-lock"):
                    return False
                sock_exists_calls["n"] += 1
                return sock_exists_calls["n"] >= 2
            return orig_exists(path_obj)

        def fake_which(name: str):
            return {"Xvfb": "/usr/bin/Xvfb", "openbox": "/usr/bin/openbox", "x11vnc": "/usr/bin/x11vnc"}.get(name)

        with (
            patch.object(fcow.shutil, "which", side_effect=fake_which),
            patch.object(fcow.subprocess, "Popen", side_effect=fake_popen),
            patch.object(fcow.subprocess, "run") as mock_run,
            patch.object(Path, "exists", fake_exists),
            patch.object(fcow.time, "sleep"),
        ):
            with fcow.VirtualDisplaySession(
                preferred_display=118,
                vnc_port=5998,
                vnc_bind="0.0.0.0",
                vnc_viewonly=False,
                novnc_port=0,
                record_video=False,
                video_dir=vdir,
                live_frame_path=live_jpg,
                session_file=sess_json,
                mode="setup",
            ) as vdisp:
                self.assertTrue(vdisp.vnc_password)
                self.assertLessEqual(len(vdisp.vnc_password), 8)
                self.assertEqual(len(pw_files_seen), 1)
                pw_path, pw_mode, pw_content = pw_files_seen[0]
                self.assertEqual(pw_mode, 0o600)
                self.assertEqual(pw_content, vdisp.vnc_password)
                # Ensure password NEVER appears in any spawned command argv or subprocess.run call
                for cmd in spawned:
                    self.assertNotIn(vdisp.vnc_password, " ".join(cmd))
                mock_run.assert_not_called()

            # Password file is removed on session exit
            self.assertFalse(pw_files_seen[0][0].exists())

    def test_capture_display_image_handles_subprocess_timeout_cleanly(self) -> None:
        with (
            patch.object(fcow.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}" if name in {"import", "ffmpeg", "scrot"} else None),
            patch.object(
                fcow.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd=["import"], timeout=10),
            ),
            patch.dict("sys.modules", {"mss": None}),
        ):
            res = fcow.capture_display_image(":99")
            self.assertIsNone(res)

    def test_stop_wineserver_escalates_to_k9_and_registry_timeouts_handled(self) -> None:
        pfx = self.root / "pfx_ws"
        pfx.mkdir()
        ws = self.root / "wineserver"
        ws.write_text("#!/bin/sh\n", encoding="utf-8")
        ws.chmod(0o755)
        rt = fcow.WineRuntime(kind="wine", executable="/usr/bin/wine", wineserver_bin=str(ws))

        calls: list[list[str]] = []

        def fake_ws_run(cmd, **_kwargs):
            calls.append(list(cmd))
            if "-k" in cmd and "-k9" not in cmd:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=15)
            return MagicMock(returncode=0)

        with patch.object(fcow.subprocess, "run", side_effect=fake_ws_run):
            fcow.stop_wineserver(rt, pfx)
        self.assertEqual(calls, [[str(ws), "-k"], [str(ws), "-k9"], [str(ws), "-w"]])

        calls.clear()

        def fake_ws_w_timeout(cmd, **_kwargs):
            calls.append(list(cmd))
            if "-w" in cmd and len(calls) == 2:
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=15)
            return MagicMock(returncode=0)

        with patch.object(fcow.subprocess, "run", side_effect=fake_ws_w_timeout):
            fcow.stop_wineserver(rt, pfx)
        self.assertEqual(calls, [[str(ws), "-k"], [str(ws), "-w"], [str(ws), "-k9"], [str(ws), "-w"]])

        # Uninitialized prefix uses 120s timeout and catches TimeoutExpired cleanly
        mnt = self.root / "mnt_reg"
        pdata = mnt / fcow.GAME_PDATA_DIR_NAME
        pdata.mkdir(parents=True)
        (pdata / "data.bin").write_text("x", encoding="utf-8")
        (pdata / fcow.REG_EXPORT_FILENAME).write_text("REGEDIT4\r\n", encoding="utf-8")

        seen_timeouts: list[int] = []

        def fake_reg_timeout(cmd, **kwargs):
            seen_timeouts.append(kwargs["timeout"])
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

        with (
            patch.object(fcow.shutil, "which", return_value=None),
            patch.object(fcow.subprocess, "run", side_effect=fake_reg_timeout),
        ):
            self.assertFalse(fcow.import_from_master(rt, pfx, mnt))
            self.assertFalse(fcow.export_garena_registry(rt, pfx, pdata / "out.reg"))
        self.assertEqual(seen_timeouts, [120, 120, 120, 120])

        # Once system.reg exists, timeout drops back to 30s
        (pfx / "system.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")
        seen_timeouts.clear()
        with (
            patch.object(fcow.shutil, "which", return_value=None),
            patch.object(fcow.subprocess, "run", side_effect=fake_reg_timeout),
        ):
            self.assertFalse(fcow.import_from_master(rt, pfx, mnt))
        self.assertEqual(seen_timeouts, [30])

    def test_workflows_always_stop_wineserver_on_early_exit_or_exception(self) -> None:
        pfx = self.root / "pfx_wf"
        mnt = self.root / "mnt_wf"
        (pfx / fcow.GARENA_PDATA_REL).mkdir(parents=True)
        (mnt / fcow.GAME_PDATA_DIR_NAME).mkdir(parents=True)
        (mnt / fcow.GAME_PDATA_DIR_NAME / "m.db").write_text("1", encoding="utf-8")
        rt = fcow.WineRuntime(kind="wine", executable="/usr/bin/wine")

        # 1) update workflow: import_from_master raises -> stop_wineserver still runs
        with (
            patch.object(fcow, "has_ui_detector", return_value=(True, "ok")),
            patch.object(fcow, "resolve_wine_runtime", return_value=rt),
            patch.object(fcow, "import_from_master", side_effect=RuntimeError("boom")),
            patch.object(fcow, "stop_wineserver") as mock_ws,
        ):
            rc_upd_err = fcow.main(["--mode", "update", "--game-mount", str(mnt), "--prefix", str(pfx), "--status-log", "none"])
        self.assertEqual(rc_upd_err, 1)
        mock_ws.assert_called_once()

        # 2) setup workflow: VirtualDisplaySession.__enter__ raises after import_from_master
        with (
            patch.object(fcow, "resolve_wine_runtime", return_value=rt),
            patch.object(fcow, "import_from_master", return_value=True),
            patch.object(fcow, "VirtualDisplaySession", side_effect=SystemExit(143)),
            patch.object(fcow, "stop_wineserver") as mock_ws,
        ):
            with self.assertRaises(SystemExit):
                fcow.main(["--mode", "setup", "--game-mount", str(mnt), "--prefix", str(pfx), "--status-log", "none"])
        mock_ws.assert_called_once()

        # 3) import and export workflows: stop_wineserver runs in finally even on SystemExit
        with (
            patch.object(fcow, "resolve_wine_runtime", return_value=rt),
            patch.object(fcow, "import_from_master", side_effect=SystemExit(143)),
            patch.object(fcow, "stop_wineserver") as mock_ws,
        ):
            with self.assertRaises(SystemExit):
                fcow.main(["--mode", "import", "--game-mount", str(mnt), "--prefix", str(pfx), "--status-log", "none"])
        mock_ws.assert_called_once()

        (pfx / fcow.GARENA_PDATA_REL / "m.db").write_text("1", encoding="utf-8")
        with (
            patch.object(fcow, "resolve_wine_runtime", return_value=rt),
            patch.object(fcow, "sync_pdata_to_master", return_value=True),
            patch.object(fcow, "export_garena_registry", side_effect=SystemExit(143)),
            patch.object(fcow, "stop_wineserver") as mock_ws,
        ):
            with self.assertRaises(SystemExit):
                fcow.main(["--mode", "export", "--game-mount", str(mnt), "--prefix", str(pfx), "--status-log", "none"])
        mock_ws.assert_called_once()

    def test_virtual_display_session_cleans_up_on_base_exception_during_enter(self) -> None:
        vdir = self.root / "videos_abort"
        sess_json = self.root / "session_abort.json"
        spawned: list[object] = []

        class FakeProc:
            def __init__(self, cmd: list[str]) -> None:
                self.cmd = list(cmd)
                self.returncode = None
                self.stdin = None
                self.terminated = False

            def poll(self):
                return self.returncode

            def send_signal(self, _sig) -> None:
                self.returncode = 0

            def terminate(self) -> None:
                self.terminated = True
                self.returncode = 0

            def wait(self, timeout=None) -> int:
                self.returncode = 0
                return 0

            def kill(self) -> None:
                self.returncode = -9

        def fake_popen(cmd, **_kwargs):
            p = FakeProc(list(cmd))
            spawned.append(p)
            return p

        orig_exists = Path.exists

        def fake_exists(path_obj: Path) -> bool:
            s = str(path_obj)
            if s.startswith("/tmp/.X"):
                if s.endswith("-lock"):
                    return False
                return True
            return orig_exists(path_obj)

        with (
            patch.object(fcow.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"),
            patch.object(fcow.subprocess, "Popen", side_effect=fake_popen),
            patch.object(Path, "exists", fake_exists),
            patch.object(fcow.VirtualDisplaySession, "_start_recording", side_effect=SystemExit(143)),
            patch.object(fcow.time, "sleep"),
        ):
            vdisp = fcow.VirtualDisplaySession(
                preferred_display=122,
                vnc_port=5997,
                vnc_bind="0.0.0.0",
                novnc_port=0,
                record_video=True,
                video_dir=vdir,
                session_file=sess_json,
                mode="setup",
            )
            with self.assertRaises(SystemExit) as ctx:
                vdisp.__enter__()
        self.assertEqual(ctx.exception.code, 143)
        self.assertGreaterEqual(len(spawned), 3)  # Xvfb, openbox, x11vnc
        self.assertTrue(all(p.terminated for p in spawned))
        self.assertIsNone(vdisp._vnc_passwd_file)
        self.assertFalse(json.loads(sess_json.read_text(encoding="utf-8"))["active"])

    def test_initial_updated_stops_proc_and_wineserver_before_sync(self) -> None:
        """M-37: initial UPDATED branch must stop proc + wineserver before syncing pdata."""
        pfx = self.root / "pfx_m37"
        mnt = self.root / "mnt_m37"
        (pfx / fcow.GARENA_PDATA_REL).mkdir(parents=True)
        (pfx / fcow.GARENA_PDATA_REL / "m.db").write_text("1", encoding="utf-8")
        mnt.mkdir()
        rt = fcow.WineRuntime(kind="wine", executable="/usr/bin/wine")
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None
        events: list[str] = []

        class FakeVDisp:
            def __init__(self, **_kwargs) -> None:
                self.display = ":99"

            def __enter__(self):
                return self

            def publish_live_frame(self, _img) -> None:
                pass

            def __exit__(self, *_a) -> None:
                pass

        with (
            patch.object(fcow, "has_ui_detector", return_value=(True, "ok")),
            patch.object(fcow, "resolve_wine_runtime", return_value=rt),
            patch.object(fcow, "wait_for_internet", return_value=True),
            patch.object(fcow, "VirtualDisplaySession", FakeVDisp),
            patch.object(fcow, "launch_gxxupdate", return_value=fake_proc),
            patch.object(fcow, "_find_updater_window", return_value=("10", (100, 100, 700, 400))),
            patch.object(fcow, "capture_display_image", return_value=Image.new("RGB", (64, 64))),
            patch.object(fcow, "detect_ui_state", return_value=("UPDATED", None)),
            patch.object(fcow, "_stop_subprocess", side_effect=lambda *_a, **_k: events.append("stop_proc")),
            patch.object(fcow, "stop_wineserver", side_effect=lambda *_a, **_k: events.append("stop_ws")),
            patch.object(fcow, "sync_pdata_to_master", side_effect=lambda *_a, **_k: events.append("sync") or True),
            patch.object(fcow.time, "sleep"),
        ):
            rc = fcow.main(
                [
                    "--mode",
                    "update",
                    "--game-mount",
                    str(mnt),
                    "--prefix",
                    str(pfx),
                    "--status-log",
                    "none",
                ]
            )
        self.assertEqual(rc, fcow.CHANGED_EXIT_CODE)
        self.assertGreaterEqual(len(events), 3)
        self.assertLess(events.index("stop_proc"), events.index("sync"))
        self.assertLess(events.index("stop_ws"), events.index("sync"))

    def test_reclick_does_not_click_active_download_when_state_is_none(self) -> None:
        """M-38: Step-2 reclick must not use stale Step-1 detected_btn or click when state is None."""
        # Direct unit check: require_updating_state=True bails out without xdotool when state is None
        with (
            patch.object(fcow.shutil, "which", return_value="/usr/bin/xdotool"),
            patch.object(fcow, "_find_updater_window", return_value=("101", (100, 100, 700, 400))),
            patch.object(fcow, "_activate_window"),
            patch.object(fcow, "capture_display_image", return_value=Image.new("RGB", (800, 600))),
            patch.object(fcow, "detect_ui_state", return_value=(None, None)),
            patch.object(fcow.subprocess, "run") as mock_xdo,
        ):
            self.assertFalse(fcow.click_update_button(":99", require_updating_state=True))
        mock_xdo.assert_not_called()

        # Workflow check: Step 1 sees UPDATING + btn, click fails, Step 2 sees state=None (downloading)
        pfx = self.root / "pfx_m38"
        mnt = self.root / "mnt_m38"
        (pfx / fcow.GARENA_PDATA_REL).mkdir(parents=True)
        (pfx / fcow.GARENA_PDATA_REL / "m.db").write_text("1", encoding="utf-8")
        mnt.mkdir()
        rt = fcow.WineRuntime(kind="wine", executable="/usr/bin/wine")
        fake_proc = MagicMock()
        fake_proc.poll.return_value = None

        class FakeVDisp:
            def __init__(self, **_kwargs) -> None:
                self.display = ":99"

            def __enter__(self):
                return self

            def publish_live_frame(self, _img) -> None:
                pass

            def __exit__(self, *_a) -> None:
                pass

        mono_vals = iter([0.0, 1.0, 1.0, 1.0, 100.0, 101.0, 102.0])
        with (
            patch.object(fcow, "has_ui_detector", return_value=(True, "ok")),
            patch.object(fcow, "resolve_wine_runtime", return_value=rt),
            patch.object(fcow, "wait_for_internet", return_value=True),
            patch.object(fcow, "VirtualDisplaySession", FakeVDisp),
            patch.object(fcow, "launch_gxxupdate", return_value=fake_proc),
            patch.object(fcow, "_find_updater_window", return_value=("10", (100, 100, 700, 400))),
            patch.object(fcow, "capture_display_image", return_value=Image.new("RGB", (64, 64))),
            patch.object(
                fcow,
                "detect_ui_state",
                side_effect=[("UPDATING", (400, 380)), (None, None), ("UPDATED", None)],
            ),
            patch.object(fcow, "click_update_button", return_value=False) as mock_click,
            patch.object(fcow, "sync_pdata_to_master", return_value=True),
            patch.object(fcow, "stop_wineserver"),
            patch.object(fcow.time, "sleep"),
            patch.object(fcow.time, "monotonic", side_effect=lambda: next(mono_vals, 200.0)),
        ):
            rc = fcow.main(
                [
                    "--mode",
                    "update",
                    "--game-mount",
                    str(mnt),
                    "--prefix",
                    str(pfx),
                    "--status-log",
                    "none",
                ]
            )
        self.assertEqual(rc, fcow.CHANGED_EXIT_CODE)
        mock_click.assert_called_once()

    def test_novnc_websockify_targets_non_wildcard_bind_and_ipv6(self) -> None:
        """M-39: websockify must connect to matching bind target and bracket IPv6 literals."""
        novnc_dir = self.root / "novnc_web"
        novnc_dir.mkdir()
        (novnc_dir / "vnc.html").write_text("ok", encoding="utf-8")

        for bind, exp_listen, exp_target in [
            ("192.168.1.50", "192.168.1.50:6080", "192.168.1.50:5999"),
            ("::1", "[::1]:6080", "[::1]:5999"),
            ("0.0.0.0", "0.0.0.0:6080", "127.0.0.1:5999"),
        ]:
            spawned: list[list[str]] = []

            def fake_popen(cmd, **_kwargs):
                spawned.append(list(cmd))
                p = MagicMock()
                p.poll.return_value = None
                return p

            vdisp = fcow.VirtualDisplaySession(
                preferred_display=120,
                vnc_port=5999,
                vnc_bind=bind,
                novnc_port=6080,
                record_video=False,
            )
            with (
                patch.object(
                    fcow.shutil,
                    "which",
                    side_effect=lambda b: f"/usr/bin/{b}" if b in ("x11vnc", "websockify") else None,
                ),
                patch.object(fcow, "_find_novnc_web_dir", return_value=novnc_dir),
                patch.object(fcow.subprocess, "Popen", side_effect=fake_popen),
                patch.object(fcow.time, "sleep"),
            ):
                vdisp._start_vnc_and_novnc({"DISPLAY": ":120"})
                if vdisp._vnc_passwd_file:
                    vdisp._vnc_passwd_file.unlink(missing_ok=True)
            ws_cmds = [c for c in spawned if c[0].endswith("websockify")]
            self.assertEqual(len(ws_cmds), 1, msg=f"bind={bind}")
            self.assertEqual(ws_cmds[0][-2:], [exp_listen, exp_target], msg=f"bind={bind}")

    def test_export_garena_registry_decodes_bomless_ascii_and_writes_utf16le_bom(self) -> None:
        """M-40: BOM-less even-length ASCII .reg must not mojibake; output must be UTF-16LE with BOM."""
        pfx = self.root / "pfx_reg_m40"
        pfx.mkdir()
        out_reg = self.root / "out_m40.reg"
        rt = fcow.WineRuntime(kind="wine", executable="/usr/bin/wine")
        ascii_reg = (
            b'Windows Registry Editor Version 5.00\r\n\r\n'
            b'[HKEY_CURRENT_USER\\Software\\Garena]\r\n'
            b'"Key"="Val12"\r\n'
        )
        # Ensure even byte length so naive .decode("utf-16") would have silently produced CJK mojibake
        self.assertEqual(len(ascii_reg) % 2, 0)

        def fake_reg_export(cmd, **_kwargs):
            # cmd ends with [..., reg_key, wine_tmp, "/y"]
            wine_tmp = cmd[-2]
            linux_tmp = Path(wine_tmp.replace("Z:", "").replace("\\", "/"))
            if "HKCU" in cmd[-3]:
                linux_tmp.write_bytes(ascii_reg)
                return MagicMock(returncode=0)
            return MagicMock(returncode=1)

        with patch.object(fcow.subprocess, "run", side_effect=fake_reg_export):
            ok = fcow.export_garena_registry(rt, pfx, out_reg)
        self.assertTrue(ok)
        raw_out = out_reg.read_bytes()
        self.assertTrue(raw_out.startswith(b"\xff\xfe"))
        decoded = raw_out.decode("utf-16")
        self.assertIn(r"[HKEY_CURRENT_USER\Software\Garena]", decoded)
        self.assertIn('"Key"="Val12"', decoded)

    def test_wine_host_session_setup_interrupt_and_export_bump_gen_and_zfs_snapshot(self) -> None:
        import wine_host_session as whs
        import nas_common as nc

        mnt = self.root / "mnt_host2"
        mnt.mkdir()
        rt_dir = self.root / "run_nas2"
        events: list[str] = []

        class FakeQuiesce:
            def __init__(self, _cfg, _logger) -> None:
                pass

            def __enter__(self):
                events.append("quiesce")
                return self

            def __exit__(self, *_a):
                events.append("unquiesce")

        class FakeMount:
            def __init__(self, _cfg, _logger) -> None:
                self.skip_fstrim_reason = None

            def __enter__(self) -> Path:
                events.append("mount")
                return mnt

            def __exit__(self, exc_type, *_a):
                events.append(f"unmount:exc={exc_type}:skip={self.skip_fstrim_reason}")

        fake_zfs = MagicMock()
        fake_zfs.zvol_dataset_name.return_value = "tank/game_master"

        for exc_to_raise in (SystemExit(143), KeyboardInterrupt()):
            events.clear()
            fake_zfs.reset_mock()
            with (
                patch.dict("sys.modules", {"zfs_backend": fake_zfs}),
                patch.object(whs.os, "geteuid", return_value=0),
                patch.object(whs, "RUNTIME_DIR", rt_dir),
                patch.object(whs, "ensure_runtime_dir_for_user", return_value=rt_dir),
                patch.object(nc, "is_zfs_backend", return_value=True),
                patch.object(nc, "check_thinpool_headroom", return_value=None),
                patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
                patch.object(whs.cs, "MasterIscsiQuiesce", FakeQuiesce),
                patch.object(whs.uag, "MasterVolumeMount", FakeMount),
                patch.object(nc, "build_user_command", side_effect=lambda cmd, run_as_user, extra_env=None: (cmd, {})),
                patch.object(nc, "run_streaming", side_effect=exc_to_raise),
                patch.object(whs.mcc, "bump_master_generation") as mock_bump,
                patch.object(whs.mcc, "get_master_state", return_value={"master_gen": 9}),
            ):
                rc = whs.main(
                    [
                        "--mode",
                        "setup",
                        "--storage-backend",
                        "zfs",
                        "--run-as",
                        "nasuser",
                        "--mount-dir",
                        str(mnt),
                        "--lock-file",
                        str(self.root / "host2.lock"),
                        "--log-dir",
                        str(self.root / "logs2"),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(events, ["quiesce", "mount", "unmount:exc=None:skip=None", "unquiesce"])
            mock_bump.assert_called_once()
            fake_zfs.ensure_master_generation_snapshot.assert_called_once_with(
                "tank/game_master",
                generation=9,
                logger=unittest.mock.ANY,
                dry_run=False,
            )

        # --mode export (rc == 0) also marks changed=True, bumps gen, and snapshots
        fake_zfs.reset_mock()
        with (
            patch.dict("sys.modules", {"zfs_backend": fake_zfs}),
            patch.object(whs.os, "geteuid", return_value=0),
            patch.object(whs, "RUNTIME_DIR", rt_dir),
            patch.object(whs, "ensure_runtime_dir_for_user", return_value=rt_dir),
            patch.object(nc, "is_zfs_backend", return_value=True),
            patch.object(nc, "check_thinpool_headroom", return_value=None),
            patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            patch.object(whs.cs, "MasterIscsiQuiesce", FakeQuiesce),
            patch.object(whs.uag, "MasterVolumeMount", FakeMount),
            patch.object(nc, "build_user_command", side_effect=lambda cmd, run_as_user, extra_env=None: (cmd, {})),
            patch.object(nc, "run_streaming", return_value=0),
            patch.object(whs.mcc, "bump_master_generation") as mock_bump_exp,
            patch.object(whs.mcc, "get_master_state", return_value={"master_gen": 10}),
        ):
            rc_exp = whs.main(
                [
                    "--mode",
                    "export",
                    "--storage-backend",
                    "zfs",
                    "--run-as",
                    "nasuser",
                    "--mount-dir",
                    str(mnt),
                    "--lock-file",
                    str(self.root / "host3.lock"),
                    "--log-dir",
                    str(self.root / "logs3"),
                ]
            )
        self.assertEqual(rc_exp, 0)
        mock_bump_exp.assert_called_once()
        fake_zfs.ensure_master_generation_snapshot.assert_called_once_with(
            "tank/game_master",
            generation=10,
            logger=unittest.mock.ANY,
            dry_run=False,
        )


if __name__ == "__main__":
    unittest.main()
