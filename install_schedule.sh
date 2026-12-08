#!/usr/bin/env bash
# Install, preview, or remove the automated schedule for NAS Game Auto-Updater.
# Runs every 2 hours from 04:00 to 09:00 local time (04:00, 06:00, 08:00).
#
# Usage:
#   sudo ./install_schedule.sh                              # Install & enable systemd timer (recommended)
#   sudo ./install_schedule.sh --disable-clone-refresh      # Install with AUTO_REFRESH_CLONES=false
#   sudo ./install_schedule.sh --enable-clone-refresh       # Install/update with AUTO_REFRESH_CLONES=true
#   sudo ./install_schedule.sh --auto-refresh-clones false  # Install/update with explicit true|false
#   sudo ./install_schedule.sh --config-only --disable-clone-refresh
#                                                           # Create/update only /etc/default/nas-game-updater
#   ./install_schedule.sh --print                           # Preview config, service, & timer units
#   sudo ./install_schedule.sh --remove                     # Disable & remove systemd units
#   sudo ./install_schedule.sh --cron                       # Install root crontab entry instead of systemd
#   ./install_schedule.sh --cron --print                    # Preview root crontab entry
#   sudo ./install_schedule.sh --cron --remove
#
# Optional environment overrides:
#   RUN_AS_USER="nasuser"                # Non-root user for HoYo, SteamCMD, and Incus
#   ON_CALENDAR="*-*-* 04,06,08:00:00"     # systemd OnCalendar schedule (local time)
#   CRON_SCHEDULE="0 4,6,8 * * *"          # cron schedule (local time)
#   AUTO_REFRESH_CLONES="true"             # Enable/disable Phase 3 clone refresh in config/cron
#   CONFIG_PATH="/etc/default/nas-game-updater"  # Systemd EnvironmentFile path
#   EXTRA_ARGS=""                          # Extra flags passed to update_all_games.py

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ORCHESTRATOR="${SCRIPT_DIR}/update_all_games.py"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || echo /usr/bin/python3)}"
UNIT_NAME="nas-game-updater"
SERVICE_PATH="/etc/systemd/system/${UNIT_NAME}.service"
TIMER_PATH="/etc/systemd/system/${UNIT_NAME}.timer"
CONFIG_PATH="${CONFIG_PATH:-/etc/default/${UNIT_NAME}}"

RUN_AS_USER="${RUN_AS_USER:-nasuser}"
ON_CALENDAR="${ON_CALENDAR:-*-*-* 04,06,08:00:00}"
CRON_SCHEDULE="${CRON_SCHEDULE:-0 4,6,8 * * *}"
EXTRA_ARGS="${EXTRA_ARGS:-}"

normalize_bool() {
  local raw="$1"
  local label="${2:-value}"
  raw="${raw//$'\r'/}"
  raw="${raw#"${raw%%[![:space:]]*}"}"
  raw="${raw%"${raw##*[![:space:]]}"}"
  local lower
  lower="$(printf '%s' "$raw" | tr '[:upper:]' '[:lower:]')"
  case "$lower" in
    1|true|yes|on|enable|enabled)
      printf 'true\n'
      ;;
    0|false|no|off|disable|disabled)
      printf 'false\n'
      ;;
    *)
      echo "Error: Invalid boolean for ${label}: '${raw}' (expected true/false, yes/no, on/off, or 1/0)." >&2
      return 1
      ;;
  esac
}

AUTO_REFRESH_EXPLICIT="false"
if [[ -n "${AUTO_REFRESH_CLONES:-}" ]]; then
  AUTO_REFRESH_CLONES="$(normalize_bool "$AUTO_REFRESH_CLONES" "AUTO_REFRESH_CLONES")"
  AUTO_REFRESH_EXPLICIT="true"
else
  AUTO_REFRESH_CLONES="true"
fi

BEGIN_MARK="# BEGIN nas-game-updater"
END_MARK="# END nas-game-updater"

