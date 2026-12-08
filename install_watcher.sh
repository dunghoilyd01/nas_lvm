#!/usr/bin/env bash
# Install, preview, or remove the systemd service for the NAS iSCSI Clone Disconnect Watcher.
# Automatically refreshes an LVM thin clone (lv_game_pc1..3) shortly after its iSCSI client
# disconnects (e.g., when a PC restarts or shuts down).
#
# Usage:
#   sudo ./install_watcher.sh              # Install & enable nas-clone-watcher.service
#   sudo ./install_watcher.sh --no-enable  # Install unit file only (enable manually later)
#   ./install_watcher.sh --print           # Preview generated systemd unit file
#   sudo ./install_watcher.sh --remove     # Disable & remove nas-clone-watcher.service
#
# Manage anytime with systemd:
#   sudo systemctl enable --now nas-clone-watcher.service
#   sudo systemctl disable --now nas-clone-watcher.service
#   sudo systemctl status nas-clone-watcher.service
#   journalctl -u nas-clone-watcher.service -f
#
# Optional environment overrides:
#   RUN_AS_USER="nasuser"                # Non-root user passed to update_all_games.py
#   POLL_INTERVAL="2"                      # Seconds between iSCSI session checks
#   DEBOUNCE_SEC="5"                       # Seconds disconnected before refreshing clone
#   LOCK_RETRY_SEC="15"                    # Seconds between retries if updater lock is busy
#   EXTRA_ARGS=""                          # Extra flags passed to watch_clones.py

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WATCHER="${SCRIPT_DIR}/watch_clones.py"
ORCHESTRATOR="${SCRIPT_DIR}/update_all_games.py"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || echo /usr/bin/python3)}"
UNIT_NAME="nas-clone-watcher"
SERVICE_PATH="/etc/systemd/system/${UNIT_NAME}.service"

RUN_AS_USER="${RUN_AS_USER:-nasuser}"
POLL_INTERVAL="${POLL_INTERVAL:-2}"
DEBOUNCE_SEC="${DEBOUNCE_SEC:-5}"
LOCK_RETRY_SEC="${LOCK_RETRY_SEC:-15}"
EXTRA_ARGS="${EXTRA_ARGS:-}"

MODE="install"
ENABLE_NOW="true"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --print|-p)
      MODE="print"
      shift
      ;;
    --remove|-r)
      MODE="remove"
      shift
      ;;
    --no-enable)
      ENABLE_NOW="false"
      shift
      ;;
    -h|--help)
      sed -n '2,23p' "$0"
      exit 0
      ;;
    *)
      echo "Error: Unknown option '$1'. Run '$0 --help' for usage." >&2
      exit 1
      ;;
  esac
done

if [[ ! -f "$WATCHER" ]]; then
  echo "Error: Watcher script not found at ${WATCHER}" >&2
  exit 1
fi
if [[ ! -f "$ORCHESTRATOR" ]]; then
  echo "Error: Orchestrator not found at ${ORCHESTRATOR}" >&2
  exit 1
fi

EXTRA_SUFFIX=""
if [[ -n "$EXTRA_ARGS" ]]; then
  EXTRA_SUFFIX=" ${EXTRA_ARGS}"
fi

render_service() {
  cat <<EOF
[Unit]
Description=NAS iSCSI Clone Disconnect Watcher (Auto-Refresh LVM Thin Clones on Client Disconnect)
After=network-online.target local-fs.target rtslib-fb-targetctl.service target.service
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=${SCRIPT_DIR}
Environment="PYTHONDONTWRITEBYTECODE=1"
Environment="PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/games:/snap/bin"
ExecStart=${PYTHON_BIN} ${WATCHER} --run-as ${RUN_AS_USER} --poll-interval ${POLL_INTERVAL} --debounce ${DEBOUNCE_SEC} --lock-retry-interval ${LOCK_RETRY_SEC}${EXTRA_SUFFIX}
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
}

require_root() {
  if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    echo "Error: Please run this action with sudo / as root." >&2
    exit 1
  fi
}

if [[ "$MODE" == "print" ]]; then
  echo "# --- ${SERVICE_PATH} ---"
  render_service
  exit 0
fi

require_root

if [[ "$MODE" == "remove" ]]; then
  systemctl disable --now "${UNIT_NAME}.service" 2>/dev/null || true
  rm -f "$SERVICE_PATH"
  systemctl daemon-reload
  echo "[+] Removed ${UNIT_NAME}.service."
  exit 0
fi

chmod +x "$WATCHER" "$ORCHESTRATOR"
render_service > "$SERVICE_PATH"
chmod 0644 "$SERVICE_PATH"

systemctl daemon-reload

if [[ "$ENABLE_NOW" == "true" ]]; then
  systemctl enable --now "${UNIT_NAME}.service"
  echo "[+] Installed and enabled ${UNIT_NAME}.service (poll=${POLL_INTERVAL}s, debounce=${DEBOUNCE_SEC}s)."
  echo "[*] Check status:  systemctl status ${UNIT_NAME}.service"
  echo "[*] Follow logs:   journalctl -u ${UNIT_NAME}.service -f"
  echo "[*] Disable later: sudo systemctl disable --now ${UNIT_NAME}.service"
else
  echo "[+] Installed ${SERVICE_PATH} (disabled)."
  echo "[*] Enable when ready: sudo systemctl enable --now ${UNIT_NAME}.service"
fi
