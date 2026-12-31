"""Unit tests for cockpit-incus/incus_cockpit_api.py."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parent / "cockpit-incus" / "incus_cockpit_api.py"
SPEC = importlib.util.spec_from_file_location("incus_cockpit_api", MODULE_PATH)
assert SPEC and SPEC.loader
api = importlib.util.module_from_spec(SPEC)
sys.modules["incus_cockpit_api"] = api
SPEC.loader.exec_module(api)


def _run_main(argv: list[str], stdin_text: str | None = None) -> tuple[int, dict]:
    buf = io.StringIO()
    if stdin_text is not None:
        with mock.patch.object(sys, "stdin", io.StringIO(stdin_text)), redirect_stdout(buf):
            rc = api.main(argv)
    else:
        with redirect_stdout(buf):
            rc = api.main(argv)
    return rc, json.loads(buf.getvalue())


def _proc(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["mock"], returncode=rc, stdout=stdout, stderr=stderr)


class TestValidators(unittest.TestCase):
    def test_parse_https_address(self) -> None:
        self.assertEqual(api.parse_https_address(":8443"), {"valid": True, "host": "", "port": 8443})
        self.assertEqual(api.parse_https_address("0.0.0.0:8443"), {"valid": True, "host": "0.0.0.0", "port": 8443})
        self.assertEqual(api.parse_https_address("[::]:8443"), {"valid": True, "host": "::", "port": 8443})
        self.assertEqual(api.parse_https_address("nas.local:9443"), {"valid": True, "host": "nas.local", "port": 9443})
        for bad in ("", "8443", ":0", ":70000", "999.1.1.1:8443", "bad host:8443", "[not-v6]:8443", "host:abc"):
            self.assertFalse(api.parse_https_address(bad)["valid"], bad)

    def test_extract_trust_token(self) -> None:
        token = "eyJjbGllbnRfbmFtZSI6InRlc3QiLCJmaW5nZXJwcmludCI6IjAxMjM0NTY3ODlhYmNkZWYifQ=="
        raw = f"Client test trust token:\n{token}\n"
        self.assertEqual(api.extract_trust_token(raw), token)
        self.assertEqual(api.extract_trust_token(""), "")

    def test_validate_pem_certificate(self) -> None:
        sample = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----"
        self.assertTrue(api.validate_pem_certificate(sample).endswith("\n"))
        with self.assertRaises(api.ApiError):
            api.validate_pem_certificate("")
        with self.assertRaises(api.ApiError):
            api.validate_pem_certificate("not a cert")


class TestStatus(unittest.TestCase):
    def test_status_when_incus_missing(self) -> None:
        with (
            mock.patch.object(api.shutil, "which", return_value=None),
            mock.patch.object(api, "_systemctl_state", return_value="inactive"),
            mock.patch.object(api, "find_ui_assets", return_value=(False, None)),
        ):
            rc, data = _run_main(["status"])
        self.assertEqual(rc, 0)
        self.assertTrue(data["ok"])
        self.assertFalse(data["installed"])
        self.assertFalse(data["daemon_reachable"])

    def test_status_when_permission_denied(self) -> None:
        with (
            mock.patch.object(api.shutil, "which", return_value="/usr/bin/incus"),
            mock.patch.object(api, "_systemctl_state", return_value="active"),
            mock.patch.object(api, "find_ui_assets", return_value=(True, "/opt/incus/ui/index.html")),
            mock.patch.object(api, "_run_cmd", return_value=_proc(1, stderr="Error: permission denied")),
        ):
            rc, data = _run_main(["status"])
        self.assertEqual(rc, 0)
        self.assertTrue(data["ok"])
        self.assertTrue(data["installed"])
        self.assertFalse(data["daemon_reachable"])
        self.assertTrue(data["permission_denied"])

    def test_status_full_ready(self) -> None:
        def fake_run(args: list[str], timeout: int = 10) -> subprocess.CompletedProcess[str]:
            if args[:2] == ["incus", "query"]:
                path = args[2]
                if path == "/1.0":
                    return _proc(0, json.dumps({
                        "environment": {"server_version": "6.10", "certificate_fingerprint": "abcdef0123456789ffff"},
                        "config": {"core.https_address": ":8443"},
                    }))
                if path == "/1.0/instances?recursion=1":
                    return _proc(0, json.dumps([
                        {"name": "tiny10", "type": "virtual-machine", "status": "Stopped"},
                        {"name": "nginx", "type": "container", "status": "Running"},
                        {"name": "db", "type": "container", "status": "Running"},
                    ]))
                if path == "/1.0/storage-pools":
                    return _proc(0, json.dumps(["/1.0/storage-pools/default", "/1.0/storage-pools/hdd-pool"]))
                if path == "/1.0/networks":
                    return _proc(0, json.dumps(["/1.0/networks/incusbr0"]))
                if path == "/1.0/profiles":
                    return _proc(0, json.dumps(["/1.0/profiles/default"]))
                if path == "/1.0/profiles/default":
                    return _proc(0, json.dumps({
                        "config": {"security.nesting": "true"},
                        "devices": {
                            "root": {"type": "disk", "path": "/", "pool": "default"},
                            "eth0": {"type": "nic", "network": "incusbr0"},
                        },
                    }))
                if path == "/1.0/certificates?recursion=1":
                    return _proc(0, json.dumps([
                        {"name": "laptop", "type": "client", "fingerprint": "1111222233334444", "restricted": False}
                    ]))
            if args[:4] == ["incus", "remote", "list", "--format"]:
                return _proc(0, json.dumps({
                    "local": {"Addr": "unix://", "Protocol": "incus", "Public": False, "Static": True},
                    "docker": {"Addr": "https://docker.io", "Protocol": "oci", "Public": True, "Static": False},
                }))
            return _proc(1, stderr=f"unexpected {args}")

        with (
            mock.patch.object(api.shutil, "which", return_value="/usr/bin/incus"),
            mock.patch.object(api, "_systemctl_state", return_value="active"),
            mock.patch.object(api, "find_ui_assets", return_value=(True, "/opt/incus/ui/index.html")),
            mock.patch.object(api, "_run_cmd", side_effect=fake_run),
            mock.patch.object(api, "_probe_ui_https", return_value={"ui_reachable": True, "ui_http_status": 200, "ui_error": None}),
        ):
            rc, data = _run_main(["status"])

        self.assertEqual(rc, 0)
        self.assertTrue(data["ok"])
        self.assertTrue(data["daemon_reachable"])
        self.assertTrue(data["ui_reachable"])
        self.assertEqual(data["https_port"], 8443)
        self.assertEqual(data["instances"], {"total": 3, "running": 2, "stopped": 1, "vms": 1, "containers": 2})
        self.assertEqual(data["storage_pools"], ["default", "hdd-pool"])
        self.assertEqual(data["networks"], ["incusbr0"])
        self.assertTrue(data["default_profile"]["nesting"])
        self.assertTrue(data["default_profile"]["has_root_disk"])
        self.assertTrue(data["default_profile"]["has_nic"])
        self.assertEqual(len(data["certificates"]), 1)
        self.assertEqual(len(data["remotes"]), 2)
        self.assertEqual(data["errors"], [])


class TestMutations(unittest.TestCase):
    def test_set_https_address_and_disable(self) -> None:
        with mock.patch.object(api, "_run_cmd", return_value=_proc(0)) as mocked:
            rc, data = _run_main(["set-https-address", "--address", ":8443"])
        self.assertEqual(rc, 0)
        self.assertEqual(data["https_address"], ":8443")
        mocked.assert_called_once_with(["incus", "config", "set", "core.https_address", ":8443"])

        with mock.patch.object(api, "_run_cmd", return_value=_proc(0)) as mocked:
            rc, data = _run_main(["set-https-address", "--disable"])
        self.assertEqual(rc, 0)
        self.assertEqual(data["https_address"], "")
        mocked.assert_called_once_with(["incus", "config", "unset", "core.https_address"])

        rc, data = _run_main(["set-https-address", "--address", "bad address"])
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    def test_trust_add_token(self) -> None:
        token = "eyJjbGllbnRfbmFtZSI6Im15LWJyb3dzZXIiLCJ0b2tlbiI6IjAxMjM0NTY3ODkwIn0="
        with mock.patch.object(api, "_run_cmd", return_value=_proc(0, stdout=f"Client my-browser:\n{token}\n")) as mocked:
            rc, data = _run_main(["trust-add-token", "--name", "my-browser"])
        self.assertEqual(rc, 0)
        self.assertEqual(data["token"], token)
        mocked.assert_called_once_with(["incus", "config", "trust", "add", "my-browser"])

        rc, data = _run_main(["trust-add-token", "--name", "../bad"])
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    def test_trust_add_cert_writes_and_cleans_tempfile(self) -> None:
        pem = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
        captured_path: list[str] = []

        def fake_run(args: list[str], timeout: int = 10) -> subprocess.CompletedProcess[str]:
            self.assertEqual(args[:4], ["incus", "config", "trust", "add-certificate"])
            path = args[4]
            captured_path.append(path)
            self.assertTrue(Path(path).is_file())
            self.assertEqual(Path(path).read_text(encoding="utf-8"), pem)
            return _proc(0)

        with mock.patch.object(api, "_run_cmd", side_effect=fake_run):
            rc, data = _run_main(["trust-add-cert", "--name", "browser-1"], stdin_text=pem)
        self.assertEqual(rc, 0)
        self.assertEqual(data["name"], "browser-1")
        self.assertEqual(len(captured_path), 1)
        self.assertFalse(Path(captured_path[0]).exists(), "temp cert must be removed")

        rc, data = _run_main(["trust-add-cert", "--name", "browser-1"], stdin_text="invalid")
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    def test_trust_remove(self) -> None:
        fp = "0123456789abcdef0123456789abcdef"
        with mock.patch.object(api, "_run_cmd", return_value=_proc(0)) as mocked:
            rc, data = _run_main(["trust-remove", "--fingerprint", fp.upper()])
        self.assertEqual(rc, 0)
        self.assertEqual(data["fingerprint"], fp)
        mocked.assert_called_once_with(["incus", "config", "trust", "remove", fp])

        rc, data = _run_main(["trust-remove", "--fingerprint", "short"])
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    def test_remote_add_and_remove(self) -> None:
        with mock.patch.object(api, "_run_cmd", return_value=_proc(0)) as mocked:
            rc, data = _run_main(["remote-add", "--name", "docker", "--url", "https://docker.io", "--protocol", "oci"])
        self.assertEqual(rc, 0)
        self.assertEqual(data["protocol"], "oci")
        mocked.assert_called_once_with(["incus", "remote", "add", "docker", "https://docker.io", "--protocol=oci"])

        rc, data = _run_main(["remote-add", "--name", "bad", "--url", "ftp://docker.io", "--protocol", "oci"])
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        rc, data = _run_main(["remote-remove", "--name", "local"])
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        with mock.patch.object(api, "_run_cmd", return_value=_proc(0)) as mocked:
            rc, data = _run_main(["remote-remove", "--name", "docker"])
        self.assertEqual(rc, 0)
        mocked.assert_called_once_with(["incus", "remote", "remove", "docker"])

    def test_set_profile_nesting(self) -> None:
        with mock.patch.object(api, "_run_cmd", return_value=_proc(0)) as mocked:
            rc, data = _run_main(["set-profile-nesting", "--profile", "default", "--enabled", "true"])
        self.assertEqual(rc, 0)
        self.assertTrue(data["nesting"])
        mocked.assert_called_once_with(["incus", "profile", "set", "default", "security.nesting=true"])

        with mock.patch.object(api, "_run_cmd", return_value=_proc(0)) as mocked:
            rc, data = _run_main(["set-profile-nesting", "--profile", "default", "--enabled", "false"])
        self.assertEqual(rc, 0)
        self.assertFalse(data["nesting"])
        mocked.assert_called_once_with(["incus", "profile", "unset", "default", "security.nesting"])

    def test_service_action(self) -> None:
        with (
            mock.patch.object(api.shutil, "which", return_value="/usr/bin/systemctl"),
            mock.patch.object(api, "_run_cmd", return_value=_proc(0)) as mocked,
            mock.patch.object(api, "_systemctl_state", return_value="active"),
        ):
            rc, data = _run_main(["service-action", "--action", "restart"])
        self.assertEqual(rc, 0)
        self.assertEqual(data["service_state"], "active")
        mocked.assert_called_once_with(["/usr/bin/systemctl", "restart", "incus.service"], timeout=30)

    def test_cockpit_mode_exits_zero_on_errors_and_app_js_uses_cockpit_done_fail(self) -> None:
        # Without --cockpit: CLI returns exit code 1 with ok=False
        rc_cli, data_cli = _run_main(["set-https-address", "--address", "bad address"])
        self.assertEqual(rc_cli, 1)
        self.assertFalse(data_cli["ok"])
        self.assertIn("Invalid HTTPS address", data_cli["error"])

        # With --cockpit: returns exit code 0 so Cockpit reads JSON error payload cleanly
        rc_ckpt, data_ckpt = _run_main(["--cockpit", "set-https-address", "--address", "bad address"])
        self.assertEqual(rc_ckpt, 0)
        self.assertFalse(data_ckpt["ok"])
        self.assertIn("Invalid HTTPS address", data_ckpt["error"])

        with mock.patch.object(api, "cmd_status", side_effect=subprocess.TimeoutExpired(["incus"], 10)):
            rc_to, data_to = _run_main(["--cockpit", "status"])
        self.assertEqual(rc_to, 0)
        self.assertFalse(data_to["ok"])
        self.assertIn("timed out", data_to["error"].lower())

        # argparse errors also return structured JSON (and exit 0 in --cockpit mode)
        rc_bad_cli, data_bad_cli = _run_main(["service-action", "--action", "bogus"])
        self.assertEqual(rc_bad_cli, 2)
        self.assertFalse(data_bad_cli["ok"])
        rc_bad_ckpt, data_bad_ckpt = _run_main(["--cockpit", "service-action", "--action", "bogus"])
        self.assertEqual(rc_bad_ckpt, 0)
        self.assertFalse(data_bad_ckpt["ok"])
        self.assertIn("invalid choice", data_bad_ckpt["error"].lower())

        # Verify cockpit-incus/app.js spawnApi passes --cockpit and uses .done(...).fail(...)
        app_js = (MODULE_PATH.parent / "app.js").read_text(encoding="utf-8")
        self.assertIn('"--cockpit"', app_js)
        self.assertIn("proc.done(onDone).fail(onFail)", app_js)


if __name__ == "__main__":
    unittest.main()