MODE=""
BACKEND="systemd"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --print|-p)
      if [[ -n "$MODE" && "$MODE" != "print" ]]; then
        echo "Error: Cannot combine '$1' with '--${MODE}'." >&2
        exit 1
      fi
      MODE="print"
      shift
      ;;
    --remove|-r)
      if [[ -n "$MODE" && "$MODE" != "remove" ]]; then
        echo "Error: Cannot combine '$1' with '--${MODE}'." >&2
        exit 1
      fi
      MODE="remove"
      shift
      ;;
    --config-only)
      if [[ -n "$MODE" && "$MODE" != "config-only" ]]; then
        echo "Error: Cannot combine '$1' with '--${MODE}'." >&2
        exit 1
      fi
      MODE="config-only"
      shift
      ;;
    --enable-clone-refresh)
      AUTO_REFRESH_CLONES="true"
      AUTO_REFRESH_EXPLICIT="true"
      shift
      ;;
    --disable-clone-refresh)
      AUTO_REFRESH_CLONES="false"
      AUTO_REFRESH_EXPLICIT="true"
      shift
      ;;
    --auto-refresh-clones)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires a boolean argument (true/false)." >&2
        exit 1
      fi
      AUTO_REFRESH_CLONES="$(normalize_bool "$2" "--auto-refresh-clones")"
      AUTO_REFRESH_EXPLICIT="true"
      shift 2
      ;;
    --auto-refresh-clones=*)
      AUTO_REFRESH_CLONES="$(normalize_bool "${1#*=}" "--auto-refresh-clones")"
      AUTO_REFRESH_EXPLICIT="true"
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
      awk 'NR == 1 { next } /^#/ { print; next } { exit }' "$0"
      exit 0
      ;;
    *)
      echo "Error: Unknown option '$1'. Run '$0 --help' for usage." >&2
      exit 1
      ;;
  esac
done

MODE="${MODE:-install}"

if [[ "$MODE" == "config-only" && "$BACKEND" == "cron" ]]; then
  echo "Error: --config-only cannot be combined with --cron (cron does not use ${CONFIG_PATH})." >&2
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

render_config() {
  cat <<EOF
# Configuration for ${UNIT_NAME}.service
# Loaded automatically via EnvironmentFile=-${CONFIG_PATH}.
# Changes take effect on the next scheduled or manual service run (no daemon-reload required).

# Set to true to automatically refresh idle LVM/iSCSI thin clones after updates,
# or false to skip Phase 3 clone refresh (e.g., when nas-clone-watcher handles them).
AUTO_REFRESH_CLONES=${AUTO_REFRESH_CLONES}
EOF
}

read_config_auto_refresh() {
  local file="$1"
  awk '
    /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
    {
      line = $0
      sub(/\r$/, "", line)
      if (line ~ /^[[:space:]]*(export[[:space:]]+)?AUTO_REFRESH_CLONES[[:space:]]*=/) {
        sub(/^[[:space:]]*(export[[:space:]]+)?AUTO_REFRESH_CLONES[[:space:]]*=[[:space:]]*/, "", line)
        sub(/[[:space:]]+$/, "", line)
        if ((line ~ /^".*"$/) || (line ~ /^\047.*\047$/)) {
          line = substr(line, 2, length(line) - 2)
        }
        val = line
        found = 1
      }
    }
    END {
      if (found) print val
    }
  ' "$file"
}

