#!/usr/bin/env bash
# Install, configure, preview, or remove the automated schedule for NAS Game Auto-Updater.
# Defaults to 04:00, 06:00, and 08:00 local time and can be customized at install time
# or anytime after installation.
#
# Usage:
#   sudo ./install_schedule.sh                              # Install & enable systemd timer (04:00,06:00,08:00)
#   sudo ./install_schedule.sh --times 03:00,06:30,09:00    # Install with custom update times (24h or AM/PM)
#   sudo ./install_schedule.sh --interactive                # Prompt for update times interactively at install
#   sudo ./install_schedule.sh --set-times 02:00,05:30      # Update schedule after install (updates config + timer & restarts)
#   sudo ./install_schedule.sh --update-schedule            # Apply UPDATE_TIMES from config file to systemd timer / cron
#   ./install_schedule.sh --show-schedule                   # Show active/configured update times and timer status
#   sudo ./install_schedule.sh --disable-clone-refresh      # Install with AUTO_REFRESH_CLONES=false
#   sudo ./install_schedule.sh --enable-clone-refresh       # Install/update with AUTO_REFRESH_CLONES=true
#   sudo ./install_schedule.sh --auto-refresh-clones false  # Install/update with explicit true|false
#   sudo ./install_schedule.sh --config-only --disable-clone-refresh
#                                                           # Create/update only /etc/default/nas-game-updater
#   ./install_schedule.sh --print                           # Preview config, service, & timer units
#   sudo ./install_schedule.sh --remove                     # Disable & remove systemd units
#   sudo ./install_schedule.sh --cron                       # Install root crontab entry instead of systemd
#   sudo ./install_schedule.sh --cron --set-times 03:00,07:00
#   ./install_schedule.sh --cron --print                    # Preview root crontab entry
#   sudo ./install_schedule.sh --cron --remove
#
# Optional environment overrides:
#   RUN_AS_USER=""                         # Non-root user (defaults to .env NAS_RUN_AS_USER / auto-detected)
#   UPDATE_TIMES="04:00,06:00,08:00"       # Comma-separated local update times (24h or AM/PM, e.g. "4AM,6:30AM,8AM")
#   ON_CALENDAR="*-*-* 04,06,08:00:00"     # Raw systemd OnCalendar override (used if UPDATE_TIMES/--times unset)
#   CRON_SCHEDULE="0 4,6,8 * * *"          # Raw cron schedule override (used if UPDATE_TIMES/--times unset)
#   AUTO_REFRESH_CLONES="true"             # Enable/disable post-update idle-clone refresh in config/cron
#   CONFIG_PATH="/etc/default/nas-game-updater"  # Systemd EnvironmentFile path
#   EXTRA_ARGS=""                          # Extra flags passed to update_all_games.py

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ORCHESTRATOR="${SCRIPT_DIR}/update_all_games.py"
COMMON="${SCRIPT_DIR}/nas_common.py"
SERVING="${SCRIPT_DIR}/clone_serving.py"
REFRESHER="${SCRIPT_DIR}/refresh_clones.py"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || echo /usr/bin/python3)}"
UNIT_NAME="nas-game-updater"
SERVICE_PATH="${SERVICE_PATH:-/etc/systemd/system/${UNIT_NAME}.service}"
TIMER_PATH="${TIMER_PATH:-/etc/systemd/system/${UNIT_NAME}.timer}"
CONFIG_PATH="${CONFIG_PATH:-/etc/default/${UNIT_NAME}}"

DEFAULT_UPDATE_TIMES="04:00,06:00,08:00"
if [[ -z "${RUN_AS_USER:-}" ]]; then
  RUN_AS_USER="$("$PYTHON_BIN" "$COMMON" --default-run-as)"
fi
EXTRA_ARGS="${EXTRA_ARGS:-}"

ENV_UPDATE_TIMES="${UPDATE_TIMES:-}"
ENV_ON_CALENDAR="${ON_CALENDAR:-}"
ENV_CRON_SCHEDULE="${CRON_SCHEDULE:-}"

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

