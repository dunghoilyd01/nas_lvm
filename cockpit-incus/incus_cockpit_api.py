#!/usr/bin/env python3
"""JSON CLI backend for the standalone Incus Cockpit WebUI plugin.

Uses only the Python 3 standard library. Invoked by Cockpit via:
    cockpit.spawn([pythonBin, apiScript, <subcommand>, ...], { superuser: "try" })

Never invokes a shell (shell=False always). All subcommands print a single JSON
object to stdout and exit 0 on success (or non-zero with {"ok": false, "error": ...}
on validation/execution failures).
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

UI_CANDIDATE_PATHS = (
    "/opt/incus/ui/index.html",
    "/usr/share/incus-ui/index.html",
    "/usr/share/incus-ui-canonical/index.html",
    "/var/lib/incus/ui/index.html",
)

ALLOWED_SERVICE_ACTIONS = ("start", "restart")
DEFAULT_TIMEOUT_SEC = 10
PROBE_TIMEOUT_SEC = 2.0
ENRICHED_PATH = (
    "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"
)

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
FINGERPRINT_RE = re.compile(r"^[0-9a-fA-F]{12,128}$")
HOSTNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


class ApiError(RuntimeError):
    """Expected validation or command error surfaced cleanly as JSON."""


def _build_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PATH", "")
    parts = [p for p in ENRICHED_PATH.split(":") if p]
    for p in existing.split(":"):
        if p and p not in parts:
            parts.append(p)
    env["PATH"] = ":".join(parts)
    env["LC_ALL"] = "C"
    return env


def _run_cmd(args: list[str], timeout: int = DEFAULT_TIMEOUT_SEC) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
        env=_build_env(),
    )


def _ok(payload: dict[str, Any]) -> int:
    data = {"ok": True, **payload}
    print(json.dumps(data))
    return 0


def _err(message: str, code: int = 1, extra: dict[str, Any] | None = None) -> int:
    data: dict[str, Any] = {"ok": False, "error": message}
    if extra:
        data.update(extra)
    print(json.dumps(data))
    return code


def parse_https_address(addr: str) -> dict[str, Any]:
    """Parse an Incus core.https_address value like ':8443', '0.0.0.0:8443', '[::]:8443', or 'host:8443'."""
    raw = (addr or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return {"valid": False, "host": "", "port": None}

    host = ""
    port_str = ""

    if raw.startswith("["):
        match = re.fullmatch(r"\[([^\]]+)\]:([0-9]{1,5})", raw)
        if not match:
            return {"valid": False, "host": "", "port": None}
        host_inner, port_str = match.group(1), match.group(2)
        try:
            ipaddress.IPv6Address(host_inner)
        except ValueError:
            return {"valid": False, "host": "", "port": None}
        host = host_inner
    else:
        if raw.count(":") != 1:
            return {"valid": False, "host": "", "port": None}
        host, port_str = raw.split(":", 1)
        if not port_str.isdigit():
            return {"valid": False, "host": "", "port": None}
        if host != "":
            if re.fullmatch(r"[0-9.]+", host):
                try:
                    ipaddress.IPv4Address(host)
                except ValueError:
                    return {"valid": False, "host": "", "port": None}
            elif not HOSTNAME_RE.fullmatch(host):
                return {"valid": False, "host": "", "port": None}

    port = int(port_str)
    if port < 1 or port > 65535:
        return {"valid": False, "host": "", "port": None}

    return {"valid": True, "host": host, "port": port}


def validate_https_address(addr: str) -> str:
    cleaned = (addr or "").strip()
    parsed = parse_https_address(cleaned)
    if not parsed["valid"]:
        raise ApiError(
            f"Invalid HTTPS address '{addr}'. Expected ':8443', '0.0.0.0:8443', '[::]:8443', or 'host:port'."
        )
    return cleaned


def validate_client_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not NAME_RE.fullmatch(cleaned):
        raise ApiError(
            "Invalid client name. Use 1-64 characters: letters, digits, '.', '_', or '-', starting with alphanumeric."
        )
    return cleaned


def validate_fingerprint(fp: str) -> str:
    cleaned = (fp or "").strip().lower()
    if not FINGERPRINT_RE.fullmatch(cleaned):
        raise ApiError("Invalid certificate fingerprint. Expected 12-128 hex characters.")
    return cleaned


def validate_pem_certificate(pem: str) -> str:
    cleaned = (pem or "").strip()
    if not cleaned:
        raise ApiError("Certificate PEM content is empty.")
    if "-----BEGIN CERTIFICATE-----" not in cleaned or "-----END CERTIFICATE-----" not in cleaned:
        raise ApiError("Invalid PEM certificate. Expected BEGIN/END CERTIFICATE markers.")
    if len(cleaned) > 65536:
        raise ApiError("Certificate PEM content is unexpectedly large (>64 KiB).")
    return cleaned + "\n"


def extract_trust_token(output: str) -> str:
    """Extract the base64 trust token from `incus config trust add <name>` output."""
    lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
    if not lines:
        return ""
    # Typically the token is the final standalone long line without spaces.
    for line in reversed(lines):
        if " " not in line and len(line) >= 32:
            return line
    return lines[-1]


def find_ui_assets() -> tuple[bool, str | None]:
    candidates: list[str] = []
    env_ui = os.environ.get("INCUS_UI", "").strip()
    if env_ui:
        p = Path(env_ui)
        candidates.append(str(p if p.name == "index.html" else p / "index.html"))
    candidates.extend(UI_CANDIDATE_PATHS)

    for candidate in candidates:
        try:
            if Path(candidate).is_file():
                return True, candidate
        except OSError:
            continue
    return False, None


def _systemctl_state(unit: str) -> str:
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return "unknown"
    try:
        proc = _run_cmd([systemctl, "is-active", unit], timeout=5)
        state = (proc.stdout or proc.stderr or "").strip().splitlines()
        return state[0] if state else "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _incus_query(path: str, timeout: int = DEFAULT_TIMEOUT_SEC) -> tuple[Any | None, str | None]:
    try:
        proc = _run_cmd(["incus", "query", path], timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"incus query {path} failed (exit {proc.returncode})").strip()
        return None, err
    try:
        return json.loads(proc.stdout or "null"), None
    except json.JSONDecodeError as exc:
        return None, f"Invalid JSON from incus query {path}: {exc}"


def _probe_ui_https(port: int, host: str = "") -> dict[str, Any]:
    cleaned_host = (host or "").strip()
    if not cleaned_host or cleaned_host == "0.0.0.0":
        probe_host = "127.0.0.1"
    elif cleaned_host == "::":
        probe_host = "[::1]"
    elif ":" in cleaned_host and not cleaned_host.startswith("["):
        probe_host = f"[{cleaned_host}]"
    else:
        probe_host = cleaned_host
    url = f"https://{probe_host}:{port}/ui/"
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=PROBE_TIMEOUT_SEC) as resp:
            status_code = getattr(resp, "status", resp.getcode())
            return {
                "ui_reachable": 200 <= int(status_code) < 400,
                "ui_http_status": int(status_code),
                "ui_error": None,
            }
    except urllib.error.HTTPError as exc:
        # An HTTP error (e.g., 401/403/404) still tells us the HTTPS listener responded.
        return {
            "ui_reachable": False,
            "ui_http_status": int(exc.code),
            "ui_error": f"HTTP {exc.code}: {exc.reason}",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ui_reachable": False,
            "ui_http_status": None,
            "ui_error": str(exc),
        }


def _extract_names(items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    names: list[str] = []
    for entry in items:
        if isinstance(entry, str):
            names.append(entry.rstrip("/").split("/")[-1])
        elif isinstance(entry, dict) and entry.get("name"):
            names.append(str(entry["name"]))
    return sorted(names)


def cmd_status(_args: argparse.Namespace) -> int:
    incus_bin = shutil.which("incus", path=_build_env()["PATH"])
    installed = incus_bin is not None
    service_state = _systemctl_state("incus.service")
    socket_state = _systemctl_state("incus.socket")
    ui_present, ui_path = find_ui_assets()

    payload: dict[str, Any] = {
        "installed": installed,
        "incus_bin": incus_bin,
        "service_state": service_state,
        "socket_state": socket_state,
        "daemon_reachable": False,
        "permission_denied": False,
        "ui_assets_present": ui_present,
        "ui_assets_path": ui_path,
        "server_version": None,
        "certificate_fingerprint": None,
        "https_address": "",
        "https_host": "",
        "https_port": None,
        "ui_reachable": False,
        "ui_http_status": None,
        "ui_error": None,
        "instances": {
            "total": 0,
            "running": 0,
            "stopped": 0,
            "vms": 0,
        },
        "storage_pools": [],
        "networks": [],
        "profiles": [],
        "default_profile": {
            "exists": False,
            "has_root_disk": False,
            "has_nic": False,
            "root_pool": None,
            "network": None,
        },
        "certificates": [],
        "errors": [],
    }

    if not installed:
        return _ok(payload)

    info, err = _incus_query("/1.0")
    if err or not isinstance(info, dict):
        if err:
            payload["errors"].append(err)
            lowered = err.lower()
            if "permission denied" in lowered or "forbidden" in lowered or "not authorized" in lowered:
                payload["permission_denied"] = True
        return _ok(payload)

    payload["daemon_reachable"] = True
    env = info.get("environment") if isinstance(info.get("environment"), dict) else {}
    cfg = info.get("config") if isinstance(info.get("config"), dict) else {}
    payload["server_version"] = env.get("server_version")
    payload["certificate_fingerprint"] = env.get("certificate_fingerprint")

    https_addr = str(cfg.get("core.https_address") or "").strip()
    payload["https_address"] = https_addr
    if https_addr:
        parsed_addr = parse_https_address(https_addr)
        if parsed_addr["valid"]:
            payload["https_host"] = parsed_addr["host"]
            payload["https_port"] = parsed_addr["port"]
            probe = _probe_ui_https(int(parsed_addr["port"]), str(parsed_addr["host"] or ""))
            payload.update(probe)
        else:
            payload["ui_error"] = f"Configured core.https_address '{https_addr}' could not be parsed."

    instances, inst_err = _incus_query("/1.0/instances?recursion=1")
    if inst_err:
        payload["errors"].append(inst_err)
    elif isinstance(instances, list):
        counts = {"total": 0, "running": 0, "stopped": 0, "vms": 0}
        for inst in instances:
            if not isinstance(inst, dict):
                continue
            counts["total"] += 1
            st = str(inst.get("status", "")).lower()
            if st == "running":
                counts["running"] += 1
            elif st == "stopped":
                counts["stopped"] += 1
            itype = str(inst.get("type", "")).lower()
            if itype == "virtual-machine":
                counts["vms"] += 1
        payload["instances"] = counts

    pools, pool_err = _incus_query("/1.0/storage-pools")
    if pool_err:
        payload["errors"].append(pool_err)
    else:
        payload["storage_pools"] = _extract_names(pools)

    networks, net_err = _incus_query("/1.0/networks")
    if net_err:
        payload["errors"].append(net_err)
    else:
        payload["networks"] = _extract_names(networks)

    profiles, prof_err = _incus_query("/1.0/profiles")
    if prof_err:
        payload["errors"].append(prof_err)
    else:
        payload["profiles"] = _extract_names(profiles)

    def_prof, def_err = _incus_query("/1.0/profiles/default")
    if def_err:
        payload["errors"].append(def_err)
    elif isinstance(def_prof, dict):
        p_devs = def_prof.get("devices") if isinstance(def_prof.get("devices"), dict) else {}
        root_dev = p_devs.get("root") if isinstance(p_devs.get("root"), dict) else None
        nic_dev = None
        for dev in p_devs.values():
            if isinstance(dev, dict) and dev.get("type") == "nic":
                nic_dev = dev
                break
        payload["default_profile"] = {
            "exists": True,
            "has_root_disk": bool(root_dev and root_dev.get("type") == "disk"),
            "has_nic": nic_dev is not None,
            "root_pool": str(root_dev.get("pool")) if root_dev and root_dev.get("pool") else None,
            "network": str(nic_dev.get("network")) if nic_dev and nic_dev.get("network") else None,
        }

    certs, cert_err = _incus_query("/1.0/certificates?recursion=1")
    if cert_err:
        payload["errors"].append(cert_err)
    elif isinstance(certs, list):
        cert_list: list[dict[str, Any]] = []
        for cert in certs:
            if not isinstance(cert, dict):
                continue
            cert_list.append(
                {
                    "name": str(cert.get("name", "")),
                    "type": str(cert.get("type", "")),
                    "fingerprint": str(cert.get("fingerprint", "")),
                    "restricted": bool(cert.get("restricted", False)),
                }
            )
        payload["certificates"] = sorted(cert_list, key=lambda c: (c["name"].lower(), c["fingerprint"]))

    return _ok(payload)


def cmd_set_https_address(args: argparse.Namespace) -> int:
    if args.disable:
        proc = _run_cmd(["incus", "config", "unset", "core.https_address"])
        if proc.returncode != 0:
            raise ApiError((proc.stderr or proc.stdout or "Failed to unset core.https_address").strip())
        return _ok({"https_address": ""})

    if not args.address:
        raise ApiError("Provide --address <addr> or --disable.")
    addr = validate_https_address(args.address)
    proc = _run_cmd(["incus", "config", "set", "core.https_address", addr])
    if proc.returncode != 0:
        raise ApiError((proc.stderr or proc.stdout or "Failed to set core.https_address").strip())
    return _ok({"https_address": addr})


def cmd_trust_add_token(args: argparse.Namespace) -> int:
    name = validate_client_name(args.name)
    proc = _run_cmd(["incus", "config", "trust", "add", name])
    if proc.returncode != 0:
        raise ApiError((proc.stderr or proc.stdout or "Failed to generate trust token").strip())
    raw = (proc.stdout or "").strip()
    token = extract_trust_token(raw)
    if not token:
        raise ApiError("Trust command succeeded but no token was found in output.")
    return _ok({"name": name, "token": token, "raw": raw})


def cmd_trust_add_cert(args: argparse.Namespace) -> int:
    name = validate_client_name(args.name)
    pem_input = sys.stdin.read(65537)
    pem = validate_pem_certificate(pem_input)

    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="incus-cockpit-cert-", suffix=".crt")
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(pem)
        proc = _run_cmd(["incus", "config", "trust", "add-certificate", tmp_path, "--name", name])
        if proc.returncode != 0:
            raise ApiError((proc.stderr or proc.stdout or "Failed to add trusted certificate").strip())
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return _ok({"name": name})


def cmd_trust_remove(args: argparse.Namespace) -> int:
    fp = validate_fingerprint(args.fingerprint)
    proc = _run_cmd(["incus", "config", "trust", "remove", fp])
    if proc.returncode != 0:
        raise ApiError((proc.stderr or proc.stdout or "Failed to remove trusted certificate").strip())
    return _ok({"fingerprint": fp})


def cmd_service_action(args: argparse.Namespace) -> int:
    action = (args.action or "").strip().lower()
    if action not in ALLOWED_SERVICE_ACTIONS:
        raise ApiError(f"Unsupported service action '{action}'. Allowed: {', '.join(ALLOWED_SERVICE_ACTIONS)}.")
    systemctl = shutil.which("systemctl")
    if not systemctl:
        raise ApiError("systemctl binary not found on host.")
    proc = _run_cmd([systemctl, action, "incus.service"], timeout=30)
    if proc.returncode != 0:
        raise ApiError((proc.stderr or proc.stdout or f"systemctl {action} incus.service failed").strip())
    return _ok({"action": action, "service_state": _systemctl_state("incus.service")})


class _CockpitArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that routes parse failures through the JSON API error path."""

    def error(self, message: str) -> None:
        exc = ApiError(message)
        exc.exit_code = 2
        raise exc


