#!/usr/bin/env bash
# ==============================================================================
# User-Space Wine Prefix & `.env` Setup (`setup_wine.sh`)
#
# Runs as your normal non-root user (NO sudo required). Verifies system
# dependencies installed by `sudo ./wine/install_wine_deps.sh`, creates your
# persistent Wine prefix & recordings directory, and configures `FCO_BACKEND=wine`
# in `.env`.
#
# Usage:
#   ./wine/setup_wine.sh                       # Set up Wine prefix + enable FCO_BACKEND=wine
#   ./wine/setup_wine.sh --runtime wine        # Configure system Wine instead of umu-run
#   ./wine/setup_wine.sh --prefix ~/fco-wine   # Custom Wine prefix path
#   ./wine/setup_wine.sh --no-enable           # Prepare prefix without changing FCO_BACKEND
#   ./wine/setup_wine.sh --check               # Check dependencies & Wine prefix readiness
#   ./wine/setup_wine.sh --print               # Preview actions without modifying files
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
COMMON="${REPO_DIR}/nas_common.py"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || echo /usr/bin/python3)}"
SYSTEMD_VM_SERVICE="${SYSTEMD_VM_SERVICE:-/etc/systemd/system/nas-game-updater-vm.service}"

RUNTIME="${FCO_WINE_RUNTIME:-umu}"
PREFIX_DIR="${FCO_WINE_PREFIX:-}"
PROTON_DIR="${FCO_PROTON_DIR:-}"
ENABLE_BACKEND="true"
MODE="setup"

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

if [[ -z "$PREFIX_DIR" ]]; then
  PREFIX_DIR="$("$PYTHON_BIN" "$COMMON" --get-env FCO_WINE_PREFIX 2>/dev/null || true)"
fi
if [[ -z "$PREFIX_DIR" ]]; then
  PREFIX_DIR="${HOME}/.local/share/nas-game-updater/fco-wine"
fi

find_umu() {
  local cand
  cand="$(command -v umu-run 2>/dev/null || true)"
  if [[ -n "$cand" ]]; then
    printf '%s\n' "$cand"
    return 0
  fi
  for cand in /usr/local/bin/umu-run /usr/bin/umu-run "${HOME}/.local/bin/umu-run"; do
    if [[ -x "$cand" ]]; then
      printf '%s\n' "$cand"
      return 0
    fi
  done
  return 1
}

find_wine() {
  command -v wine 2>/dev/null || command -v wine64 2>/dev/null || return 1
}

check_status() {
  echo "FC Online Wine User Setup Check:"
  echo "  User:          $(id -un) (home: ${HOME})"
  echo "  Runtime pref:  ${RUNTIME}"
  echo "  Prefix dir:    ${PREFIX_DIR}"
  local cmd
  for cmd in Xvfb openbox xdotool x11vnc ffmpeg tesseract rsync websockify; do
    if command -v "$cmd" >/dev/null 2>&1; then
      echo "  [OK]   $cmd -> $(command -v "$cmd")"
    else
      echo "  [MISS] $cmd"
    fi
  done
  local umu_path="" wine_path=""
  umu_path="$(find_umu || true)"
  wine_path="$(find_wine || true)"
  if [[ -n "$umu_path" ]]; then
    echo "  [OK]   umu-run -> ${umu_path}"
  else
    echo "  [MISS] umu-run"
  fi
  if [[ -n "$wine_path" ]]; then
    echo "  [OK]   wine -> ${wine_path}"
  else
    echo "  [MISS] wine"
  fi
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
  echo "# Mode: user setup (${RUNTIME})"
  echo "# User: $(id -un)"
  echo "# Prefix: ${PREFIX_DIR}"
  echo "# Recordings: ${SCRIPT_DIR}/recordings"
  echo "# Enable FCO_BACKEND=wine in ${REPO_DIR}/.env: ${ENABLE_BACKEND}"
  exit 0
fi

if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
  echo "Error: Run setup_wine.sh as your normal non-root user (not sudo/root)." >&2
  echo "       To install system packages first, run: sudo ${SCRIPT_DIR}/install_wine_deps.sh --runtime ${RUNTIME}" >&2
  exit 1
fi

MISSING_DEPS=()
for cmd in Xvfb openbox xdotool x11vnc ffmpeg tesseract rsync; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    MISSING_DEPS+=("$cmd")
  fi
done
if ! "$PYTHON_BIN" -c "import PIL" >/dev/null 2>&1; then
  MISSING_DEPS+=("python3-pil")
fi
if [[ "$RUNTIME" == "umu" ]]; then
  if ! find_umu >/dev/null 2>&1; then
    MISSING_DEPS+=("umu-run")
  fi
else
  if ! find_wine >/dev/null 2>&1; then
    MISSING_DEPS+=("wine")
  fi
fi

if [[ ${#MISSING_DEPS[@]} -gt 0 ]]; then
  echo "Error: Missing required system dependencies: ${MISSING_DEPS[*]}" >&2
  echo "       Install them first as root with:" >&2
  echo "         sudo ${SCRIPT_DIR}/install_wine_deps.sh --runtime ${RUNTIME}" >&2
  exit 1
fi

echo "[*] Creating Wine prefix and recording directories as '$(id -un)'..."
mkdir -p "$PREFIX_DIR" "${SCRIPT_DIR}/recordings"
for f in "${SCRIPT_DIR}/fco_update_wine.py" "${SCRIPT_DIR}/wine_host_session.py" "${SCRIPT_DIR}/update-wine.sh"; do
  if [[ -w "$f" && ! -x "$f" ]]; then
    chmod +x "$f"
  fi
done

ENV_PATH="${NAS_ENV_FILE:-${REPO_DIR}/.env}"
if [[ "$ENABLE_BACKEND" == "true" ]]; then
  CURRENT_USER="$(id -un)"
  "$PYTHON_BIN" - "$ENV_PATH" "$CURRENT_USER" "$RUNTIME" "$PREFIX_DIR" "$PROTON_DIR" "$REPO_DIR" <<'PY'
import sys
sys.path.insert(0, sys.argv[6])
import nas_common as nc

env_path = nc.Path(sys.argv[1])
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
fi

if [[ -f "$SYSTEMD_VM_SERVICE" ]] && ! grep -q "MemoryMax=2560M" "$SYSTEMD_VM_SERVICE" 2>/dev/null; then
  echo ""
  echo "[!] Note: ${SYSTEMD_VM_SERVICE} is installed with VM memory limits."
  echo "    Refresh it for Wine by running: sudo ${REPO_DIR}/install_schedule.sh --targets vm"
fi

echo ""
echo "[+] FC Online Wine user setup complete!"
echo "Next steps:"
echo "  Option A (From-scratch interactive login & game setup over VNC / browser noVNC):"
echo "    sudo ${SCRIPT_DIR}/update-wine.sh --setup"
echo "    (or pass --installer /path/to/GarenaInstaller.exe)"
echo "  Option B (Import from an existing Windows PC where master is mounted on E:):"
echo "    1. On Windows PC: .\\wine\\export-garena-windows.ps1 -IncludeGarenaApp"
echo "    2. On NAS:        sudo ${SCRIPT_DIR}/update-wine.sh --import"
echo "  Verify automated check:"
echo "    sudo ${REPO_DIR}/update_all_games.py --only fco"
