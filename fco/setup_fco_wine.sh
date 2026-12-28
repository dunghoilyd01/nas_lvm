#!/usr/bin/env bash
# ==============================================================================
# One-Time Dependency & Wine Prefix Setup for FC Online (`setup_fco_wine.sh`)
#
# Installs headless X11, OCR, VNC, and video recording dependencies along with
# `umu-run` (default, bundles Steam Linux Runtime FreeType/GnuTLS for Proton)
# or system `wine`, creates the persistent prefix directory, and optionally
# switches `.env` to `FCO_BACKEND=wine`.
#
# Usage:
#   sudo ./fco/setup_fco_wine.sh                  # Install deps + umu-run + enable FCO_BACKEND=wine
#   sudo ./fco/setup_fco_wine.sh --runtime wine   # Use system Wine packages instead of umu-run
#   sudo ./fco/setup_fco_wine.sh --no-enable      # Install deps without switching FCO_BACKEND=wine
#   ./fco/setup_fco_wine.sh --check               # Check installed dependencies & Wine readiness
#   ./fco/setup_fco_wine.sh --print               # Preview actions without modifying the system
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
COMMON="${REPO_DIR}/nas_common.py"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || echo /usr/bin/python3)}"

RUNTIME="${FCO_WINE_RUNTIME:-umu}"
PREFIX_DIR="${FCO_WINE_PREFIX:-}"
PROTON_DIR="${FCO_PROTON_DIR:-}"
ENABLE_BACKEND="true"
MODE="install"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --runtime)
      RUNTIME="${2:?--runtime requires umu or wine}"
      shift 2
      ;;
    --runtime=*)
      RUNTIME="${1#*=}"
      shift
      ;;
    --prefix)
      PREFIX_DIR="${2:?--prefix requires a directory path}"
      shift 2
      ;;
    --prefix=*)
      PREFIX_DIR="${1#*=}"
      shift
      ;;
    --proton-dir)
      PROTON_DIR="${2:?--proton-dir requires a path or Proton name}"
      shift 2
      ;;
    --proton-dir=*)
      PROTON_DIR="${1#*=}"
      shift
      ;;
    --no-enable)
      ENABLE_BACKEND="false"
      shift
      ;;
    --check)
      MODE="check"
      shift
      ;;
    --print|-p)
      MODE="print"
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

case "$RUNTIME" in
  umu|wine) ;;
  *)
    echo "Error: Invalid --runtime '$RUNTIME' (expected 'umu' or 'wine')." >&2
    exit 1
    ;;
esac

RUN_AS_USER="$("$PYTHON_BIN" "$COMMON" --default-run-as)"
RUN_AS_HOME="$(getent passwd "$RUN_AS_USER" | cut -d: -f6 || true)"
if [[ -z "$RUN_AS_HOME" ]]; then
  RUN_AS_HOME="$HOME"
fi

if [[ -z "$PREFIX_DIR" ]]; then
  PREFIX_DIR="$("$PYTHON_BIN" "$COMMON" --get-env FCO_WINE_PREFIX || true)"
fi
if [[ -z "$PREFIX_DIR" ]]; then
  PREFIX_DIR="${RUN_AS_HOME}/.local/share/nas-game-updater/fco-wine"
fi

APT_BASE_PACKAGES=(
  xvfb
  openbox
  xdotool
  x11vnc
  ffmpeg
  tesseract-ocr
  rsync
  curl
  ca-certificates
  python3-pil
  xz-utils
  zstd
)
APT_OPTIONAL_PACKAGES=(
  novnc
  websockify
)

