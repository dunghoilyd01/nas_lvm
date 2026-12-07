#!/usr/bin/env bash
# Install, preview, or remove the automated schedule for NAS Game Auto-Updater.
# Runs every 2 hours from 04:00 to 09:00 local time (04:00, 06:00, 08:00).
#
# Usage:
#   sudo ./install_schedule.sh             # Install & enable systemd timer (recommended)
#   ./install_schedule.sh --print          # Preview systemd service & timer units
#   sudo ./install_schedule.sh --remove    # Disable & remove systemd units
#   sudo ./install_schedule.sh --cron      # Install root crontab entry instead of systemd
#   ./install_schedule.sh --cron --print   # Preview root crontab entry
#   sudo ./install_schedule.sh --cron --remove
#
# Optional environment overrides:
#   RUN_AS_USER="nasuser"                # Non-root user for HoYo, SteamCMD, and Incus
#   ON_CALENDAR="*-*-* 04,06,08:00:00"     # systemd OnCalendar schedule (local time)
#   CRON_SCHEDULE="0 4,6,8 * * *"          # cron schedule (local time)
#   EXTRA_ARGS=""                          # Extra flags passed to update_all_games.py

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ORCHESTRATOR="${SCRIPT_DIR}/update_all_games.py"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || echo /usr/bin/python3)}"
UNIT_NAME="nas-game-updater"
SERVICE_PATH="/etc/systemd/system/${UNIT_NAME}.service"
TIMER_PATH="/etc/systemd/system/${UNIT_NAME}.timer"

RUN_AS_USER="${RUN_AS_USER:-nasuser}"
ON_CALENDAR="${ON_CALENDAR:-*-*-* 04,06,08:00:00}"
CRON_SCHEDULE="${CRON_SCHEDULE:-0 4,6,8 * * *}"
EXTRA_ARGS="${EXTRA_ARGS:-}"

BEGIN_MARK="# BEGIN nas-game-updater"
END_MARK="# END nas-game-updater"

MODE="install"
BACKEND="systemd"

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
    --cron)
      BACKEND="cron"
      shift
      ;;
    --systemd)
      BACKEND="systemd"
      shift
      ;;
    -h|--help)
      sed -n '2,18p' "$0"
      exit 0
      ;;
    *)
      echo "Error: Unknown option '$1'. Run '$0 --help' for usage." >&2
      exit 1
      ;;
  esac
done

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
Description=NAS Game Auto-Updater (HoYoPlay + SteamLibrary + FC Online + LVM/iSCSI Clones)
After=network-online.target local-fs.target
Wants=network-online.target

[Service]
Type=oneshot
User=root
WorkingDirectory=${SCRIPT_DIR}
Environment="PYTHONDONTWRITEBYTECODE=1"
Environment="PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/games:/snap/bin"
ExecStart=${PYTHON_BIN} ${ORCHESTRATOR} --run-as ${RUN_AS_USER}${EXTRA_SUFFIX}
TimeoutStartSec=0
StandardOutput=journal
StandardError=journal
EOF
}

render_timer() {
  cat <<EOF
[Unit]
Description=Run NAS Game Auto-Updater every 2 hours from 04:00 to 09:00 local time

[Timer]
OnCalendar=${ON_CALENDAR}
Persistent=false
AccuracySec=1min

[Install]
WantedBy=timers.target
EOF
}

cron_quote() {
  local s="$1"
  s="${s//\'/\'\\\'\'}"
  s="${s//%/\\%}"
  printf "'%s'" "$s"
}

render_cron_block() {
  local q_py q_orch q_user extra_cron
  q_py="$(cron_quote "$PYTHON_BIN")"
  q_orch="$(cron_quote "$ORCHESTRATOR")"
  q_user="$(cron_quote "$RUN_AS_USER")"
  extra_cron="${EXTRA_SUFFIX//%/\\%}"
  cat <<EOF
${BEGIN_MARK}
# Update HoYo, Steam, FCO (tiny10) and refresh LVM/iSCSI clones every 2h from 04:00 to 09:00 local time
${CRON_SCHEDULE} PYTHONDONTWRITEBYTECODE=1 ${q_py} ${q_orch} --run-as ${q_user}${extra_cron}
${END_MARK}
EOF
}

strip_cron_block() {
  awk -v b="$BEGIN_MARK" -v e="$END_MARK" '
    $0 == b { skip=1; next }
    $0 == e { skip=0; next }
    !skip { print }
  '
}

trim_trailing_blanks() {
  awk '
    { lines[NR] = $0 }
    END {
      n = NR
      while (n > 0 && lines[n] ~ /^[[:space:]]*$/) n--
      for (i = 1; i <= n; i++) print lines[i]
    }
  '
}

require_root() {
  if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    echo "Error: Please run this action with sudo / as root." >&2
    exit 1
  fi
}

if [[ "$MODE" == "print" ]]; then
  if [[ "$BACKEND" == "systemd" ]]; then
    echo "# --- ${SERVICE_PATH} ---"
    render_service
    echo ""
    echo "# --- ${TIMER_PATH} ---"
    render_timer
  else
    render_cron_block
  fi
  exit 0
fi

require_root

if [[ "$BACKEND" == "systemd" ]]; then
  if [[ "$MODE" == "remove" ]]; then
    systemctl disable --now "${UNIT_NAME}.timer" 2>/dev/null || true
    rm -f "$SERVICE_PATH" "$TIMER_PATH"
    systemctl daemon-reload
    echo "[+] Removed ${UNIT_NAME}.service and ${UNIT_NAME}.timer."
    exit 0
  fi

  chmod +x "$ORCHESTRATOR"
  render_service > "$SERVICE_PATH"
  render_timer > "$TIMER_PATH"
  chmod 0644 "$SERVICE_PATH" "$TIMER_PATH"

  systemctl daemon-reload
  systemctl enable --now "${UNIT_NAME}.timer"

  echo "[+] Installed and enabled ${UNIT_NAME}.timer (${ON_CALENDAR} local time)."
  echo "[*] Verify NAS timezone with: timedatectl"
  echo "[*] Next scheduled runs:"
  systemctl list-timers "${UNIT_NAME}.timer" --no-pager || true
  exit 0
fi

# Cron backend (root crontab)
if ! command -v crontab >/dev/null 2>&1; then
  echo "Error: 'crontab' command not found on this host." >&2
  exit 1
fi

if [[ "$MODE" == "remove" ]]; then
  CURRENT="$(crontab -l 2>/dev/null || true)"
  UPDATED="$(printf '%s\n' "$CURRENT" | strip_cron_block | trim_trailing_blanks)"
  if [[ -z "${UPDATED//[[:space:]]/}" ]]; then
    crontab -r 2>/dev/null || true
  else
    printf '%s\n' "$UPDATED" | crontab -
  fi
  echo "[+] Removed ${UNIT_NAME} entry from root crontab."
  exit 0
fi

chmod +x "$ORCHESTRATOR"
BLOCK="$(render_cron_block)"
CURRENT="$(crontab -l 2>/dev/null || true)"
CLEANED="$(printf '%s\n' "$CURRENT" | strip_cron_block | trim_trailing_blanks)"
if [[ -n "${CLEANED//[[:space:]]/}" ]]; then
  printf '%s\n\n%s\n' "$CLEANED" "$BLOCK" | crontab -
else
  printf '%s\n' "$BLOCK" | crontab -
fi
echo "[+] Installed ${UNIT_NAME} entry into root crontab (${CRON_SCHEDULE} local time)."
printf '%s\n' "$BLOCK"
