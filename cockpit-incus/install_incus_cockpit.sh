#!/usr/bin/env bash
# Install, preview, check, or remove the standalone Incus Web UI Cockpit plugin.
#
# Usage:
#   sudo ./cockpit-incus/install_incus_cockpit.sh              # Install to /usr/share/cockpit/incus-ui
#   ./cockpit-incus/install_incus_cockpit.sh --user            # Install to ~/.local/share/cockpit/incus-ui
#   sudo ./cockpit-incus/install_incus_cockpit.sh --symlink    # Symlink /usr/share/cockpit/incus-ui -> ./cockpit-incus
#   ./cockpit-incus/install_incus_cockpit.sh --user --symlink  # Symlink user plugin dir -> ./cockpit-incus
#   ./cockpit-incus/install_incus_cockpit.sh --print           # Preview destination and generated plugin-config.json
#   ./cockpit-incus/install_incus_cockpit.sh --check           # Run incus_cockpit_api.py status summary
#   sudo ./cockpit-incus/install_incus_cockpit.sh --remove     # Remove installed plugin directory or symlink
#   ./cockpit-incus/install_incus_cockpit.sh --user --remove   # Remove user-installed plugin directory or symlink
#
# Optional environment overrides:
#   PACKAGE_NAME="incus-ui"                                    # Cockpit plugin directory name
#   DEST_DIR="/usr/share/cockpit/incus-ui"                     # Explicit install target path
#   PYTHON_BIN="/usr/bin/python3"                              # Python interpreter path written to plugin-config.json

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
API_SCRIPT="${SCRIPT_DIR}/incus_cockpit_api.py"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || echo /usr/bin/python3)}"
PACKAGE_NAME="${PACKAGE_NAME:-incus-ui}"
EXPLICIT_DEST_DIR="${DEST_DIR:-}"

MODE="install"
SCOPE="system"
USE_SYMLINK="false"

set_mode() {
  local next="$1"
  local flag="$2"
  if [[ "$MODE" != "install" && "$MODE" != "$next" ]]; then
    echo "Error: Cannot combine '${flag}' with '--${MODE}'." >&2
    exit 1
  fi
  MODE="$next"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --user|-u)
      SCOPE="user"
      shift
      ;;
    --system)
      SCOPE="system"
      shift
      ;;
    --symlink|-s)
      USE_SYMLINK="true"
      shift
      ;;
    --print|-p)
      set_mode "print" "$1"
      shift
      ;;
    --check|-c)
      set_mode "check" "$1"
      shift
      ;;
    --remove|-r)
      set_mode "remove" "$1"
      shift
      ;;
    -h|--help)
      awk 'NR == 1 { next } /^#/ { print; next } { exit }' "$0"
      exit 0
      ;;
    *)
      echo "Error: Unknown option '$1'. Run '$0 --help' for usage." >&2
      exit 1
      ;;
  esac
done

if [[ -n "$EXPLICIT_DEST_DIR" ]]; then
  DEST_DIR="$EXPLICIT_DEST_DIR"
elif [[ "$SCOPE" == "user" ]]; then
  DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
  DEST_DIR="${DATA_HOME}/cockpit/${PACKAGE_NAME}"
else
  DEST_DIR="/usr/share/cockpit/${PACKAGE_NAME}"
fi

PLUGIN_FILES=(
  "manifest.json"
  "index.html"
  "styles.css"
  "helpers.js"
  "app.js"
)

render_plugin_config() {
  "$PYTHON_BIN" - "$REPO_DIR" "$API_SCRIPT" "$PYTHON_BIN" <<'PY'
import json
import sys

payload = {
    "repoDir": sys.argv[1],
    "apiScript": sys.argv[2],
    "pythonBin": sys.argv[3],
}
print(json.dumps(payload, indent=2))
PY
}

ensure_path_writable() {
  local target_path="$1"
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    return 0
  fi
  local check_path="$target_path"
  while [[ ! -e "$check_path" && "$check_path" != "/" ]]; do
    check_path="$(dirname "$check_path")"
  done
  if [[ ! -w "$check_path" ]]; then
    echo "Error: Cannot write ${target_path} (${check_path} is not writable). Run with sudo or use --user." >&2
    exit 1
  fi
}

validate_safe_dest() {
  local target="$1"
  if [[ -z "$target" || "$target" == "/" || "$target" == "$HOME" || "$target" == "/usr" || "$target" == "/usr/share" || "$target" == "/usr/share/cockpit" ]]; then
    echo "Error: Refusing to operate on unsafe destination path '${target}'." >&2
    exit 1
  fi
}

if [[ "$MODE" == "check" ]]; then
  if [[ ! -f "$API_SCRIPT" ]]; then
    echo "Error: API script not found: ${API_SCRIPT}" >&2
    exit 1
  fi
  status_json="$("$PYTHON_BIN" "$API_SCRIPT" status)"
  "$PYTHON_BIN" - "$status_json" <<'PY'
import json
import sys

raw = sys.argv[1]
try:
    data = json.loads(raw)
except json.JSONDecodeError:
    print("Error: Invalid JSON returned by incus_cockpit_api.py", file=sys.stderr)
    print(raw, file=sys.stderr)
    sys.exit(1)

if not data.get("ok"):
    print(f"Status check failed: {data.get('error', 'unknown error')}", file=sys.stderr)
    sys.exit(1)