check_status() {
  echo "FC Online Wine Setup Check:"
  echo "  User:          ${RUN_AS_USER} (home: ${RUN_AS_HOME})"
  echo "  Runtime pref:  ${RUNTIME}"
  echo "  Prefix dir:    ${PREFIX_DIR}"
  local cmd
  for cmd in Xvfb openbox xdotool x11vnc ffmpeg tesseract rsync websockify umu-run wine; do
    if command -v "$cmd" >/dev/null 2>&1; then
      echo "  [OK]   $cmd -> $(command -v "$cmd")"
    else
      echo "  [MISS] $cmd"
    fi
  done
  if "$PYTHON_BIN" -c "import PIL" >/dev/null 2>&1; then
    echo "  [OK]   python3-pil"
  else
    echo "  [MISS] python3-pil"
  fi
  if [[ -d /usr/share/novnc || -d /usr/share/webapps/novnc ]]; then
    echo "  [OK]   novnc web assets"
  else
    echo "  [MISS] novnc web assets (optional)"
  fi
  if [[ -f "${PREFIX_DIR}/drive_c/Program Files (x86)/Garena/Garena/Garena.exe" || -f "${PREFIX_DIR}/pfx/drive_c/Program Files (x86)/Garena/Garena/Garena.exe" ]]; then
    echo "  [OK]   Garena.exe found in prefix"
  else
    echo "  [INFO] Garena.exe not installed in prefix yet (run --setup or --import)"
  fi
}

if [[ "$MODE" == "check" ]]; then
  check_status
  exit 0
fi

if [[ "$MODE" == "print" ]]; then
  echo "# Mode: install (${RUNTIME})"
  echo "# User: ${RUN_AS_USER}"
  echo "# Prefix: ${PREFIX_DIR}"
  echo "# Enable FCO_BACKEND=wine: ${ENABLE_BACKEND}"
  echo "apt-get install -y ${APT_BASE_PACKAGES[*]}"
  echo "apt-get install -y ${APT_OPTIONAL_PACKAGES[*]}  # optional noVNC browser support"
  if [[ "$RUNTIME" == "umu" ]]; then
    echo "# Install latest Open-Wine-Components/umu-launcher zipapp -> /usr/local/bin/umu-run (if missing)"
  else
    echo "dpkg --add-architecture i386 && apt-get update && apt-get install -y wine wine32 wine64"
  fi
  exit 0
fi

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "Error: Please run with sudo / as root to install packages and configure environment." >&2
  exit 1
fi

if ! command -v apt-get >/dev/null 2>&1; then
  echo "Error: apt-get not found. Install these manually: ${APT_BASE_PACKAGES[*]} (and umu-run or wine)." >&2
  exit 1
fi

echo "[*] Installing headless X11, OCR, VNC, and video recording packages..."
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y "${APT_BASE_PACKAGES[@]}"

for opt_pkg in "${APT_OPTIONAL_PACKAGES[@]}"; do
  apt-get install -y "$opt_pkg" 2>/dev/null || echo "[*] Optional package '$opt_pkg' skipped (not available)."
done

install_umu_run() {
  local existing=""
  existing="$(command -v umu-run 2>/dev/null || true)"
  if [[ -z "$existing" && -x "/usr/local/bin/umu-run" ]]; then
    existing="/usr/local/bin/umu-run"
  elif [[ -z "$existing" && -x "${RUN_AS_HOME}/.local/bin/umu-run" ]]; then
    existing="${RUN_AS_HOME}/.local/bin/umu-run"
  fi
  if [[ -n "$existing" ]]; then
    echo "[+] umu-run already installed at: ${existing}"
    return 0
  fi

  echo "[*] Installing umu-run (Open-Wine-Components/umu-launcher)..."
  local tmp_dir api_json dl_url archive_path
  tmp_dir="$(mktemp -d)"
  trap 'rm -rf "$tmp_dir"' RETURN

  api_json="$(curl -fsSL "https://api.github.com/repos/Open-Wine-Components/umu-launcher/releases/latest")"
  dl_url="$("$PYTHON_BIN" -c '
import json, sys
data = json.load(sys.stdin)
for asset in data.get("assets", []):
    name = str(asset.get("name", ""))
    if "zipapp" in name and name.endswith(".tar"):
        print(asset.get("browser_download_url", ""))
        break
' <<<"$api_json")"

  if [[ -z "$dl_url" ]]; then
    echo "Error: Could not find umu-launcher zipapp release asset on GitHub." >&2
    echo "       You can re-run with '--runtime wine' or install umu-run manually to /usr/local/bin/umu-run." >&2
    return 1
  fi

  archive_path="${tmp_dir}/umu-zipapp.tar"
  curl -fL --retry 3 -o "$archive_path" "$dl_url"
  tar -xf "$archive_path" -C "$tmp_dir"
  local extracted
  extracted="$(find "$tmp_dir" -type f -name 'umu-run' | head -n 1 || true)"
  if [[ -z "$extracted" ]]; then
    echo "Error: Extracted umu archive did not contain 'umu-run'." >&2
    return 1
  fi
  install -m 0755 "$extracted" /usr/local/bin/umu-run
  echo "[+] Installed /usr/local/bin/umu-run"
}

