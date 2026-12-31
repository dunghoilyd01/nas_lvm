#!/usr/bin/env bash
# ==============================================================================
# System Dependencies Installer for Wine / Proton (`install_wine_deps.sh`)
#
# Installs OS packages (Xvfb, openbox, xdotool, x11vnc, ffmpeg, tesseract-ocr,
# rsync, Pillow, optional noVNC/websockify) and either `umu-run` (default) or
# system `wine` packages. Requires root (`sudo`).
#
# Afterward, run `./wine/setup_wine.sh` as your normal non-root user to create
# the Wine prefix and enable `FCO_BACKEND=wine` in `.env`.
#
# Usage:
#   sudo ./wine/install_wine_deps.sh                  # Install deps + umu-run
#   sudo ./wine/install_wine_deps.sh --runtime wine   # Install deps + system Wine (i386)
#   ./wine/install_wine_deps.sh --check               # Check installed system dependencies
#   ./wine/install_wine_deps.sh --print               # Preview apt / install commands
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
COMMON="${REPO_DIR}/nas_common.py"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || echo /usr/bin/python3)}"

RUNTIME="${FCO_WINE_RUNTIME:-umu}"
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

check_deps() {
  echo "FC Online Wine System Dependencies Check (runtime=${RUNTIME}):"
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
}

if [[ "$MODE" == "check" ]]; then
  check_deps
  exit 0
fi

if [[ "$MODE" == "print" ]]; then
  echo "# Mode: install system dependencies (${RUNTIME})"
  echo "apt-get update"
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
  echo "Error: Please run with sudo / as root to install system packages." >&2
  exit 1
fi

if ! command -v apt-get >/dev/null 2>&1; then
  echo "Error: apt-get not found. Install these manually: ${APT_BASE_PACKAGES[*]} (and umu-run or wine)." >&2
  exit 1
fi

RUN_AS_USER="$("$PYTHON_BIN" "$COMMON" --default-run-as 2>/dev/null || true)"
RUN_AS_HOME=""
if [[ -n "$RUN_AS_USER" ]]; then
  RUN_AS_HOME="$(getent passwd "$RUN_AS_USER" | cut -d: -f6 || true)"
fi

echo "[*] Installing headless X11, OCR, VNC, and video recording packages..."
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y "${APT_BASE_PACKAGES[@]}"

for opt_pkg in "${APT_OPTIONAL_PACKAGES[@]}"; do
  apt-get install -y "$opt_pkg" 2>/dev/null || echo "[*] Optional package '$opt_pkg' skipped (not available)."
done

CLEANUP_TMP_DIR=""
trap '[[ -n "${CLEANUP_TMP_DIR:-}" ]] && rm -rf "$CLEANUP_TMP_DIR"' EXIT

install_umu_run() {
  local existing=""
  existing="$(command -v umu-run 2>/dev/null || true)"
  if [[ -z "$existing" && -x "/usr/local/bin/umu-run" ]]; then
    existing="/usr/local/bin/umu-run"
  elif [[ -z "$existing" && -n "$RUN_AS_HOME" && -x "${RUN_AS_HOME}/.local/bin/umu-run" ]]; then
    existing="${RUN_AS_HOME}/.local/bin/umu-run"
  fi
  if [[ -n "$existing" ]]; then
    echo "[+] umu-run already installed at: ${existing}"
    return 0
  fi

  echo "[*] Installing umu-run (Open-Wine-Components/umu-launcher)..."
  local tmp_dir api_json dl_url archive_path
  tmp_dir="$(mktemp -d)"
  CLEANUP_TMP_DIR="$tmp_dir"

  api_json="$(curl -fsSL --connect-timeout 10 --max-time 120 "https://api.github.com/repos/Open-Wine-Components/umu-launcher/releases/latest")"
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
    rm -rf "$tmp_dir"
    CLEANUP_TMP_DIR=""
    return 1
  fi

  archive_path="${tmp_dir}/umu-zipapp.tar"
  curl -fL --retry 3 --connect-timeout 10 --max-time 600 -o "$archive_path" "$dl_url"
  tar -xf "$archive_path" -C "$tmp_dir"
  local extracted
  extracted="$(find "$tmp_dir" -type f -name 'umu-run' | head -n 1 || true)"
  if [[ -z "$extracted" ]]; then
    echo "Error: Extracted umu archive did not contain 'umu-run'." >&2
    rm -rf "$tmp_dir"
    CLEANUP_TMP_DIR=""
    return 1
  fi
  install -m 0755 "$extracted" /usr/local/bin/umu-run
  rm -rf "$tmp_dir"
  CLEANUP_TMP_DIR=""
  echo "[+] Installed /usr/local/bin/umu-run"
}

if [[ "$RUNTIME" == "umu" ]]; then
  install_umu_run
else
  echo "[*] Installing system Wine packages (with i386 multiarch)..."
  dpkg --add-architecture i386 || true
  apt-get update
  if ! apt-get install -y wine; then
    apt-get install -y wine32 wine64 || true
  fi
  if ! command -v wine >/dev/null 2>&1 && ! command -v wine64 >/dev/null 2>&1; then
    echo "Error: Failed to install system Wine ('wine' / 'wine64' not found in PATH)." >&2
    exit 1
  fi
fi

echo ""
echo "[+] System dependencies installed!"
echo "Next step (run as your normal non-root user, WITHOUT sudo):"
echo "  ${SCRIPT_DIR}/setup_wine.sh --runtime ${RUNTIME}"
