#!/usr/bin/env bash
# Install, preview, or remove the NAS Game Updater Cockpit WebUI plugin.
#
# Usage:
#   sudo ./cockpit/install_cockpit.sh              # Install system-wide to /usr/share/cockpit/nas-game-updater
#   ./cockpit/install_cockpit.sh --user            # Install for current user (~/.local/share/cockpit/nas-game-updater)
#   sudo ./cockpit/install_cockpit.sh --symlink    # Symlink /usr/share/cockpit/nas-game-updater -> ./cockpit (dev mode)
#   ./cockpit/install_cockpit.sh --user --symlink  # Symlink user Cockpit plugin dir -> ./cockpit
#   ./cockpit/install_cockpit.sh --print           # Preview destination path and generated plugin-config.json
#   sudo ./cockpit/install_cockpit.sh --remove     # Remove installed plugin directory or symlink
#   ./cockpit/install_cockpit.sh --user --remove   # Remove user-installed plugin directory or symlink
#
# Optional environment overrides:
#   PACKAGE_NAME="nas-game-updater"                # Cockpit plugin directory name
#   DEST_DIR="/usr/share/cockpit/nas-game-updater" # Explicit install target path
#   PYTHON_BIN="/usr/bin/python3"                  # Python interpreter path written to plugin-config.json

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
API_SCRIPT="${SCRIPT_DIR}/nas_cockpit_api.py"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || echo /usr/bin/python3)}"
PACKAGE_NAME="${PACKAGE_NAME:-nas-game-updater}"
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
  "zfs_ui.js"
  "dashboard_ui.js"
  "app.js"
)

for req in "$API_SCRIPT" "${PLUGIN_FILES[@]/#/${SCRIPT_DIR}/}"; do
  if [[ ! -f "$req" ]]; then
    echo "Error: Required plugin asset not found: ${req}" >&2
    exit 1
  fi
done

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
    echo "[+] Removed Cockpit plugin symlink: ${DEST_DIR}"
  elif [[ -d "$DEST_DIR" ]]; then
    ensure_path_writable "$DEST_DIR"
    rm -rf "$DEST_DIR"
    echo "[+] Removed Cockpit plugin directory: ${DEST_DIR}"
  elif [[ -e "$DEST_DIR" ]]; then
    ensure_path_writable "$DEST_DIR"
    rm -f "$DEST_DIR"
    echo "[+] Removed Cockpit plugin entry: ${DEST_DIR}"
  else
    echo "[*] Cockpit plugin is not installed at ${DEST_DIR}."
  fi
  exit 0
fi

if [[ ! -x "$API_SCRIPT" && -w "$API_SCRIPT" ]]; then
  chmod +x "$API_SCRIPT"
fi

# Precompile .pyc bytecode as the repo owner so Cockpit's PYTHONDONTWRITEBYTECODE=1
# invocations load bytecode directly without AST-compiling on every poll.
if command -v python3 >/dev/null 2>&1; then
  PY_COMPILE_TARGETS=(
    "${REPO_DIR}/nas_common.py"
    "${REPO_DIR}/zfs_backend.py"
    "${REPO_DIR}/clone_serving.py"
    "${REPO_DIR}/storage_manager.py"
    "${REPO_DIR}/merge_clone_changes.py"
    "${REPO_DIR}/ai_advisor.py"
    "${REPO_DIR}/win_redirects.py"
    "${REPO_DIR}/maintenance_mount.py"
    "${REPO_DIR}/refresh_clones.py"
    "${REPO_DIR}/update_all_games.py"
    "${REPO_DIR}/manage_games.py"
    "${REPO_DIR}/io_telemetry.py"
    "${API_SCRIPT}"
  )
  EXISTING_PY=()
  for _pyf in "${PY_COMPILE_TARGETS[@]}"; do
    [[ -f "$_pyf" ]] && EXISTING_PY+=("$_pyf")
  done
  if [[ ${#EXISTING_PY[@]} -gt 0 ]]; then
    if [[ "${EUID:-$(id -u)}" -eq 0 && -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]] && command -v runuser >/dev/null 2>&1; then
      runuser -u "$SUDO_USER" -- python3 -m py_compile "${EXISTING_PY[@]}" 2>/dev/null || true
    elif [[ -w "$REPO_DIR" ]]; then
      python3 -m py_compile "${EXISTING_PY[@]}" 2>/dev/null || true
    fi
  fi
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
  echo "[+] Linked Cockpit plugin: ${DEST_DIR} -> ${SCRIPT_DIR}"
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
  echo "[+] Installed Cockpit plugin to ${DEST_DIR}"
fi

# Cockpit loads ~/.local/share/cockpit/<pkg> ahead of /usr/share/cockpit/<pkg>.
# When installing system-wide via sudo, clean up any user-local copy for SUDO_USER
# so it cannot shadow the newly installed system-wide plugin.
if [[ "$SCOPE" == "system" && -z "$EXPLICIT_DEST_DIR" && -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
  SUDO_HOME="$(getent passwd "$SUDO_USER" | cut -d: -f6 || true)"
  USER_SHADOW_DIR="${SUDO_HOME}/.local/share/cockpit/${PACKAGE_NAME}"
  if [[ -n "$SUDO_HOME" && ( -d "$USER_SHADOW_DIR" || -L "$USER_SHADOW_DIR" ) ]]; then
    rm -rf "$USER_SHADOW_DIR"
    echo "[*] Removed user-local override ${USER_SHADOW_DIR} so system install takes effect."
  fi
fi

echo "[*] Reload Cockpit in your browser and select 'NAS Game Updater' in the sidebar."
echo "[*] Enable Administrative Access in Cockpit to perform updates, refreshes, or timing changes."