if [[ "$RUNTIME" == "umu" ]]; then
  install_umu_run
else
  echo "[*] Installing system Wine packages (with i386 multiarch)..."
  dpkg --add-architecture i386 || true
  apt-get update
  apt-get install -y wine || true
  apt-get install -y wine32 wine64 2>/dev/null || true
fi

echo "[*] Preparing Wine prefix and recording directories for '${RUN_AS_USER}'..."
mkdir -p "$PREFIX_DIR" "${SCRIPT_DIR}/recordings"
if [[ "$RUN_AS_USER" != "root" ]]; then
  chown -R "${RUN_AS_USER}:${RUN_AS_USER}" "$PREFIX_DIR" "${SCRIPT_DIR}/recordings"
fi
chmod +x "${SCRIPT_DIR}/fco_update_wine.py" "${SCRIPT_DIR}/fco_host_session.py" "${SCRIPT_DIR}/update-fco-wine.sh"

ENV_PATH="${REPO_DIR}/.env"
if [[ "$ENABLE_BACKEND" == "true" ]]; then
  "$PYTHON_BIN" - "$ENV_PATH" "$RUN_AS_USER" "$RUNTIME" "$PREFIX_DIR" "$PROTON_DIR" "$REPO_DIR" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[6])
import nas_common as nc

env_path = Path(sys.argv[1])
run_as = sys.argv[2]
runtime = sys.argv[3]
prefix_dir = sys.argv[4]
proton_dir = sys.argv[5]

updates = {
    "FCO_BACKEND": "wine",
    "FCO_WINE_RUNTIME": runtime,
    "FCO_WINE_PREFIX": prefix_dir,
}
if proton_dir:
    updates["FCO_PROTON_DIR"] = proton_dir

nc.upsert_env_file(env_path, updates, owner_user=run_as)
print(f"[+] Updated {env_path}: FCO_BACKEND=wine, FCO_WINE_RUNTIME={runtime}")
PY

  if [[ -f "/etc/systemd/system/nas-game-updater-vm.service" && -x "${REPO_DIR}/install_schedule.sh" ]]; then
    echo "[*] Updating nas-game-updater-vm.service resource limits for Wine..."
    bash "${REPO_DIR}/install_schedule.sh" --targets vm >/dev/null
  fi
fi

echo ""
echo "[+] FC Online Wine setup complete!"
echo "Next steps:"
echo "  Option A (From-scratch interactive login & game setup over VNC / browser noVNC):"
echo "    sudo ${SCRIPT_DIR}/update-fco-wine.sh --setup"
echo "    (or pass --installer /path/to/GarenaInstaller.exe)"
echo "  Option B (Import from an existing Windows PC where master is mounted on E:):"
echo "    1. On Windows PC: .\\client\\setup-windows-client.ps1 -ExportGarena"
echo "    2. On NAS:        sudo ${SCRIPT_DIR}/update-fco-wine.sh --import"
echo "  Verify automated check:"
echo "    sudo ${REPO_DIR}/update_all_games.py --only fco"
