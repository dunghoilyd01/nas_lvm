#!/usr/bin/env bash
# ==============================================================================
# FC Online (Wine / Headless X11) Wrapper (`update-fco-wine.sh`)
#
# Usage:
#   sudo ./fco/update-fco-wine.sh --setup                   # Interactive VNC/noVNC login & game setup
#   sudo ./fco/update-fco-wine.sh --setup --installer ~/Downloads/Garena.exe
#   sudo ./fco/update-fco-wine.sh --import                  # Import E:\_garena_pdata into Wine prefix
#   sudo ./fco/update-fco-wine.sh --export                  # Export Wine prefix metadata to E:\_garena_pdata
#   sudo ./fco/update-fco-wine.sh                           # Run an immediate Wine update (mounts & unmounts safely)
#   sudo ./fco/update-fco-wine.sh --dry-run                 # Safety preflight only
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
HOST_SESSION="${SCRIPT_DIR}/fco_host_session.py"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || echo /usr/bin/python3)}"

MODE="update"
PASS_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --setup)
      MODE="setup"
      shift
      ;;
    --import)
      MODE="import"
      shift
      ;;
    --export)
      MODE="export"
      shift
      ;;
    --update)
      MODE="update"
      shift
      ;;
    -h|--help)
      awk 'NR == 1 { next } /^#/ { print; next } { exit }' "$0"
      echo ""
      "$PYTHON_BIN" "$HOST_SESSION" --help
      exit 0
      ;;
    *)
      PASS_ARGS+=("$1")
      shift
      ;;
  esac
done

exec "$PYTHON_BIN" "$HOST_SESSION" --mode "$MODE" "${PASS_ARGS[@]}"