def build_parser() -> argparse.ArgumentParser:
    parser = _CockpitArgumentParser(description="Backend API for the standalone Incus Cockpit plugin.")
    parser.add_argument(
        "--cockpit",
        action="store_true",
        help="Exit 0 after printing JSON error payloads (for Cockpit spawn).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Inspect Incus installation, Web UI, certs, and VM readiness.")
    p_status.set_defaults(func=cmd_status)

    p_https = sub.add_parser("set-https-address", help="Configure or disable core.https_address.")
    p_https.add_argument("--address", default="", help="Bind address, e.g. :8443 or 0.0.0.0:8443")
    p_https.add_argument("--disable", action="store_true", help="Unset core.https_address")
    p_https.set_defaults(func=cmd_set_https_address)

    p_tok = sub.add_parser("trust-add-token", help="Create a one-time trust token for Incus Web UI.")
    p_tok.add_argument("--name", required=True, help="Friendly client name")
    p_tok.set_defaults(func=cmd_trust_add_token)

    p_cert = sub.add_parser("trust-add-cert", help="Add a trusted client PEM certificate from stdin.")
    p_cert.add_argument("--name", required=True, help="Friendly client name")
    p_cert.set_defaults(func=cmd_trust_add_cert)

    p_rm_cert = sub.add_parser("trust-remove", help="Revoke a trusted client certificate.")
    p_rm_cert.add_argument("--fingerprint", required=True, help="Certificate SHA-256 fingerprint")
    p_rm_cert.set_defaults(func=cmd_trust_remove)

    p_svc = sub.add_parser("service-action", help="Start or restart incus.service.")
    p_svc.add_argument("--action", required=True, choices=ALLOWED_SERVICE_ACTIONS, help="Service action")
    p_svc.set_defaults(func=cmd_service_action)

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    cockpit_mode = "--cockpit" in raw_argv
    parser = build_parser()
    try:
        args = parser.parse_args(raw_argv)
        cockpit_mode = bool(getattr(args, "cockpit", False))
        return args.func(args)
    except ApiError as exc:
        return _err(str(exc), 0 if cockpit_mode else int(getattr(exc, "exit_code", 1)))
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        return code
    except subprocess.TimeoutExpired:
        return _err("Command timed out while communicating with Incus.", 0 if cockpit_mode else 1)
    except Exception as exc:  # noqa: BLE001
        return _err(f"Unexpected error: {exc}", 0 if cockpit_mode else 1)


if __name__ == "__main__":
    sys.exit(main())
