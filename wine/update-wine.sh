#!/usr/bin/env bash
# ==============================================================================
# Wine / Headless X11 Host Wrapper (`update-wine.sh`)
#
# Usage:
#   sudo ./wine/update-wine.sh --setup                   # Interactive VNC/noVNC login & game setup
#   sudo ./wine/update-wine.sh --setup --installer ~/Downloads/Garena.exe
#   sudo ./wine/update-wine.sh --import                  # Import E:\_garena_pdata into Wine prefix
#   sudo ./wine/update-wine.sh --export                  # Export Wine prefix metadata to E:\_garena_pdata
#   sudo ./wine/update-wine.sh                           # Run an immediate Wine update (mounts & unmounts safely)
#   sudo ./wine/update-wine.sh --dry-run                 # Safety preflight only
# ==============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
HOST_SESSION="${SCRIPT_DIR}/wine_host_session.py"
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