sync_config_file() {
  local cfg_dir tmp_cfg existing_val
  cfg_dir="$(dirname "$CONFIG_PATH")"

  if [[ ! -f "$CONFIG_PATH" ]]; then
    mkdir -p "$cfg_dir"
    tmp_cfg="$(mktemp "${cfg_dir}/.${UNIT_NAME}.XXXXXX")"
    if ! render_config > "$tmp_cfg"; then
      rm -f "$tmp_cfg"
      echo "Error: Failed to write ${CONFIG_PATH}" >&2
      exit 1
    fi
    chmod 0644 "$tmp_cfg"
    mv -f "$tmp_cfg" "$CONFIG_PATH"
    echo "[+] Created ${CONFIG_PATH} (AUTO_REFRESH_CLONES=${AUTO_REFRESH_CLONES})."
    return 0
  fi

  if [[ "$AUTO_REFRESH_EXPLICIT" == "true" ]]; then
    tmp_cfg="$(mktemp "${cfg_dir}/.${UNIT_NAME}.XXXXXX")"
    if ! awk -v new_val="$AUTO_REFRESH_CLONES" '
      BEGIN { updated = 0 }
      {
        line = $0
        sub(/\r$/, "", line)
        if (line ~ /^[[:space:]]*(export[[:space:]]+)?AUTO_REFRESH_CLONES[[:space:]]*=/) {
          if (!updated) {
            print "AUTO_REFRESH_CLONES=" new_val
            updated = 1
          }
          next
        }
        print line
      }
      END {
        if (!updated) {
          print "AUTO_REFRESH_CLONES=" new_val
        }
      }
    ' "$CONFIG_PATH" > "$tmp_cfg"; then
      rm -f "$tmp_cfg"
      echo "Error: Failed to update ${CONFIG_PATH}" >&2
      exit 1
    fi
    chmod 0644 "$tmp_cfg"
    mv -f "$tmp_cfg" "$CONFIG_PATH"
    echo "[+] Updated ${CONFIG_PATH} (AUTO_REFRESH_CLONES=${AUTO_REFRESH_CLONES})."
    return 0
  fi

  existing_val="$(read_config_auto_refresh "$CONFIG_PATH" || true)"
  if [[ -n "$existing_val" ]]; then
    if ! normalize_bool "$existing_val" "$CONFIG_PATH" >/dev/null 2>&1; then
      echo "Warning: ${CONFIG_PATH} has invalid AUTO_REFRESH_CLONES='${existing_val}' (expected true/false)." >&2
    fi
    echo "[*] Kept existing ${CONFIG_PATH} (AUTO_REFRESH_CLONES=${existing_val})."
  else
    echo "[*] Kept existing ${CONFIG_PATH} (AUTO_REFRESH_CLONES unset; defaults to true)."
  fi
}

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
EnvironmentFile=-${CONFIG_PATH}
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
${CRON_SCHEDULE} PYTHONDONTWRITEBYTECODE=1 AUTO_REFRESH_CLONES=${AUTO_REFRESH_CLONES} ${q_py} ${q_orch} --run-as ${q_user}${extra_cron}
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

ensure_config_writable() {
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    return 0
  fi
  local check_dir
  check_dir="$(dirname "$CONFIG_PATH")"
  while [[ ! -e "$check_dir" && "$check_dir" != "/" ]]; do
    check_dir="$(dirname "$check_dir")"
  done
  if [[ ! -w "$check_dir" ]]; then
    echo "Error: Cannot write ${CONFIG_PATH} (${check_dir} is not writable). Run with sudo / as root." >&2
    exit 1
  fi
}

if [[ "$MODE" == "print" ]]; then
  if [[ "$BACKEND" == "systemd" ]]; then
    echo "# --- ${CONFIG_PATH} ---"
    render_config
    echo ""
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

if [[ "$MODE" == "config-only" ]]; then
  ensure_config_writable
  sync_config_file
  if [[ -f "$SERVICE_PATH" ]] && ! grep -q 'EnvironmentFile=' "$SERVICE_PATH" 2>/dev/null; then
    echo "Warning: ${SERVICE_PATH} does not reference EnvironmentFile=. Run 'sudo $0' once to update the systemd unit." >&2
  fi
  echo "[*] Changes take effect on the next scheduled or manual ${UNIT_NAME}.service run (no daemon-reload required)."
  exit 0
fi

require_root

if [[ "$BACKEND" == "systemd" ]]; then
  if [[ "$MODE" == "remove" ]]; then
    systemctl disable --now "${UNIT_NAME}.timer" 2>/dev/null || true
    rm -f "$SERVICE_PATH" "$TIMER_PATH"
    systemctl daemon-reload
    echo "[+] Removed ${UNIT_NAME}.service and ${UNIT_NAME}.timer."
    if [[ -f "$CONFIG_PATH" ]]; then
      echo "[*] Kept config file ${CONFIG_PATH} (remove manually if no longer needed)."
    fi
    exit 0
  fi

  chmod +x "$ORCHESTRATOR"
  sync_config_file
  render_service > "$SERVICE_PATH"
  render_timer > "$TIMER_PATH"
  chmod 0644 "$SERVICE_PATH" "$TIMER_PATH"

  systemctl daemon-reload
  systemctl enable --now "${UNIT_NAME}.timer"

  echo "[+] Installed and enabled ${UNIT_NAME}.timer (${ON_CALENDAR} local time)."
  echo "[*] Config file: ${CONFIG_PATH} (toggle anytime with: sudo $0 --disable-clone-refresh --config-only | --enable-clone-refresh --config-only)"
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