print("Incus Cockpit Readiness Summary")
print("-------------------------------")
print(f"  incus installed:    {'yes' if data.get('installed') else 'NO'} ({data.get('incus_bin') or 'missing'})")
print(f"  incus.service:      {data.get('service_state')}")
print(f"  incus.socket:       {data.get('socket_state')}")
print(f"  daemon reachable:   {'yes' if data.get('daemon_reachable') else 'NO'}")
print(f"  server version:     {data.get('server_version') or '-'}")
print(f"  UI assets present:  {'yes' if data.get('ui_assets_present') else 'NO'} ({data.get('ui_assets_path') or 'missing'})")
print(f"  core.https_address: {data.get('https_address') or '(unset)'}")
print(f"  UI probe reachable: {'yes' if data.get('ui_reachable') else 'NO'} (status: {data.get('ui_http_status') or '-'})")
if data.get("ui_error"):
    print(f"  UI probe note:      {data.get('ui_error')}")
inst = data.get("instances") or {}
print(f"  instances:          {inst.get('total', 0)} total ({inst.get('vms', 0)} VMs, {inst.get('containers', 0)} containers, {inst.get('running', 0)} running)")
print(f"  storage pools:      {', '.join(data.get('storage_pools') or []) or '(none)'}")
print(f"  networks:           {', '.join(data.get('networks') or []) or '(none)'}")
print(f"  profiles:           {', '.join(data.get('profiles') or []) or '(none)'}")
dp = data.get("default_profile") or {}
print(f"  default nesting:    {'enabled' if dp.get('nesting') else 'disabled'}")
print(f"  trusted certs:      {len(data.get('certificates') or [])}")
oci = [r["name"] for r in (data.get("remotes") or []) if r.get("protocol") == "oci"]
print(f"  OCI remotes:        {', '.join(oci) or '(none)'}")
if data.get("errors"):
    print("  warnings:")
    for err in data["errors"]:
        print(f"    - {err}")
PY
  exit 0
fi

for req in "$API_SCRIPT" "${PLUGIN_FILES[@]/#/${SCRIPT_DIR}/}"; do
  if [[ ! -f "$req" ]]; then
    echo "Error: Required plugin asset not found: ${req}" >&2
    exit 1
  fi
done

if [[ "$MODE" == "print" ]]; then
  echo "# Destination: ${DEST_DIR}"
  echo "# Symlink mode: ${USE_SYMLINK}"
  echo "# --- plugin-config.json ---"
  render_plugin_config
  exit 0
fi

validate_safe_dest "$DEST_DIR"

if [[ "$MODE" == "remove" ]]; then
  if [[ -L "$DEST_DIR" ]]; then
    ensure_path_writable "$(dirname "$DEST_DIR")"
    rm -f "$DEST_DIR"
    echo "[+] Removed Incus Cockpit plugin symlink: ${DEST_DIR}"
  elif [[ -d "$DEST_DIR" ]]; then
    ensure_path_writable "$DEST_DIR"
    rm -rf "$DEST_DIR"
    echo "[+] Removed Incus Cockpit plugin directory: ${DEST_DIR}"
  elif [[ -e "$DEST_DIR" ]]; then
    ensure_path_writable "$DEST_DIR"
    rm -f "$DEST_DIR"
    echo "[+] Removed Incus Cockpit plugin entry: ${DEST_DIR}"
  else
    echo "[*] Incus Cockpit plugin is not installed at ${DEST_DIR}."
  fi
  exit 0
fi

if [[ ! -x "$API_SCRIPT" && -w "$API_SCRIPT" ]]; then
  chmod +x "$API_SCRIPT"
fi

mkdir -p "$(dirname "$DEST_DIR")" 2>/dev/null || true
ensure_path_writable "$DEST_DIR"

if [[ "$USE_SYMLINK" == "true" ]]; then
  if [[ -d "$DEST_DIR" && ! -L "$DEST_DIR" ]]; then
    rm -rf "$DEST_DIR"
  elif [[ -e "$DEST_DIR" || -L "$DEST_DIR" ]]; then
    rm -f "$DEST_DIR"
  fi
  ln -s "$SCRIPT_DIR" "$DEST_DIR"
  echo "[+] Linked Incus Cockpit plugin: ${DEST_DIR} -> ${SCRIPT_DIR}"
  echo "[*] Note: Symlink mode leaves ${SCRIPT_DIR} clean; frontend resolves ~/.local/share/cockpit/${PACKAGE_NAME} or /usr/share/cockpit/${PACKAGE_NAME}."
else
  if [[ -L "$DEST_DIR" ]]; then
    rm -f "$DEST_DIR"
  fi
  mkdir -p "$DEST_DIR"
  for fname in "${PLUGIN_FILES[@]}"; do
    install -m 0644 "${SCRIPT_DIR}/${fname}" "${DEST_DIR}/${fname}"
  done
  tmp_cfg="$(mktemp "${DEST_DIR}/.plugin-config.XXXXXX")"
  if ! render_plugin_config > "$tmp_cfg"; then
    rm -f "$tmp_cfg"
    echo "Error: Failed to write plugin-config.json" >&2
    exit 1
  fi
  chmod 0644 "$tmp_cfg"
  mv -f "$tmp_cfg" "${DEST_DIR}/plugin-config.json"
  echo "[+] Installed Incus Cockpit plugin to ${DEST_DIR}"
fi

echo "[*] Reload Cockpit in your browser and select 'Incus' in the sidebar."
echo "[*] Use 'Settings & Setup' inside the plugin to enable :8443, trust browser certs, or add OCI/Docker remotes."