normalize_times() {
  local raw="$1"
  "$PYTHON_BIN" "$COMMON" --normalize-times "$raw"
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
INTERACTIVE="false"
CLI_TIMES_SET="false"
UPDATE_TIMES_EXPLICIT="false"
UPDATE_TIMES="$DEFAULT_UPDATE_TIMES"

set_mode() {
  local next="$1"
  local flag="$2"
  if [[ -n "$MODE" && "$MODE" != "$next" ]]; then
    echo "Error: Cannot combine '${flag}' with '--${MODE}'." >&2
    exit 1
  fi
  MODE="$next"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --print|-p)
      set_mode "print" "$1"
      shift
      ;;
    --remove|-r)
      set_mode "remove" "$1"
      shift
      ;;
    --config-only)
      set_mode "config-only" "$1"
      shift
      ;;
    --update-schedule)
      set_mode "update-schedule" "$1"
      shift
      ;;
    --show-schedule)
      set_mode "show-schedule" "$1"
      shift
      ;;
    --times|-t|--schedule-times)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires a comma-separated list of times (e.g. 04:00,06:00,08:00)." >&2
        exit 1
      fi
      UPDATE_TIMES="$(normalize_times "$2")"
      CLI_TIMES_SET="true"
      UPDATE_TIMES_EXPLICIT="true"
      shift 2
      ;;
    --times=*|--schedule-times=*)
      UPDATE_TIMES="$(normalize_times "${1#*=}")"
      CLI_TIMES_SET="true"
      UPDATE_TIMES_EXPLICIT="true"
      shift
      ;;
    --set-times)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires a comma-separated list of times (e.g. 04:00,06:00,08:00)." >&2
        exit 1
      fi
      set_mode "update-schedule" "$1"
      UPDATE_TIMES="$(normalize_times "$2")"
      CLI_TIMES_SET="true"
      UPDATE_TIMES_EXPLICIT="true"
      shift 2
      ;;
    --set-times=*)
      set_mode "update-schedule" "${1%%=*}"
      UPDATE_TIMES="$(normalize_times "${1#*=}")"
      CLI_TIMES_SET="true"
      UPDATE_TIMES_EXPLICIT="true"
      shift
      ;;
    --interactive|-i)
      INTERACTIVE="true"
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

for required_script in "$ORCHESTRATOR" "$COMMON" "$SERVING" "$REFRESHER"; do
  if [[ ! -f "$required_script" ]]; then
    echo "Error: Required script not found at ${required_script}" >&2
    exit 1
  fi
done

if [[ "$MODE" == "config-only" && "$BACKEND" == "cron" ]]; then
  echo "Error: --config-only cannot be combined with --cron (cron does not use ${CONFIG_PATH})." >&2
  exit 1
fi

read_config_key() {
  local file="$1"
  local key="$2"
  "$PYTHON_BIN" - "$file" "$key" <<'PY'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
target = sys.argv[2]
pat = re.compile(r"^\s*(?:export\s+)?" + re.escape(target) + r"\s*=\s*(.*)$")
val = ""
found = False
for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        continue
    m = pat.match(line.rstrip("\r"))
    if m:
        raw = m.group(1).strip()
        if (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
            raw = raw[1:-1]
        val = raw
        found = True
if found:
    print(val)
PY
}

USE_RAW_ON_CALENDAR="false"
USE_RAW_CRON_SCHEDULE="false"
RAW_ON_CALENDAR=""
RAW_CRON_SCHEDULE=""
TIMES_SOURCE="default"

if [[ "$CLI_TIMES_SET" == "true" ]]; then
  TIMES_SOURCE="cli"
elif [[ -n "$ENV_UPDATE_TIMES" ]]; then
  UPDATE_TIMES="$(normalize_times "$ENV_UPDATE_TIMES")"
  UPDATE_TIMES_EXPLICIT="true"
  TIMES_SOURCE="env"
elif [[ "$BACKEND" == "systemd" && -n "$ENV_ON_CALENDAR" ]]; then
  USE_RAW_ON_CALENDAR="true"
  RAW_ON_CALENDAR="$ENV_ON_CALENDAR"
  TIMES_SOURCE="ON_CALENDAR"
elif [[ "$BACKEND" == "cron" && -n "$ENV_CRON_SCHEDULE" ]]; then
  USE_RAW_CRON_SCHEDULE="true"
  RAW_CRON_SCHEDULE="$ENV_CRON_SCHEDULE"
  TIMES_SOURCE="CRON_SCHEDULE"
elif [[ "$MODE" != "print" && "$MODE" != "remove" && -f "$CONFIG_PATH" ]]; then
  existing_times="$(read_config_key "$CONFIG_PATH" "UPDATE_TIMES" || true)"
  if [[ -n "$existing_times" ]]; then
    UPDATE_TIMES="$(normalize_times "$existing_times")"
    TIMES_SOURCE="$CONFIG_PATH"
  fi
fi

if [[ "$INTERACTIVE" == "true" ]]; then
  if [[ "$MODE" == "print" || "$MODE" == "remove" || "$MODE" == "show-schedule" ]]; then
    echo "Error: --interactive cannot be combined with '--${MODE}'." >&2
    exit 1
  fi
  echo "Configure daily local update times (24h like '04:00,06:00,08:00' or AM/PM like '4AM,6AM,8AM')."
  while true; do
    read -r -p "Update times [${UPDATE_TIMES}]: " user_times || true
    user_times="${user_times:-$UPDATE_TIMES}"
    if normalized_input="$(normalize_times "$user_times")"; then
      UPDATE_TIMES="$normalized_input"
      UPDATE_TIMES_EXPLICIT="true"
      USE_RAW_ON_CALENDAR="false"
      USE_RAW_CRON_SCHEDULE="false"
      TIMES_SOURCE="interactive"
      break
    fi
    echo "Please enter valid comma-separated times (e.g. 04:00,06:00,08:00 or 4AM,6:30AM,8AM)." >&2
  done
fi

EXTRA_SUFFIX=""
if [[ -n "$EXTRA_ARGS" ]]; then
  EXTRA_SUFFIX=" ${EXTRA_ARGS}"
fi

render_config() {
  cat <<EOF
# Configuration for ${UNIT_NAME}.service and ${UNIT_NAME}.timer
# Loaded automatically by ${UNIT_NAME}.service via EnvironmentFile=-${CONFIG_PATH}.
# To change AUTO_REFRESH_CLONES, edit and wait for next run (or use install_schedule.sh).
# To change UPDATE_TIMES after installation, run:
#   sudo ./install_schedule.sh --set-times 03:00,06:00,09:00
# or edit UPDATE_TIMES below and run:
#   sudo ./install_schedule.sh --update-schedule

# Comma-separated local update times (24-hour HH:MM)
UPDATE_TIMES=${UPDATE_TIMES}

# Set to true to automatically refresh IDLE LVM/iSCSI thin clones after updates
# (connected clones are skipped), or false to disable post-update clone refresh.
AUTO_REFRESH_CLONES=${AUTO_REFRESH_CLONES}
EOF
}

upsert_config_keys() {
  local file="$1"
  local tmp_cfg="$2"
  "$PYTHON_BIN" - "$file" "$tmp_cfg" \
    "UPDATE_TIMES:${UPDATE_TIMES_EXPLICIT}:${UPDATE_TIMES}" \
    "AUTO_REFRESH_CLONES:${AUTO_REFRESH_EXPLICIT}:${AUTO_REFRESH_CLONES}" <<'PY'
import re
import sys
from pathlib import Path

src_path = Path(sys.argv[1])
dst_path = Path(sys.argv[2])
updates = {}
for item in sys.argv[3:]:
    key, explicit, val = item.split(":", 2)
    if explicit == "true":
        updates[key] = val

lines = src_path.read_text(encoding="utf-8", errors="replace").splitlines()
if not updates:
    dst_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    sys.exit(0)

key_pattern = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
seen = set()
out_lines = []
for line in lines:
    clean = line.rstrip("\r")
    m = key_pattern.match(clean)
    if m and m.group(1) in updates:
        k = m.group(1)
        if k not in seen:
            out_lines.append(f"{k}={updates[k]}")
            seen.add(k)
        continue
    out_lines.append(clean)

for k, v in updates.items():
    if k not in seen:
        out_lines.append(f"{k}={v}")

dst_path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
PY
}

sync_config_file() {
  local cfg_dir tmp_cfg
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
    echo "[+] Created ${CONFIG_PATH} (UPDATE_TIMES=${UPDATE_TIMES}, AUTO_REFRESH_CLONES=${AUTO_REFRESH_CLONES})."
    return 0
  fi

  if [[ "$UPDATE_TIMES_EXPLICIT" == "true" || "$AUTO_REFRESH_EXPLICIT" == "true" ]]; then
    tmp_cfg="$(mktemp "${cfg_dir}/.${UNIT_NAME}.XXXXXX")"
    if ! upsert_config_keys "$CONFIG_PATH" "$tmp_cfg"; then
      rm -f "$tmp_cfg"
      echo "Error: Failed to update ${CONFIG_PATH}" >&2
      exit 1
    fi
    chmod 0644 "$tmp_cfg"
    mv -f "$tmp_cfg" "$CONFIG_PATH"
    local cur_times cur_refresh
    cur_times="$(read_config_key "$CONFIG_PATH" "UPDATE_TIMES" || true)"
    cur_refresh="$(read_config_key "$CONFIG_PATH" "AUTO_REFRESH_CLONES" || true)"
    echo "[+] Updated ${CONFIG_PATH} (UPDATE_TIMES=${cur_times:-$UPDATE_TIMES}, AUTO_REFRESH_CLONES=${cur_refresh:-$AUTO_REFRESH_CLONES})."
    return 0
  fi

  local existing_val existing_times
  existing_val="$(read_config_key "$CONFIG_PATH" "AUTO_REFRESH_CLONES" || true)"
  existing_times="$(read_config_key "$CONFIG_PATH" "UPDATE_TIMES" || true)"
  if [[ -n "$existing_val" ]]; then
    if ! normalize_bool "$existing_val" "$CONFIG_PATH" >/dev/null 2>&1; then
      echo "Warning: ${CONFIG_PATH} has invalid AUTO_REFRESH_CLONES='${existing_val}' (expected true/false)." >&2
    fi
    echo "[*] Kept existing ${CONFIG_PATH} (UPDATE_TIMES=${existing_times:-$UPDATE_TIMES}, AUTO_REFRESH_CLONES=${existing_val})."
  else
    echo "[*] Kept existing ${CONFIG_PATH} (UPDATE_TIMES=${existing_times:-$UPDATE_TIMES}, AUTO_REFRESH_CLONES unset; defaults to true)."
  fi
}

render_service() {
  cat <<EOF
[Unit]
Description=NAS Game Auto-Updater (HoYoPlay + SteamLibrary + FC Online)
After=network-online.target local-fs.target
Wants=network-online.target

[Service]
Type=oneshot
User=root
WorkingDirectory=${SCRIPT_DIR}
Environment="PYTHONDONTWRITEBYTECODE=1"
Environment="PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/games:/snap/bin"
EnvironmentFile=-${SCRIPT_DIR}/.env
EnvironmentFile=-${CONFIG_PATH}
ExecStart=${PYTHON_BIN} ${ORCHESTRATOR} --run-as ${RUN_AS_USER}${EXTRA_SUFFIX}
TimeoutStartSec=infinity
StandardOutput=journal
StandardError=journal
EOF
}

render_timer() {
  local cal_lines=""
  if [[ "$USE_RAW_ON_CALENDAR" == "true" ]]; then
    cal_lines="OnCalendar=${RAW_ON_CALENDAR}"
  else
    local expr
    while IFS= read -r expr; do
      [[ -n "$expr" ]] || continue
      if [[ -n "$cal_lines" ]]; then
        cal_lines+=$'\n'
      fi
      cal_lines+="OnCalendar=${expr}"
    done < <("$PYTHON_BIN" "$COMMON" --systemd-calendar "$UPDATE_TIMES")
  fi

  cat <<EOF
[Unit]
Description=Run NAS Game Auto-Updater at ${UPDATE_TIMES} local time

[Timer]
${cal_lines}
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
  local q_py q_orch q_user extra_cron cron_auto_refresh
  q_py="$(cron_quote "$PYTHON_BIN")"
  q_orch="$(cron_quote "$ORCHESTRATOR")"
  q_user="$(cron_quote "$RUN_AS_USER")"
  extra_cron="${EXTRA_SUFFIX//%/\\%}"
  cron_auto_refresh="$AUTO_REFRESH_CLONES"

  local cron_lines=""
  if [[ "$USE_RAW_CRON_SCHEDULE" == "true" ]]; then
    cron_lines="${RAW_CRON_SCHEDULE} PYTHONDONTWRITEBYTECODE=1 AUTO_REFRESH_CLONES=${cron_auto_refresh} ${q_py} ${q_orch} --run-as ${q_user}${extra_cron}"
  else
    local sched
    while IFS= read -r sched; do
      [[ -n "$sched" ]] || continue
      if [[ -n "$cron_lines" ]]; then
        cron_lines+=$'\n'
      fi
      cron_lines+="${sched} PYTHONDONTWRITEBYTECODE=1 AUTO_REFRESH_CLONES=${cron_auto_refresh} ${q_py} ${q_orch} --run-as ${q_user}${extra_cron}"
    done < <("$PYTHON_BIN" "$COMMON" --cron-schedules "$UPDATE_TIMES")
  fi

  cat <<EOF
${BEGIN_MARK}
# Update HoYo, Steam, FCO (tiny10) and refresh idle LVM/iSCSI clones at ${UPDATE_TIMES} local time
${cron_lines}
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
    echo "Error: Cannot write ${target_path} (${check_path} is not writable). Run with sudo / as root." >&2
    exit 1
  fi
}

ensure_cron_permitted() {
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    return 0
  fi
  local cron_bin
  cron_bin="$(command -v crontab 2>/dev/null || true)"
  if [[ "$cron_bin" == /usr/* || "$cron_bin" == /bin/* || "$cron_bin" == /sbin/* ]]; then
    echo "Error: Please run this action with sudo / as root." >&2
    exit 1
  fi
}

make_executable_if_writable() {
  local f
  for f in "$@"; do
    if [[ ! -x "$f" && -w "$f" ]]; then
      chmod +x "$f"
    fi
  done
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

if [[ "$MODE" == "show-schedule" ]]; then
  echo "Configured update times (local): ${UPDATE_TIMES} (source: ${TIMES_SOURCE})"
  echo ""
  echo "Systemd OnCalendar:"
  if [[ "$USE_RAW_ON_CALENDAR" == "true" ]]; then
    echo "  OnCalendar=${RAW_ON_CALENDAR}"
  else
    while IFS= read -r expr; do
      [[ -n "$expr" ]] && echo "  OnCalendar=${expr}"
    done < <("$PYTHON_BIN" "$COMMON" --systemd-calendar "$UPDATE_TIMES")
  fi
  echo ""
  echo "Cron schedule:"
  if [[ "$USE_RAW_CRON_SCHEDULE" == "true" ]]; then
    echo "  ${RAW_CRON_SCHEDULE}"
  else
    while IFS= read -r sched; do
      [[ -n "$sched" ]] && echo "  ${sched}"
    done < <("$PYTHON_BIN" "$COMMON" --cron-schedules "$UPDATE_TIMES")
  fi
  if command -v systemctl >/dev/null 2>&1 && [[ -f "$TIMER_PATH" ]]; then
    echo ""
    echo "Systemd timer status:"
    systemctl list-timers "${UNIT_NAME}.timer" --no-pager || true
  fi
  exit 0
fi

if [[ "$MODE" == "config-only" ]]; then
  ensure_path_writable "$CONFIG_PATH"
  sync_config_file
  if [[ -f "$SERVICE_PATH" ]] && ! grep -q 'EnvironmentFile=' "$SERVICE_PATH" 2>/dev/null; then
    echo "Warning: ${SERVICE_PATH} does not reference EnvironmentFile=. Run 'sudo $0' once to update the systemd unit." >&2
  fi
  if [[ "$UPDATE_TIMES_EXPLICIT" == "true" ]]; then
    echo "[*] Note: UPDATE_TIMES in ${CONFIG_PATH} updated. Apply to systemd timer anytime with: sudo $0 --update-schedule"
  else
    echo "[*] Changes take effect on the next scheduled or manual ${UNIT_NAME}.service run (no daemon-reload required)."
  fi
  exit 0
fi

if [[ "$BACKEND" == "systemd" ]]; then
  if [[ "$MODE" == "remove" ]]; then
    ensure_path_writable "$SERVICE_PATH"
    ensure_path_writable "$TIMER_PATH"
    systemctl disable --now "${UNIT_NAME}.timer" 2>/dev/null || true
    rm -f "$SERVICE_PATH" "$TIMER_PATH"
    systemctl daemon-reload
    echo "[+] Removed ${UNIT_NAME}.service and ${UNIT_NAME}.timer."
    if [[ -f "$CONFIG_PATH" ]]; then
      echo "[*] Kept config file ${CONFIG_PATH} (remove manually if no longer needed)."
    fi
    exit 0
  fi

  if [[ "$MODE" == "update-schedule" ]]; then
    if [[ ! -f "$TIMER_PATH" ]]; then
      echo "Error: Timer unit ${TIMER_PATH} is not installed yet. Run 'sudo $0' first." >&2
      exit 1
    fi
    ensure_path_writable "$CONFIG_PATH"
    ensure_path_writable "$TIMER_PATH"
    sync_config_file
    render_timer > "$TIMER_PATH"
    chmod 0644 "$TIMER_PATH"
    systemctl daemon-reload
    if systemctl is-enabled --quiet "${UNIT_NAME}.timer" 2>/dev/null || systemctl is-active --quiet "${UNIT_NAME}.timer" 2>/dev/null; then
      systemctl restart "${UNIT_NAME}.timer"
    fi
    echo "[+] Updated ${TIMER_PATH} schedule to: ${UPDATE_TIMES} local time."
    systemctl list-timers "${UNIT_NAME}.timer" --no-pager || true
    exit 0
  fi

  # MODE == "install"
  ensure_path_writable "$CONFIG_PATH"
  ensure_path_writable "$SERVICE_PATH"
  ensure_path_writable "$TIMER_PATH"
  make_executable_if_writable "$ORCHESTRATOR" "$COMMON" "$SERVING" "$REFRESHER"
  sync_config_file
  mkdir -p "$(dirname "$SERVICE_PATH")" "$(dirname "$TIMER_PATH")"
  render_service > "$SERVICE_PATH"
  render_timer > "$TIMER_PATH"
  chmod 0644 "$SERVICE_PATH" "$TIMER_PATH"

  systemctl daemon-reload
  was_active="false"
  if systemctl is-active --quiet "${UNIT_NAME}.timer" 2>/dev/null; then
    was_active="true"
  fi
  systemctl enable --now "${UNIT_NAME}.timer"
  if [[ "$was_active" == "true" ]]; then
    systemctl restart "${UNIT_NAME}.timer"
  fi

  echo "[+] Installed and enabled ${UNIT_NAME}.timer (${UPDATE_TIMES} local time)."
  echo "[*] Config file:   ${CONFIG_PATH}"
  echo "[*] Change times:  sudo $0 --set-times <times> (e.g. 03:00,06:00,09:00)"
  echo "[*] Toggle clones: sudo $0 --disable-clone-refresh --config-only | --enable-clone-refresh --config-only"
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
ensure_cron_permitted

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

CURRENT="$(crontab -l 2>/dev/null || true)"
if [[ "$MODE" == "update-schedule" && "$AUTO_REFRESH_EXPLICIT" == "false" ]]; then
  # Preserve existing AUTO_REFRESH_CLONES setting inside the managed cron block if present
  existing_cron_refresh="$("$PYTHON_BIN" -c '
import re, sys
begin, end = sys.argv[1], sys.argv[2]
inside = False
for line in sys.stdin.read().splitlines():
    if line == begin:
        inside = True
        continue
    if line == end:
        inside = False
        continue
    if inside:
        m = re.search(r"AUTO_REFRESH_CLONES=(true|false)", line)
        if m:
            print(m.group(1))
            break
' "$BEGIN_MARK" "$END_MARK" <<<"$CURRENT" || true)"
  if [[ -n "$existing_cron_refresh" ]]; then
    AUTO_REFRESH_CLONES="$existing_cron_refresh"
  fi
fi

make_executable_if_writable "$ORCHESTRATOR" "$COMMON" "$SERVING" "$REFRESHER"
BLOCK="$(render_cron_block)"
CLEANED="$(printf '%s\n' "$CURRENT" | strip_cron_block | trim_trailing_blanks)"
if [[ -n "${CLEANED//[[:space:]]/}" ]]; then
  printf '%s\n\n%s\n' "$CLEANED" "$BLOCK" | crontab -
else
  printf '%s\n' "$BLOCK" | crontab -
fi
if [[ "$MODE" == "update-schedule" ]]; then
  echo "[+] Updated ${UNIT_NAME} root crontab schedule (${UPDATE_TIMES} local time)."
else
  echo "[+] Installed ${UNIT_NAME} entry into root crontab (${UPDATE_TIMES} local time)."
fi
printf '%s\n' "$BLOCK"
