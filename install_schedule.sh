#!/usr/bin/env bash
# Install, configure, preview, or remove split automated schedules for NAS Game Auto-Updater.
# Installs coordinated timers/services sharing /run/lock/nas-game-updater.lock:
#   - SteamLibrary   (nas-game-updater-steam):  every 10 minutes (or chosen interval)
#   - HoYoPlay       (nas-game-updater-hoyo):   every 10 minutes (or chosen interval)
#   - Garena GPipe   (nas-game-updater-garena): every X minutes (default 30m) OR daily HH:MM time(s)
#   - VM / Wine FCO  (nas-game-updater-vm):     legacy daily schedule (disabled by default unless --enable-vm or --targets vm)
#
# Usage:
#   sudo ./install_schedule.sh                              # Install & enable steam, hoyo, garena timers (disables legacy vm timer)
#   sudo ./install_schedule.sh --enable-vm                  # Also enable legacy VM/Wine FCO timer during default install
#   sudo ./install_schedule.sh --garena-interval 45         # Run Garena FC Online check every 45 minutes (any user-defined X)
#   sudo ./install_schedule.sh --garena-times 04:00,16:00   # Run Garena FC Online check daily at specific time(s)
#   sudo ./install_schedule.sh --vm-times 03:00,06:30,09:00 # Custom VM update times (24h or AM/PM)
#   sudo ./install_schedule.sh --steam-interval 15          # Install with 15m Steam check interval (allowed: 5..1440)
#   sudo ./install_schedule.sh --hoyo-interval 30           # Install with 30m HoYo check interval (e.g. 5,10,15,20,30,1h..24h)
#   sudo ./install_schedule.sh --targets steam,hoyo,garena  # Act only on selected targets (vm,steam,hoyo,garena)
#   sudo ./install_schedule.sh --interactive                # Prompt for schedules interactively
#   sudo ./install_schedule.sh --set-garena-interval 25     # Update Garena schedule to every 25m after install
#   sudo ./install_schedule.sh --set-garena-times 04:00     # Update Garena schedule to daily at 04:00 after install
#   sudo ./install_schedule.sh --set-vm-times 02:00,05:30   # Update VM schedule after install (config + timer & restart)
#   sudo ./install_schedule.sh --set-steam-interval 15      # Update Steam interval after install (config + timer & restart)
#   sudo ./install_schedule.sh --set-hoyo-interval 1h       # Update HoYo interval after install (config + timer & restart)
#   sudo ./install_schedule.sh --update-schedule            # Apply config file schedules to installed systemd timers / cron
#   ./install_schedule.sh --show-schedule                   # Show active/configured schedules and timer status
#   sudo ./install_schedule.sh --disable-clone-refresh      # Install with AUTO_REFRESH_CLONES=false
#   sudo ./install_schedule.sh --enable-clone-refresh       # Install/update with AUTO_REFRESH_CLONES=true
#   sudo ./install_schedule.sh --auto-refresh-clones false  # Install/update with explicit true|false
#   sudo ./install_schedule.sh --config-only --disable-clone-refresh
#                                                           # Create/update only /etc/default/nas-game-updater
#   ./install_schedule.sh --print                           # Preview config, service, & timer units
#   sudo ./install_schedule.sh --remove                     # Disable & remove systemd units (including legacy unit)
#   sudo ./install_schedule.sh --cron                       # Install root crontab entries instead of systemd
#   sudo ./install_schedule.sh --cron --set-vm-times 03:00,07:00
#   ./install_schedule.sh --cron --print                    # Preview root crontab block
#   sudo ./install_schedule.sh --cron --remove
#
# Aliases accepted for compatibility:
#   --times, -t, --schedule-times   -> same as --vm-times
#   --set-times                     -> same as --set-vm-times
#
# Optional environment overrides:
#   RUN_AS_USER=""                         # Non-root user (defaults to .env NAS_RUN_AS_USER / auto-detected)
#   VM_UPDATE_TIMES="04:00,06:00,08:00"    # Comma-separated VM local times (fallback: UPDATE_TIMES)
#   STEAM_UPDATE_INTERVAL_MIN="10"         # SteamLibrary check interval in minutes (5..1440)
#   HOYO_UPDATE_INTERVAL_MIN="10"          # HoYoPlay check interval in minutes (5..1440)
#   GARENA_SCHEDULE_MODE="interval"        # Garena schedule mode: 'interval' (every X min) or 'daily' (HH:MM)
#   GARENA_UPDATE_TIMES="04:00"            # Comma-separated Garena daily local times (used when mode=daily)
#   GARENA_UPDATE_INTERVAL_MIN="30"        # Garena check interval in minutes (any integer 1..10080, used when mode=interval)
#   ON_CALENDAR="*-*-* 04,06,08:00:00"     # Raw systemd OnCalendar override for VM target only
#   CRON_SCHEDULE="0 4,6,8 * * *"          # Raw cron schedule override for VM target only
#   AUTO_REFRESH_CLONES="true"             # Enable/disable post-update idle-clone refresh in config/cron
#   LOCK_WAIT_SEC="14400"                  # Seconds each timer waits on /run/lock/nas-game-updater.lock
#   SYSTEMD_DIR="/etc/systemd/system"      # Directory containing systemd unit files
#   CONFIG_PATH="/etc/default/nas-game-updater"  # Systemd EnvironmentFile path
#   EXTRA_ARGS=""                          # Extra flags passed to update_all_games.py

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ORCHESTRATOR="${SCRIPT_DIR}/update_all_games.py"
COMMON="${SCRIPT_DIR}/nas_common.py"
SERVING="${SCRIPT_DIR}/clone_serving.py"
REFRESHER="${SCRIPT_DIR}/refresh_clones.py"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || echo /usr/bin/python3)}"
UNIT_PREFIX="nas-game-updater"
SYSTEMD_DIR="${SYSTEMD_DIR:-/etc/systemd/system}"
CONFIG_PATH="${CONFIG_PATH:-/etc/default/${UNIT_PREFIX}}"
LOCK_WAIT_SEC="${LOCK_WAIT_SEC:-14400}"

LEGACY_SERVICE_PATH="${SYSTEMD_DIR}/${UNIT_PREFIX}.service"
LEGACY_TIMER_PATH="${SYSTEMD_DIR}/${UNIT_PREFIX}.timer"

DEFAULT_VM_UPDATE_TIMES="04:00,06:00,08:00"
DEFAULT_STEAM_INTERVAL_MIN="10"
DEFAULT_HOYO_INTERVAL_MIN="10"
DEFAULT_GARENA_SCHEDULE_MODE="interval"
DEFAULT_GARENA_UPDATE_TIMES="04:00"
DEFAULT_GARENA_INTERVAL_MIN="30"
ALL_TARGETS=("vm" "steam" "hoyo" "garena")

if [[ -z "${RUN_AS_USER:-}" ]]; then
  RUN_AS_USER="$("$PYTHON_BIN" "$COMMON" --default-run-as)"
fi
if [[ ! "$RUN_AS_USER" =~ ^[A-Za-z_][A-Za-z0-9_.-]*\$?$ ]]; then
  echo "Error: Invalid RUN_AS_USER '${RUN_AS_USER}'." >&2
  exit 1
fi
EXTRA_ARGS="${EXTRA_ARGS:-}"
if [[ "$EXTRA_ARGS" == *$'\n'* || "$EXTRA_ARGS" == *$'\r'* ]]; then
  echo "Error: EXTRA_ARGS must not contain newline characters." >&2
  exit 1
fi

ENV_VM_UPDATE_TIMES="${VM_UPDATE_TIMES:-${UPDATE_TIMES:-}}"
ENV_STEAM_INTERVAL_MIN="${STEAM_UPDATE_INTERVAL_MIN:-}"
ENV_HOYO_INTERVAL_MIN="${HOYO_UPDATE_INTERVAL_MIN:-}"
ENV_GARENA_SCHEDULE_MODE="${GARENA_SCHEDULE_MODE:-}"
ENV_GARENA_UPDATE_TIMES="${GARENA_UPDATE_TIMES:-}"
ENV_GARENA_INTERVAL_MIN="${GARENA_UPDATE_INTERVAL_MIN:-}"
ENV_ON_CALENDAR="${ON_CALENDAR:-}"
ENV_CRON_SCHEDULE="${CRON_SCHEDULE:-}"
if [[ "$ENV_ON_CALENDAR" == *$'\n'* || "$ENV_ON_CALENDAR" == *$'\r'* || "$ENV_CRON_SCHEDULE" == *$'\n'* || "$ENV_CRON_SCHEDULE" == *$'\r'* ]]; then
  echo "Error: ON_CALENDAR and CRON_SCHEDULE must not contain newline characters." >&2
  exit 1
fi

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

normalize_interval() {
  local raw="$1"
  "$PYTHON_BIN" "$COMMON" --normalize-interval "$raw"
}

normalize_custom_interval() {
  local raw="$1"
  "$PYTHON_BIN" "$COMMON" --normalize-custom-interval "$raw"
}

normalize_garena_mode() {
  local raw="$1"
  "$PYTHON_BIN" "$COMMON" --normalize-garena-mode "$raw"
}

parse_targets() {
  local raw="$1"
  "$PYTHON_BIN" - "$raw" <<'PY'
import sys

raw = sys.argv[1]
valid = {"vm", "steam", "hoyo", "garena"}
parts = [p.strip().lower() for p in raw.split(",") if p.strip()]
if not parts:
    print("Error: --targets requires at least one target (vm, steam, hoyo, garena).", file=sys.stderr)
    sys.exit(1)
unknown = sorted(set(parts) - valid)
if unknown:
    print(
        f"Error: Unknown target(s): {', '.join(unknown)}. Valid targets: vm, steam, hoyo, garena.",
        file=sys.stderr,
    )
    sys.exit(1)
deduped = []
for p in parts:
    if p not in deduped:
        deduped.append(p)
print(" ".join(deduped))
PY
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

CLI_VM_TIMES_SET="false"
VM_TIMES_EXPLICIT="false"
VM_UPDATE_TIMES="$DEFAULT_VM_UPDATE_TIMES"

CLI_STEAM_INTERVAL_SET="false"
STEAM_INTERVAL_EXPLICIT="false"
STEAM_INTERVAL_MIN="$DEFAULT_STEAM_INTERVAL_MIN"

CLI_HOYO_INTERVAL_SET="false"
HOYO_INTERVAL_EXPLICIT="false"
HOYO_INTERVAL_MIN="$DEFAULT_HOYO_INTERVAL_MIN"

CLI_GARENA_MODE_SET="false"
GARENA_MODE_EXPLICIT="false"
GARENA_MODE="$DEFAULT_GARENA_SCHEDULE_MODE"

CLI_GARENA_TIMES_SET="false"
GARENA_TIMES_EXPLICIT="false"
GARENA_UPDATE_TIMES="$DEFAULT_GARENA_UPDATE_TIMES"

CLI_GARENA_INTERVAL_SET="false"
GARENA_INTERVAL_EXPLICIT="false"
GARENA_INTERVAL_MIN="$DEFAULT_GARENA_INTERVAL_MIN"

TARGETS_EXPLICIT="false"
ENABLE_VM="false"
SELECTED_TARGETS=("${ALL_TARGETS[@]}")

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
    --vm-times|--times|-t|--schedule-times)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires a comma-separated list of times (e.g. 04:00,06:00,08:00)." >&2
        exit 1
      fi
      VM_UPDATE_TIMES="$(normalize_times "$2")"
      CLI_VM_TIMES_SET="true"
      VM_TIMES_EXPLICIT="true"
      shift 2
      ;;
    --vm-times=*|--times=*|--schedule-times=*)
      VM_UPDATE_TIMES="$(normalize_times "${1#*=}")"
      CLI_VM_TIMES_SET="true"
      VM_TIMES_EXPLICIT="true"
      shift
      ;;
    --set-vm-times|--set-times)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires a comma-separated list of times (e.g. 04:00,06:00,08:00)." >&2
        exit 1
      fi
      set_mode "update-schedule" "$1"
      VM_UPDATE_TIMES="$(normalize_times "$2")"
      CLI_VM_TIMES_SET="true"
      VM_TIMES_EXPLICIT="true"
      shift 2
      ;;
    --set-vm-times=*|--set-times=*)
      set_mode "update-schedule" "${1%%=*}"
      VM_UPDATE_TIMES="$(normalize_times "${1#*=}")"
      CLI_VM_TIMES_SET="true"
      VM_TIMES_EXPLICIT="true"
      shift
      ;;
    --steam-interval)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires an interval (e.g. 10, 15m, 1h)." >&2
        exit 1
      fi
      STEAM_INTERVAL_MIN="$(normalize_interval "$2")"
      CLI_STEAM_INTERVAL_SET="true"
      STEAM_INTERVAL_EXPLICIT="true"
      shift 2
      ;;
    --steam-interval=*)
      STEAM_INTERVAL_MIN="$(normalize_interval "${1#*=}")"
      CLI_STEAM_INTERVAL_SET="true"
      STEAM_INTERVAL_EXPLICIT="true"
      shift
      ;;
    --set-steam-interval)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires an interval (e.g. 10, 15m, 1h)." >&2
        exit 1
      fi
      set_mode "update-schedule" "$1"
      STEAM_INTERVAL_MIN="$(normalize_interval "$2")"
      CLI_STEAM_INTERVAL_SET="true"
      STEAM_INTERVAL_EXPLICIT="true"
      shift 2
      ;;
    --set-steam-interval=*)
      set_mode "update-schedule" "${1%%=*}"
      STEAM_INTERVAL_MIN="$(normalize_interval "${1#*=}")"
      CLI_STEAM_INTERVAL_SET="true"
      STEAM_INTERVAL_EXPLICIT="true"
      shift
      ;;
    --hoyo-interval)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires an interval (e.g. 10, 15m, 1h)." >&2
        exit 1
      fi
      HOYO_INTERVAL_MIN="$(normalize_interval "$2")"
      CLI_HOYO_INTERVAL_SET="true"
      HOYO_INTERVAL_EXPLICIT="true"
      shift 2
      ;;
    --hoyo-interval=*)
      HOYO_INTERVAL_MIN="$(normalize_interval "${1#*=}")"
      CLI_HOYO_INTERVAL_SET="true"
      HOYO_INTERVAL_EXPLICIT="true"
      shift
      ;;
    --set-hoyo-interval)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires an interval (e.g. 10, 15m, 1h)." >&2
        exit 1
      fi
      set_mode "update-schedule" "$1"
      HOYO_INTERVAL_MIN="$(normalize_interval "$2")"
      CLI_HOYO_INTERVAL_SET="true"
      HOYO_INTERVAL_EXPLICIT="true"
      shift 2
      ;;
    --set-hoyo-interval=*)
      set_mode "update-schedule" "${1%%=*}"
      HOYO_INTERVAL_MIN="$(normalize_interval "${1#*=}")"
      CLI_HOYO_INTERVAL_SET="true"
      HOYO_INTERVAL_EXPLICIT="true"
      shift
      ;;
    --garena-mode)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires a mode ('interval' or 'daily')." >&2
        exit 1
      fi
      GARENA_MODE="$(normalize_garena_mode "$2")"
      CLI_GARENA_MODE_SET="true"
      GARENA_MODE_EXPLICIT="true"
      shift 2
      ;;
    --garena-mode=*)
      GARENA_MODE="$(normalize_garena_mode "${1#*=}")"
      CLI_GARENA_MODE_SET="true"
      GARENA_MODE_EXPLICIT="true"
      shift
      ;;
    --garena-times)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires a comma-separated list of times (e.g. 04:00 or 04:00,16:00)." >&2
        exit 1
      fi
      GARENA_UPDATE_TIMES="$(normalize_times "$2")"
      CLI_GARENA_TIMES_SET="true"
      GARENA_TIMES_EXPLICIT="true"
      if [[ "$CLI_GARENA_MODE_SET" == "false" ]]; then
        GARENA_MODE="daily"
        GARENA_MODE_EXPLICIT="true"
      fi
      shift 2
      ;;
    --garena-times=*)
      GARENA_UPDATE_TIMES="$(normalize_times "${1#*=}")"
      CLI_GARENA_TIMES_SET="true"
      GARENA_TIMES_EXPLICIT="true"
      if [[ "$CLI_GARENA_MODE_SET" == "false" ]]; then
        GARENA_MODE="daily"
        GARENA_MODE_EXPLICIT="true"
      fi
      shift
      ;;
    --set-garena-times)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires a comma-separated list of times (e.g. 04:00)." >&2
        exit 1
      fi
      set_mode "update-schedule" "$1"
      GARENA_UPDATE_TIMES="$(normalize_times "$2")"
      CLI_GARENA_TIMES_SET="true"
      GARENA_TIMES_EXPLICIT="true"
      GARENA_MODE="daily"
      CLI_GARENA_MODE_SET="true"
      GARENA_MODE_EXPLICIT="true"
      shift 2
      ;;
    --set-garena-times=*)
      set_mode "update-schedule" "${1%%=*}"
      GARENA_UPDATE_TIMES="$(normalize_times "${1#*=}")"
      CLI_GARENA_TIMES_SET="true"
      GARENA_TIMES_EXPLICIT="true"
      GARENA_MODE="daily"
      CLI_GARENA_MODE_SET="true"
      GARENA_MODE_EXPLICIT="true"
      shift
      ;;
    --garena-interval)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires an interval in minutes (e.g. 30, 45m, 2h)." >&2
        exit 1
      fi
      GARENA_INTERVAL_MIN="$(normalize_custom_interval "$2")"
      CLI_GARENA_INTERVAL_SET="true"
      GARENA_INTERVAL_EXPLICIT="true"
      if [[ "$CLI_GARENA_MODE_SET" == "false" ]]; then
        GARENA_MODE="interval"
        GARENA_MODE_EXPLICIT="true"
      fi
      shift 2
      ;;
    --garena-interval=*)
      GARENA_INTERVAL_MIN="$(normalize_custom_interval "${1#*=}")"
      CLI_GARENA_INTERVAL_SET="true"
      GARENA_INTERVAL_EXPLICIT="true"
      if [[ "$CLI_GARENA_MODE_SET" == "false" ]]; then
        GARENA_MODE="interval"
        GARENA_MODE_EXPLICIT="true"
      fi
      shift
      ;;
    --set-garena-interval)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires an interval in minutes (e.g. 30, 45m, 2h)." >&2
        exit 1
      fi
      set_mode "update-schedule" "$1"
      GARENA_INTERVAL_MIN="$(normalize_custom_interval "$2")"
      CLI_GARENA_INTERVAL_SET="true"
      GARENA_INTERVAL_EXPLICIT="true"
      GARENA_MODE="interval"
      CLI_GARENA_MODE_SET="true"
      GARENA_MODE_EXPLICIT="true"
      shift 2
      ;;
    --set-garena-interval=*)
      set_mode "update-schedule" "${1%%=*}"
      GARENA_INTERVAL_MIN="$(normalize_custom_interval "${1#*=}")"
      CLI_GARENA_INTERVAL_SET="true"
      GARENA_INTERVAL_EXPLICIT="true"
      GARENA_MODE="interval"
      CLI_GARENA_MODE_SET="true"
      GARENA_MODE_EXPLICIT="true"
      shift
      ;;
    --enable-vm)
      ENABLE_VM="true"
      shift
      ;;
    --targets)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires a comma-separated list of targets (vm,steam,hoyo,garena)." >&2
        exit 1
      fi
      PARSED_TARGETS="$(parse_targets "$2")"
      read -r -a SELECTED_TARGETS <<< "$PARSED_TARGETS"
      TARGETS_EXPLICIT="true"
      shift 2
      ;;
    --targets=*)
      PARSED_TARGETS="$(parse_targets "${1#*=}")"
      read -r -a SELECTED_TARGETS <<< "$PARSED_TARGETS"
      TARGETS_EXPLICIT="true"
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
VM_SOURCE="default"
STEAM_SOURCE="default"
HOYO_SOURCE="default"
GARENA_SOURCE="default"

if [[ "$CLI_VM_TIMES_SET" == "true" ]]; then
  VM_SOURCE="cli"
elif [[ -n "$ENV_VM_UPDATE_TIMES" ]]; then
  VM_UPDATE_TIMES="$(normalize_times "$ENV_VM_UPDATE_TIMES")"
  VM_TIMES_EXPLICIT="true"
  VM_SOURCE="env"
elif [[ "$BACKEND" == "systemd" && -n "$ENV_ON_CALENDAR" ]]; then
  USE_RAW_ON_CALENDAR="true"
  RAW_ON_CALENDAR="$ENV_ON_CALENDAR"
  VM_SOURCE="ON_CALENDAR"
elif [[ "$BACKEND" == "cron" && -n "$ENV_CRON_SCHEDULE" ]]; then
  USE_RAW_CRON_SCHEDULE="true"
  RAW_CRON_SCHEDULE="$ENV_CRON_SCHEDULE"
  VM_SOURCE="CRON_SCHEDULE"
elif [[ "$MODE" != "print" && "$MODE" != "remove" && -f "$CONFIG_PATH" ]]; then
  existing_vm_times="$(read_config_key "$CONFIG_PATH" "VM_UPDATE_TIMES" || true)"
  if [[ -n "$existing_vm_times" ]]; then
    VM_UPDATE_TIMES="$(normalize_times "$existing_vm_times")"
    VM_SOURCE="$CONFIG_PATH"
    if [[ "$MODE" == "update-schedule" && "$BACKEND" == "cron" ]]; then
      VM_TIMES_EXPLICIT="true"
    fi
  else
    legacy_times="$(read_config_key "$CONFIG_PATH" "UPDATE_TIMES" || true)"
    if [[ -n "$legacy_times" ]]; then
      VM_UPDATE_TIMES="$(normalize_times "$legacy_times")"
      VM_SOURCE="${CONFIG_PATH} (UPDATE_TIMES)"
      if [[ "$MODE" == "update-schedule" && "$BACKEND" == "cron" ]]; then
        VM_TIMES_EXPLICIT="true"
      fi
    fi
  fi
fi

if [[ "$CLI_STEAM_INTERVAL_SET" == "true" ]]; then
  STEAM_SOURCE="cli"
elif [[ -n "$ENV_STEAM_INTERVAL_MIN" ]]; then
  STEAM_INTERVAL_MIN="$(normalize_interval "$ENV_STEAM_INTERVAL_MIN")"
  STEAM_INTERVAL_EXPLICIT="true"
  STEAM_SOURCE="env"
elif [[ "$MODE" != "print" && "$MODE" != "remove" && -f "$CONFIG_PATH" ]]; then
  existing_steam="$(read_config_key "$CONFIG_PATH" "STEAM_UPDATE_INTERVAL_MIN" || true)"
  if [[ -n "$existing_steam" ]]; then
    STEAM_INTERVAL_MIN="$(normalize_interval "$existing_steam")"
    STEAM_SOURCE="$CONFIG_PATH"
    if [[ "$MODE" == "update-schedule" && "$BACKEND" == "cron" ]]; then
      STEAM_INTERVAL_EXPLICIT="true"
    fi
  fi
fi

if [[ "$CLI_HOYO_INTERVAL_SET" == "true" ]]; then
  HOYO_SOURCE="cli"
elif [[ -n "$ENV_HOYO_INTERVAL_MIN" ]]; then
  HOYO_INTERVAL_MIN="$(normalize_interval "$ENV_HOYO_INTERVAL_MIN")"
  HOYO_INTERVAL_EXPLICIT="true"
  HOYO_SOURCE="env"
elif [[ "$MODE" != "print" && "$MODE" != "remove" && -f "$CONFIG_PATH" ]]; then
  existing_hoyo="$(read_config_key "$CONFIG_PATH" "HOYO_UPDATE_INTERVAL_MIN" || true)"
  if [[ -n "$existing_hoyo" ]]; then
    HOYO_INTERVAL_MIN="$(normalize_interval "$existing_hoyo")"
    HOYO_SOURCE="$CONFIG_PATH"
    if [[ "$MODE" == "update-schedule" && "$BACKEND" == "cron" ]]; then
      HOYO_INTERVAL_EXPLICIT="true"
    fi
  fi
fi

if [[ "$CLI_GARENA_MODE_SET" == "true" ]]; then
  GARENA_SOURCE="cli"
elif [[ -n "$ENV_GARENA_SCHEDULE_MODE" ]]; then
  GARENA_MODE="$(normalize_garena_mode "$ENV_GARENA_SCHEDULE_MODE")"
  GARENA_MODE_EXPLICIT="true"
  GARENA_SOURCE="env"
elif [[ "$GARENA_MODE_EXPLICIT" == "true" ]]; then
  GARENA_SOURCE="cli"
elif [[ "$MODE" != "print" && "$MODE" != "remove" && -f "$CONFIG_PATH" ]]; then
  existing_g_mode="$(read_config_key "$CONFIG_PATH" "GARENA_SCHEDULE_MODE" || true)"
  if [[ -n "$existing_g_mode" ]]; then
    GARENA_MODE="$(normalize_garena_mode "$existing_g_mode")"
    GARENA_SOURCE="$CONFIG_PATH"
    if [[ "$MODE" == "update-schedule" && "$BACKEND" == "cron" ]]; then
      GARENA_MODE_EXPLICIT="true"
    fi
  fi
fi

if [[ "$CLI_GARENA_TIMES_SET" == "true" ]]; then
  GARENA_SOURCE="cli"
elif [[ -n "$ENV_GARENA_UPDATE_TIMES" ]]; then
  GARENA_UPDATE_TIMES="$(normalize_times "$ENV_GARENA_UPDATE_TIMES")"
  GARENA_TIMES_EXPLICIT="true"
  GARENA_SOURCE="env"
elif [[ "$MODE" != "print" && "$MODE" != "remove" && -f "$CONFIG_PATH" ]]; then
  existing_g_times="$(read_config_key "$CONFIG_PATH" "GARENA_UPDATE_TIMES" || true)"
  if [[ -n "$existing_g_times" ]]; then
    GARENA_UPDATE_TIMES="$(normalize_times "$existing_g_times")"
    GARENA_SOURCE="$CONFIG_PATH"
    if [[ "$MODE" == "update-schedule" && "$BACKEND" == "cron" ]]; then
      GARENA_TIMES_EXPLICIT="true"
    fi
  fi
fi

if [[ "$CLI_GARENA_INTERVAL_SET" == "true" ]]; then
  GARENA_SOURCE="cli"
elif [[ -n "$ENV_GARENA_INTERVAL_MIN" ]]; then
  GARENA_INTERVAL_MIN="$(normalize_custom_interval "$ENV_GARENA_INTERVAL_MIN")"
  GARENA_INTERVAL_EXPLICIT="true"
  GARENA_SOURCE="env"
elif [[ "$MODE" != "print" && "$MODE" != "remove" && -f "$CONFIG_PATH" ]]; then
  existing_g_int="$(read_config_key "$CONFIG_PATH" "GARENA_UPDATE_INTERVAL_MIN" || true)"
  if [[ -n "$existing_g_int" ]]; then
    GARENA_INTERVAL_MIN="$(normalize_custom_interval "$existing_g_int")"
    GARENA_SOURCE="$CONFIG_PATH"
    if [[ "$MODE" == "update-schedule" && "$BACKEND" == "cron" ]]; then
      GARENA_INTERVAL_EXPLICIT="true"
    fi
  fi
fi

if [[ "$AUTO_REFRESH_EXPLICIT" != "true" && "$MODE" != "print" && "$MODE" != "remove" && -f "$CONFIG_PATH" ]]; then
  existing_auto_refresh="$(read_config_key "$CONFIG_PATH" "AUTO_REFRESH_CLONES" || true)"
  if [[ -n "$existing_auto_refresh" ]]; then
    AUTO_REFRESH_CLONES="$(normalize_bool "$existing_auto_refresh" "$CONFIG_PATH")"
    if [[ "$MODE" == "update-schedule" && "$BACKEND" == "cron" ]]; then
      AUTO_REFRESH_EXPLICIT="true"
    fi
  fi
fi

if [[ "$INTERACTIVE" == "true" ]]; then
  if [[ "$MODE" == "print" || "$MODE" == "remove" || "$MODE" == "show-schedule" ]]; then
    echo "Error: --interactive cannot be combined with '--${MODE}'." >&2
    exit 1
  fi
  echo "Configure daily local VM (FC Online) update times (24h like '04:00,06:00,08:00' or AM/PM like '4AM,6AM,8AM')."
  while true; do
    read -r -p "VM update times [${VM_UPDATE_TIMES}]: " user_times || true
    user_times="${user_times:-$VM_UPDATE_TIMES}"
    if normalized_input="$(normalize_times "$user_times")"; then
      VM_UPDATE_TIMES="$normalized_input"
      VM_TIMES_EXPLICIT="true"
      USE_RAW_ON_CALENDAR="false"
      USE_RAW_CRON_SCHEDULE="false"
      VM_SOURCE="interactive"
      break
    fi
    echo "Please enter valid comma-separated times (e.g. 04:00,06:00,08:00 or 4AM,6:30AM,8AM)." >&2
  done

  echo "Configure SteamLibrary check interval in minutes (allowed: 5,10,15,20,30,60,120,180,240,360,480,720,1440 or e.g. 1h)."
  while true; do
    read -r -p "Steam interval [${STEAM_INTERVAL_MIN}]: " user_steam || true
    user_steam="${user_steam:-$STEAM_INTERVAL_MIN}"
    if norm_steam="$(normalize_interval "$user_steam")"; then
      STEAM_INTERVAL_MIN="$norm_steam"
      STEAM_INTERVAL_EXPLICIT="true"
      STEAM_SOURCE="interactive"
      break
    fi
    echo "Please enter a supported interval (e.g. 10, 15, 30, 1h)." >&2
  done

  echo "Configure HoYoPlay check interval in minutes (allowed: 5,10,15,20,30,60,120,180,240,360,480,720,1440 or e.g. 1h)."
  while true; do
    read -r -p "HoYo interval [${HOYO_INTERVAL_MIN}]: " user_hoyo || true
    user_hoyo="${user_hoyo:-$HOYO_INTERVAL_MIN}"
    if norm_hoyo="$(normalize_interval "$user_hoyo")"; then
      HOYO_INTERVAL_MIN="$norm_hoyo"
      HOYO_INTERVAL_EXPLICIT="true"
      HOYO_SOURCE="interactive"
      break
    fi
    echo "Please enter a supported interval (e.g. 10, 15, 30, 1h)." >&2
  done
fi

EXTRA_SUFFIX=""
if [[ -n "$EXTRA_ARGS" ]]; then
  EXTRA_SUFFIX=" ${EXTRA_ARGS}"
fi

unit_name_for() {
  printf '%s-%s\n' "$UNIT_PREFIX" "$1"
}

service_path_for() {
  printf '%s/%s-%s.service\n' "$SYSTEMD_DIR" "$UNIT_PREFIX" "$1"
}

timer_path_for() {
  printf '%s/%s-%s.timer\n' "$SYSTEMD_DIR" "$UNIT_PREFIX" "$1"
}

target_args_for() {
  local target="$1"
  case "$target" in
    vm)
      printf '%s\n' "--skip-hoyo --skip-agl --skip-steam --skip-garena --lock-wait ${LOCK_WAIT_SEC} --log-prefix vm-update"
      ;;
    steam)
      printf '%s\n' "--skip-hoyo --skip-agl --skip-fco --skip-garena --refresh-clones-if-changed --lock-wait ${LOCK_WAIT_SEC} --log-prefix steam-update"
      ;;
    hoyo)
      printf '%s\n' "--skip-agl --skip-steam --skip-fco --skip-garena --refresh-clones-if-changed --lock-wait ${LOCK_WAIT_SEC} --log-prefix hoyo-update"
      ;;
    garena)
      printf '%s\n' "--skip-hoyo --skip-agl --skip-steam --skip-fco --refresh-clones-if-changed --lock-wait ${LOCK_WAIT_SEC} --log-prefix garena-update"
      ;;
    *)
      echo "Error: Unknown target '$target'." >&2
      return 1
      ;;
  esac
}

render_config() {
  cat <<EOF
# Configuration for ${UNIT_PREFIX}-{vm,steam,hoyo,garena}.{service,timer}
# Loaded automatically by each service via EnvironmentFile=-${CONFIG_PATH}.
# To change schedules after installation, run e.g.:
#   sudo ./install_schedule.sh --set-garena-interval 30
#   sudo ./install_schedule.sh --set-garena-times 04:00,16:00
#   sudo ./install_schedule.sh --set-steam-interval 15
#   sudo ./install_schedule.sh --set-hoyo-interval 15
#   sudo ./install_schedule.sh --set-vm-times 03:00,06:00,09:00
# or edit values below and run:
#   sudo ./install_schedule.sh --update-schedule

# Comma-separated local update times for legacy FC Online VM/Wine (24-hour HH:MM; timer disabled by default)
VM_UPDATE_TIMES=${VM_UPDATE_TIMES}

# SteamLibrary and HoYoPlay check intervals in minutes (5,10,15,20,30,60,120,180,240,360,480,720,1440)
STEAM_UPDATE_INTERVAL_MIN=${STEAM_INTERVAL_MIN}
HOYO_UPDATE_INTERVAL_MIN=${HOYO_INTERVAL_MIN}

# Garena GPipe FC Online schedule: mode='interval' (every X minutes) or 'daily' (specific HH:MM times)
GARENA_SCHEDULE_MODE=${GARENA_MODE}
GARENA_UPDATE_TIMES=${GARENA_UPDATE_TIMES}
GARENA_UPDATE_INTERVAL_MIN=${GARENA_INTERVAL_MIN}

# Set to true to automatically refresh IDLE LVM/iSCSI thin clones after updates
# (connected clones are skipped), or false to disable post-update clone refresh.
AUTO_REFRESH_CLONES=${AUTO_REFRESH_CLONES}
EOF
}

upsert_config_keys() {
  local file="$1"
  local tmp_cfg="$2"
  "$PYTHON_BIN" - "$file" "$tmp_cfg" \
    "VM_UPDATE_TIMES:${VM_TIMES_EXPLICIT}:${VM_UPDATE_TIMES}" \
    "STEAM_UPDATE_INTERVAL_MIN:${STEAM_INTERVAL_EXPLICIT}:${STEAM_INTERVAL_MIN}" \
    "HOYO_UPDATE_INTERVAL_MIN:${HOYO_INTERVAL_EXPLICIT}:${HOYO_INTERVAL_MIN}" \
    "GARENA_SCHEDULE_MODE:${GARENA_MODE_EXPLICIT}:${GARENA_MODE}" \
    "GARENA_UPDATE_TIMES:${GARENA_TIMES_EXPLICIT}:${GARENA_UPDATE_TIMES}" \
    "GARENA_UPDATE_INTERVAL_MIN:${GARENA_INTERVAL_EXPLICIT}:${GARENA_INTERVAL_MIN}" \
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

drop_legacy_update_times = "VM_UPDATE_TIMES" in updates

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
    if m:
        k = m.group(1)
        if drop_legacy_update_times and k == "UPDATE_TIMES":
            continue
        if k in updates:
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
    tmp_cfg="$(mktemp "${cfg_dir}/.${UNIT_PREFIX}.XXXXXX")"
    if ! render_config > "$tmp_cfg"; then
      rm -f "$tmp_cfg"
      echo "Error: Failed to write ${CONFIG_PATH}" >&2
      exit 1
    fi
    chmod 0644 "$tmp_cfg"
    mv -f "$tmp_cfg" "$CONFIG_PATH"
    echo "[+] Created ${CONFIG_PATH} (VM_UPDATE_TIMES=${VM_UPDATE_TIMES}, STEAM_UPDATE_INTERVAL_MIN=${STEAM_INTERVAL_MIN}, HOYO_UPDATE_INTERVAL_MIN=${HOYO_INTERVAL_MIN}, GARENA_SCHEDULE_MODE=${GARENA_MODE}, GARENA_UPDATE_TIMES=${GARENA_UPDATE_TIMES}, GARENA_UPDATE_INTERVAL_MIN=${GARENA_INTERVAL_MIN}, AUTO_REFRESH_CLONES=${AUTO_REFRESH_CLONES})."
    return 0
  fi

  if [[ "$VM_TIMES_EXPLICIT" == "true" || "$STEAM_INTERVAL_EXPLICIT" == "true" || "$HOYO_INTERVAL_EXPLICIT" == "true" || "$GARENA_MODE_EXPLICIT" == "true" || "$GARENA_TIMES_EXPLICIT" == "true" || "$GARENA_INTERVAL_EXPLICIT" == "true" || "$AUTO_REFRESH_EXPLICIT" == "true" ]]; then
    tmp_cfg="$(mktemp "${cfg_dir}/.${UNIT_PREFIX}.XXXXXX")"
    if ! upsert_config_keys "$CONFIG_PATH" "$tmp_cfg"; then
      rm -f "$tmp_cfg"
      echo "Error: Failed to update ${CONFIG_PATH}" >&2
      exit 1
    fi
    chmod 0644 "$tmp_cfg"
    mv -f "$tmp_cfg" "$CONFIG_PATH"
    local cur_vm cur_steam cur_hoyo cur_g_mode cur_g_times cur_g_int cur_refresh
    cur_vm="$(read_config_key "$CONFIG_PATH" "VM_UPDATE_TIMES" || true)"
    cur_steam="$(read_config_key "$CONFIG_PATH" "STEAM_UPDATE_INTERVAL_MIN" || true)"
    cur_hoyo="$(read_config_key "$CONFIG_PATH" "HOYO_UPDATE_INTERVAL_MIN" || true)"
    cur_g_mode="$(read_config_key "$CONFIG_PATH" "GARENA_SCHEDULE_MODE" || true)"
    cur_g_times="$(read_config_key "$CONFIG_PATH" "GARENA_UPDATE_TIMES" || true)"
    cur_g_int="$(read_config_key "$CONFIG_PATH" "GARENA_UPDATE_INTERVAL_MIN" || true)"
    cur_refresh="$(read_config_key "$CONFIG_PATH" "AUTO_REFRESH_CLONES" || true)"
    echo "[+] Updated ${CONFIG_PATH} (VM_UPDATE_TIMES=${cur_vm:-$VM_UPDATE_TIMES}, STEAM_UPDATE_INTERVAL_MIN=${cur_steam:-$STEAM_INTERVAL_MIN}, HOYO_UPDATE_INTERVAL_MIN=${cur_hoyo:-$HOYO_INTERVAL_MIN}, GARENA=${cur_g_mode:-$GARENA_MODE}:${cur_g_times:-$GARENA_UPDATE_TIMES}/${cur_g_int:-$GARENA_INTERVAL_MIN}m, AUTO_REFRESH_CLONES=${cur_refresh:-$AUTO_REFRESH_CLONES})."
    return 0
  fi

  local existing_val existing_vm
  existing_val="$(read_config_key "$CONFIG_PATH" "AUTO_REFRESH_CLONES" || true)"
  existing_vm="$(read_config_key "$CONFIG_PATH" "VM_UPDATE_TIMES" || read_config_key "$CONFIG_PATH" "UPDATE_TIMES" || true)"
  if [[ -n "$existing_val" ]]; then
    if ! normalize_bool "$existing_val" "$CONFIG_PATH" >/dev/null 2>&1; then
      echo "Warning: ${CONFIG_PATH} has invalid AUTO_REFRESH_CLONES='${existing_val}' (expected true/false)." >&2
    fi
    echo "[*] Kept existing ${CONFIG_PATH} (VM=${existing_vm:-$VM_UPDATE_TIMES}, STEAM=${STEAM_INTERVAL_MIN}m, HOYO=${HOYO_INTERVAL_MIN}m, AUTO_REFRESH_CLONES=${existing_val})."
  else
    echo "[*] Kept existing ${CONFIG_PATH} (VM=${existing_vm:-$VM_UPDATE_TIMES}, STEAM=${STEAM_INTERVAL_MIN}m, HOYO=${HOYO_INTERVAL_MIN}m, AUTO_REFRESH_CLONES unset; defaults to true)."
  fi
}

render_service() {
  local target="$1"
  local desc args
  local mem_high="512M"
  local mem_max="1024M"
  local mem_swap="256M"
  local tasks_max="128"
  local fco_backend=""
  case "$target" in
    vm)
      fco_backend="$("$PYTHON_BIN" "$COMMON" --get-env FCO_BACKEND 2>/dev/null || true)"
      if [[ "${fco_backend,,}" == "wine" ]]; then
        desc="NAS Game Auto-Updater (FC Online / Wine)"
        mem_high="1536M"
        mem_max="2560M"
        mem_swap="512M"
        tasks_max="256"
      else
        desc="NAS Game Auto-Updater (FC Online VM / tiny10)"
        mem_high="256M"
        mem_max="512M"
        mem_swap="128M"
        tasks_max="64"
      fi
      ;;
    steam)
      desc="NAS Game Auto-Updater (SteamLibrary)"
      mem_high="768M"
      mem_max="1536M"
      mem_swap="256M"
      tasks_max="128"
      ;;
    hoyo)
      desc="NAS Game Auto-Updater (HoYoPlay)"
      mem_high="512M"
      mem_max="1024M"
      mem_swap="256M"
      tasks_max="128"
      ;;
    garena)
      desc="NAS Game Auto-Updater (Garena GPipe / FC Online)"
      mem_high="512M"
      mem_max="1024M"
      mem_swap="256M"
      tasks_max="128"
      ;;
  esac
  args="$(target_args_for "$target")"

  cat <<EOF
[Unit]
Description=${desc}
After=network-online.target local-fs.target
Wants=network-online.target

[Service]
Type=oneshot
User=root
WorkingDirectory=${SCRIPT_DIR}
Environment="PYTHONDONTWRITEBYTECODE=1"
Environment="MALLOC_ARENA_MAX=2"
Environment="PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/games:/snap/bin"
EnvironmentFile=-${SCRIPT_DIR}/.env
EnvironmentFile=-${CONFIG_PATH}
ExecStart=${PYTHON_BIN} ${ORCHESTRATOR} ${args} --run-as ${RUN_AS_USER}${EXTRA_SUFFIX}
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=6
MemoryHigh=${mem_high}
MemoryMax=${mem_max}
MemorySwapMax=${mem_swap}
OOMPolicy=kill
OOMScoreAdjust=300
TasksMax=${tasks_max}
KillMode=mixed
TimeoutStartSec=infinity
TimeoutStopSec=120
StandardOutput=journal
StandardError=journal
EOF
}

precompile_python_bytecode() {
  local py_files=(
    "${SCRIPT_DIR}/nas_common.py"
    "${SCRIPT_DIR}/zfs_backend.py"
    "${SCRIPT_DIR}/clone_serving.py"
    "${SCRIPT_DIR}/update_all_games.py"
    "${SCRIPT_DIR}/refresh_clones.py"
    "${SCRIPT_DIR}/merge_clone_changes.py"
    "${SCRIPT_DIR}/win_redirects.py"
    "${SCRIPT_DIR}/ai_advisor.py"
    "${SCRIPT_DIR}/manage_games.py"
    "${SCRIPT_DIR}/steamcmd/update_steam_library.py"
    "${SCRIPT_DIR}/steamcmd/steam_store.py"
    "${SCRIPT_DIR}/hoyo_sophon/hoyo_nas_updater.py"
    "${SCRIPT_DIR}/fco/gpipe_client.py"
    "${SCRIPT_DIR}/fco/fco_gpipe_tui.py"
    "${SCRIPT_DIR}/wine/fco_update_wine.py"
    "${SCRIPT_DIR}/wine/wine_host_session.py"
  )
  local existing=()
  local f
  for f in "${py_files[@]}"; do
    [[ -f "$f" ]] && existing+=("$f")
  done
  [[ ${#existing[@]} -eq 0 ]] && return 0
  if [[ "${EUID:-$(id -u)}" -eq 0 && -n "${RUN_AS_USER:-}" && "$RUN_AS_USER" != "root" ]] && command -v runuser >/dev/null 2>&1; then
    runuser -u "$RUN_AS_USER" -- "$PYTHON_BIN" -m py_compile "${existing[@]}" 2>/dev/null || true
  elif [[ -w "$SCRIPT_DIR" ]]; then
    "$PYTHON_BIN" -m py_compile "${existing[@]}" 2>/dev/null || true
  fi
}

render_timer() {
  local target="$1"
  local desc=""
  local cal_lines=""
  local extra_timer_opts=""

  case "$target" in
    vm)
      desc="Run NAS VM (FC Online) Auto-Updater at ${VM_UPDATE_TIMES} local time"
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
        done < <("$PYTHON_BIN" "$COMMON" --systemd-calendar "$VM_UPDATE_TIMES")
      fi
      ;;
    steam)
      desc="Run NAS SteamLibrary Auto-Updater every ${STEAM_INTERVAL_MIN} minute(s)"
      cal_lines="OnCalendar=$("$PYTHON_BIN" "$COMMON" --systemd-interval-calendar "$STEAM_INTERVAL_MIN")"
      ;;
    hoyo)
      desc="Run NAS HoYoPlay Auto-Updater every ${HOYO_INTERVAL_MIN} minute(s)"
      cal_lines="OnCalendar=$("$PYTHON_BIN" "$COMMON" --systemd-interval-calendar "$HOYO_INTERVAL_MIN")"
      # Stagger HoYo timer relative to Steam so both do not launch simultaneously every interval
      extra_timer_opts="RandomizedDelaySec=45s"
      ;;
    garena)
      if [[ "$GARENA_MODE" == "daily" ]]; then
        desc="Run NAS Garena GPipe (FC Online) Auto-Updater at ${GARENA_UPDATE_TIMES} local time"
        local g_expr
        while IFS= read -r g_expr; do
          [[ -n "$g_expr" ]] || continue
          if [[ -n "$cal_lines" ]]; then
            cal_lines+=$'\n'
          fi
          cal_lines+="OnCalendar=${g_expr}"
        done < <("$PYTHON_BIN" "$COMMON" --systemd-calendar "$GARENA_UPDATE_TIMES")
      else
        desc="Run NAS Garena GPipe (FC Online) Auto-Updater every ${GARENA_INTERVAL_MIN} minute(s)"
        local g_line
        while IFS= read -r g_line; do
          [[ -n "$g_line" ]] || continue
          if [[ -n "$cal_lines" ]]; then
            cal_lines+=$'\n'
          fi
          cal_lines+="${g_line}"
        done < <("$PYTHON_BIN" "$COMMON" --systemd-custom-interval "$GARENA_INTERVAL_MIN")
        extra_timer_opts="RandomizedDelaySec=30s"
      fi
      ;;
  esac

  cat <<EOF
[Unit]
Description=${desc}

[Timer]
${cal_lines}
Persistent=false
AccuracySec=1min
EOF
  if [[ -n "$extra_timer_opts" ]]; then
    printf '%s\n' "$extra_timer_opts"
  fi
  cat <<EOF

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
  local t sched args
  for t in "${SELECTED_TARGETS[@]}"; do
    if [[ "$t" == "vm" && "$TARGETS_EXPLICIT" == "false" && "$ENABLE_VM" == "false" \
          && "$VM_TIMES_EXPLICIT" != "true" && "$USE_RAW_CRON_SCHEDULE" != "true" \
          && "$CLI_VM_TIMES_SET" != "true" ]]; then
      continue
    fi
    args="$(target_args_for "$t")"
    if [[ "$t" == "vm" ]]; then
      if [[ "$USE_RAW_CRON_SCHEDULE" == "true" ]]; then
        [[ -n "$cron_lines" ]] && cron_lines+=$'\n'
        cron_lines+="${RAW_CRON_SCHEDULE} PYTHONDONTWRITEBYTECODE=1 AUTO_REFRESH_CLONES=${cron_auto_refresh} ${q_py} ${q_orch} ${args} --run-as ${q_user}${extra_cron}"
      else
        while IFS= read -r sched; do
          [[ -n "$sched" ]] || continue
          [[ -n "$cron_lines" ]] && cron_lines+=$'\n'
          cron_lines+="${sched} PYTHONDONTWRITEBYTECODE=1 AUTO_REFRESH_CLONES=${cron_auto_refresh} ${q_py} ${q_orch} ${args} --run-as ${q_user}${extra_cron}"
        done < <("$PYTHON_BIN" "$COMMON" --cron-schedules "$VM_UPDATE_TIMES")
      fi
    elif [[ "$t" == "steam" ]]; then
      sched="$("$PYTHON_BIN" "$COMMON" --cron-interval "$STEAM_INTERVAL_MIN")"
      [[ -n "$cron_lines" ]] && cron_lines+=$'\n'
      cron_lines+="${sched} PYTHONDONTWRITEBYTECODE=1 AUTO_REFRESH_CLONES=${cron_auto_refresh} ${q_py} ${q_orch} ${args} --run-as ${q_user}${extra_cron}"
    elif [[ "$t" == "hoyo" ]]; then
      sched="$("$PYTHON_BIN" "$COMMON" --cron-interval "$HOYO_INTERVAL_MIN")"
      [[ -n "$cron_lines" ]] && cron_lines+=$'\n'
      cron_lines+="${sched} PYTHONDONTWRITEBYTECODE=1 AUTO_REFRESH_CLONES=${cron_auto_refresh} ${q_py} ${q_orch} ${args} --run-as ${q_user}${extra_cron}"
    elif [[ "$t" == "garena" ]]; then
      if [[ "$GARENA_MODE" == "daily" ]]; then
        while IFS= read -r sched; do
          [[ -n "$sched" ]] || continue
          [[ -n "$cron_lines" ]] && cron_lines+=$'\n'
          cron_lines+="${sched} PYTHONDONTWRITEBYTECODE=1 AUTO_REFRESH_CLONES=${cron_auto_refresh} ${q_py} ${q_orch} ${args} --run-as ${q_user}${extra_cron}"
        done < <("$PYTHON_BIN" "$COMMON" --cron-schedules "$GARENA_UPDATE_TIMES")
      else
        sched="$("$PYTHON_BIN" "$COMMON" --cron-custom-interval "$GARENA_INTERVAL_MIN")"
        [[ -n "$cron_lines" ]] && cron_lines+=$'\n'
        cron_lines+="${sched} PYTHONDONTWRITEBYTECODE=1 AUTO_REFRESH_CLONES=${cron_auto_refresh} ${q_py} ${q_orch} ${args} --run-as ${q_user}${extra_cron}"
      fi
    fi
  done

  local garena_desc
  if [[ "$GARENA_MODE" == "daily" ]]; then
    garena_desc="daily ${GARENA_UPDATE_TIMES}"
  else
    garena_desc="every ${GARENA_INTERVAL_MIN}m"
  fi
  cat <<EOF
${BEGIN_MARK}
# Split NAS updater schedules: VM (${VM_UPDATE_TIMES}), Steam (every ${STEAM_INTERVAL_MIN}m), HoYo (every ${HOYO_INTERVAL_MIN}m), Garena (${garena_desc})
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

remove_legacy_units() {
  if [[ -f "$LEGACY_TIMER_PATH" || -f "$LEGACY_SERVICE_PATH" ]]; then
    ensure_path_writable "$LEGACY_SERVICE_PATH"
    ensure_path_writable "$LEGACY_TIMER_PATH"
    systemctl disable --now "${UNIT_PREFIX}.timer" 2>/dev/null || true
    rm -f "$LEGACY_SERVICE_PATH" "$LEGACY_TIMER_PATH"
    echo "[*] Migrated and removed legacy ${UNIT_PREFIX}.service and ${UNIT_PREFIX}.timer."
    return 0
  fi
  return 1
}

if [[ "$MODE" == "print" ]]; then
  if [[ "$BACKEND" == "systemd" ]]; then
    echo "# --- ${CONFIG_PATH} ---"
    render_config
    for t in "${SELECTED_TARGETS[@]}"; do
      echo ""
      echo "# --- $(service_path_for "$t") ---"
      render_service "$t"
      echo ""
      echo "# --- $(timer_path_for "$t") ---"
      render_timer "$t"
    done
  else
    render_cron_block
  fi
  exit 0
fi

if [[ "$MODE" == "show-schedule" ]]; then
  echo "Configured schedules (local):"
  echo "  VM (FC Online): ${VM_UPDATE_TIMES} (source: ${VM_SOURCE})"
  if [[ "$USE_RAW_ON_CALENDAR" == "true" ]]; then
    echo "    OnCalendar=${RAW_ON_CALENDAR}"
  else
    while IFS= read -r expr; do
      [[ -n "$expr" ]] && echo "    OnCalendar=${expr}"
    done < <("$PYTHON_BIN" "$COMMON" --systemd-calendar "$VM_UPDATE_TIMES")
  fi
  if [[ "$USE_RAW_CRON_SCHEDULE" == "true" ]]; then
    echo "    Cron: ${RAW_CRON_SCHEDULE}"
  else
    while IFS= read -r sched; do
      [[ -n "$sched" ]] && echo "    Cron: ${sched}"
    done < <("$PYTHON_BIN" "$COMMON" --cron-schedules "$VM_UPDATE_TIMES")
  fi

  echo "  SteamLibrary:   every ${STEAM_INTERVAL_MIN} minute(s) (source: ${STEAM_SOURCE})"
  echo "    OnCalendar=$("$PYTHON_BIN" "$COMMON" --systemd-interval-calendar "$STEAM_INTERVAL_MIN")"
  echo "    Cron: $("$PYTHON_BIN" "$COMMON" --cron-interval "$STEAM_INTERVAL_MIN")"

  echo "  HoYoPlay:       every ${HOYO_INTERVAL_MIN} minute(s) (source: ${HOYO_SOURCE})"
  echo "    OnCalendar=$("$PYTHON_BIN" "$COMMON" --systemd-interval-calendar "$HOYO_INTERVAL_MIN")"
  echo "    Cron: $("$PYTHON_BIN" "$COMMON" --cron-interval "$HOYO_INTERVAL_MIN")"

  if [[ "$GARENA_MODE" == "daily" ]]; then
    echo "  Garena GPipe:   daily at ${GARENA_UPDATE_TIMES} (source: ${GARENA_SOURCE})"
    while IFS= read -r expr; do
      [[ -n "$expr" ]] && echo "    OnCalendar=${expr}"
    done < <("$PYTHON_BIN" "$COMMON" --systemd-calendar "$GARENA_UPDATE_TIMES")
    while IFS= read -r sched; do
      [[ -n "$sched" ]] && echo "    Cron: ${sched}"
    done < <("$PYTHON_BIN" "$COMMON" --cron-schedules "$GARENA_UPDATE_TIMES")
  else
    echo "  Garena GPipe:   every ${GARENA_INTERVAL_MIN} minute(s) (source: ${GARENA_SOURCE})"
    while IFS= read -r line; do
      [[ -n "$line" ]] && echo "    ${line}"
    done < <("$PYTHON_BIN" "$COMMON" --systemd-custom-interval "$GARENA_INTERVAL_MIN")
    echo "    Cron: $("$PYTHON_BIN" "$COMMON" --cron-custom-interval "$GARENA_INTERVAL_MIN")"
  fi

  if command -v systemctl >/dev/null 2>&1; then
    local_any_timer="false"
    for t in "${ALL_TARGETS[@]}"; do
      if [[ -f "$(timer_path_for "$t")" ]]; then
        local_any_timer="true"
        break
      fi
    done
    if [[ "$local_any_timer" == "true" ]]; then
      echo ""
      echo "Systemd timer status:"
      systemctl list-timers "${UNIT_PREFIX}-*.timer" --no-pager || true
    fi
  fi
  exit 0
fi

if [[ "$MODE" == "config-only" ]]; then
  ensure_path_writable "$CONFIG_PATH"
  sync_config_file
  for t in "${SELECTED_TARGETS[@]}"; do
    svc="$(service_path_for "$t")"
    if [[ -f "$svc" ]] && ! grep -q 'EnvironmentFile=' "$svc" 2>/dev/null; then
      echo "Warning: ${svc} does not reference EnvironmentFile=. Run 'sudo $0' once to update systemd units." >&2
    fi
  done
  if [[ "$VM_TIMES_EXPLICIT" == "true" || "$STEAM_INTERVAL_EXPLICIT" == "true" || "$HOYO_INTERVAL_EXPLICIT" == "true" || "$GARENA_MODE_EXPLICIT" == "true" || "$GARENA_TIMES_EXPLICIT" == "true" || "$GARENA_INTERVAL_EXPLICIT" == "true" ]]; then
    echo "[*] Note: Schedule settings in ${CONFIG_PATH} updated. Apply to systemd timers anytime with: sudo $0 --update-schedule"
  else
    echo "[*] Changes take effect on the next scheduled or manual ${UNIT_PREFIX}-*.service run (no daemon-reload required)."
  fi
  exit 0
fi

if [[ "$BACKEND" == "systemd" ]]; then
  if [[ "$MODE" == "remove" ]]; then
    removed_any="false"
    for t in "${SELECTED_TARGETS[@]}"; do
      svc="$(service_path_for "$t")"
      tmr="$(timer_path_for "$t")"
      unit="$(unit_name_for "$t")"
      ensure_path_writable "$svc"
      ensure_path_writable "$tmr"
      if [[ -f "$svc" || -f "$tmr" ]]; then
        removed_any="true"
      fi
      systemctl disable --now "${unit}.timer" 2>/dev/null || true
      rm -f "$svc" "$tmr"
      echo "[+] Removed ${unit}.service and ${unit}.timer."
    done
    if remove_legacy_units; then
      removed_any="true"
    fi
    systemctl daemon-reload
    if [[ -f "$CONFIG_PATH" ]]; then
      echo "[*] Kept config file ${CONFIG_PATH} (remove manually if no longer needed)."
    fi
    exit 0
  fi

  if [[ "$MODE" == "update-schedule" ]]; then
    installed_targets=()
    for t in "${SELECTED_TARGETS[@]}"; do
      if [[ -f "$(timer_path_for "$t")" ]]; then
        installed_targets+=("$t")
      fi
    done
    if [[ ${#installed_targets[@]} -eq 0 ]]; then
      echo "Error: No selected timer units are installed in ${SYSTEMD_DIR} yet. Run 'sudo $0' first." >&2
      exit 1
    fi

    ensure_path_writable "$CONFIG_PATH"
    for t in "${installed_targets[@]}"; do
      ensure_path_writable "$(timer_path_for "$t")"
    done
    sync_config_file

    for t in "${installed_targets[@]}"; do
      tmr="$(timer_path_for "$t")"
      tmp_tmr="$(mktemp "$(dirname "$tmr")/.$(basename "$tmr").XXXXXX")"
      if ! render_timer "$t" > "$tmp_tmr"; then
        rm -f "$tmp_tmr"
        echo "Error: Failed to write ${tmr}" >&2
        exit 1
      fi
      chmod 0644 "$tmp_tmr"
      mv -f "$tmp_tmr" "$tmr"
    done
    systemctl daemon-reload

    for t in "${installed_targets[@]}"; do
      unit="$(unit_name_for "$t")"
      if systemctl is-enabled --quiet "${unit}.timer" 2>/dev/null || systemctl is-active --quiet "${unit}.timer" 2>/dev/null; then
        systemctl restart "${unit}.timer"
      fi
    done

    echo "[+] Updated timer schedule(s) for: ${installed_targets[*]}."
    systemctl list-timers "${UNIT_PREFIX}-*.timer" --no-pager || true
    exit 0
  fi

  # MODE == "install"
  ensure_path_writable "$CONFIG_PATH"
  for t in "${SELECTED_TARGETS[@]}"; do
    ensure_path_writable "$(service_path_for "$t")"
    ensure_path_writable "$(timer_path_for "$t")"
  done
  make_executable_if_writable "$ORCHESTRATOR" "$COMMON" "$SERVING" "$REFRESHER"
  precompile_python_bytecode
  sync_config_file

  mkdir -p "$SYSTEMD_DIR"
  remove_legacy_units || true

  was_active_list=()
  for t in "${SELECTED_TARGETS[@]}"; do
    unit="$(unit_name_for "$t")"
    if systemctl is-active --quiet "${unit}.timer" 2>/dev/null; then
      was_active_list+=("$t")
    fi
    svc="$(service_path_for "$t")"
    tmr="$(timer_path_for "$t")"
    tmp_svc="$(mktemp "$(dirname "$svc")/.$(basename "$svc").XXXXXX")"
    tmp_tmr="$(mktemp "$(dirname "$tmr")/.$(basename "$tmr").XXXXXX")"
    if ! render_service "$t" > "$tmp_svc" || ! render_timer "$t" > "$tmp_tmr"; then
      rm -f "$tmp_svc" "$tmp_tmr"
      echo "Error: Failed to write systemd unit files for target '${t}'" >&2
      exit 1
    fi
    chmod 0644 "$tmp_svc" "$tmp_tmr"
    mv -f "$tmp_svc" "$svc"
    mv -f "$tmp_tmr" "$tmr"
  done

  systemctl daemon-reload
  enabled_targets=()
  disabled_targets=()
  for t in "${SELECTED_TARGETS[@]}"; do
    unit="$(unit_name_for "$t")"
    if [[ "$t" == "vm" && "$TARGETS_EXPLICIT" == "false" && "$ENABLE_VM" == "false" ]]; then
      systemctl disable --now "${unit}.timer" 2>/dev/null || true
      disabled_targets+=("$t")
      continue
    fi
    systemctl enable --now "${unit}.timer"
    enabled_targets+=("$t")
    for active_t in "${was_active_list[@]+"${was_active_list[@]}"}"; do
      if [[ "$active_t" == "$t" ]]; then
        systemctl restart "${unit}.timer"
        break
      fi
    done
  done

  echo "[+] Installed unit files for: ${SELECTED_TARGETS[*]}."
  if [[ ${#enabled_targets[@]} -gt 0 ]]; then
    echo "[+] Enabled timers for: ${enabled_targets[*]}."
  fi
  if [[ ${#disabled_targets[@]} -gt 0 ]]; then
    echo "[*] Disabled legacy timer(s) by default: ${disabled_targets[*]} (using native Garena GPipe instead; pass --enable-vm or --targets vm to re-enable)."
  fi
  echo "[*] Config file:     ${CONFIG_PATH}"
  echo "[*] Steam interval:  every ${STEAM_INTERVAL_MIN} minute(s)"
  echo "[*] HoYo interval:   every ${HOYO_INTERVAL_MIN} minute(s)"
  if [[ "$GARENA_MODE" == "daily" ]]; then
    echo "[*] Garena schedule: daily at ${GARENA_UPDATE_TIMES} local time"
  else
    echo "[*] Garena schedule: every ${GARENA_INTERVAL_MIN} minute(s)"
  fi
  echo "[*] VM schedule:     ${VM_UPDATE_TIMES} local time (disabled by default)"
  echo "[*] Verify NAS timezone with: timedatectl"
  echo "[*] Next scheduled runs:"
  systemctl list-timers "${UNIT_PREFIX}-*.timer" --no-pager || true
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
  UPDATED="$("$PYTHON_BIN" -c '
import sys
begin, end = sys.argv[1], sys.argv[2]
remove_targets = set(sys.argv[3].split())
all_targets = {"vm", "steam", "hoyo", "garena"}
def classify(line: str) -> str | None:
    if "--log-prefix vm-update" in line or ("--skip-hoyo" in line and "--skip-steam" in line and "--skip-garena" in line):
        return "vm"
    if "--log-prefix steam-update" in line or ("--skip-hoyo" in line and "--skip-fco" in line and "--skip-garena" in line):
        return "steam"
    if "--log-prefix hoyo-update" in line or ("--skip-steam" in line and "--skip-fco" in line and "--skip-garena" in line):
        return "hoyo"
    if "--log-prefix garena-update" in line or ("--skip-hoyo" in line and "--skip-steam" in line and "--skip-fco" in line):
        return "garena"
    return None
lines = sys.stdin.read().splitlines()
out = []
inside = False
block_lines = []
for ln in lines:
    if ln == begin:
        inside = True
        block_lines = []
        continue
    if ln == end and inside:
        inside = False
        if not all_targets.issubset(remove_targets):
            kept = []
            for bl in block_lines:
                if bl.startswith("#"):
                    kept.append(bl)
                    continue
                tgt = classify(bl)
                if tgt is None or tgt not in remove_targets:
                    kept.append(bl)
            if any(not x.startswith("#") and x.strip() for x in kept):
                out.append(begin)
                out.extend(kept)
                out.append(end)
        continue
    if inside:
        block_lines.append(ln)
    else:
        out.append(ln)
while out and not out[-1].strip():
    out.pop()
if out:
    print("\n".join(out))
' "$BEGIN_MARK" "$END_MARK" "${SELECTED_TARGETS[*]}" <<<"$CURRENT")"
  if [[ -z "${UPDATED//[[:space:]]/}" ]]; then
    crontab -r 2>/dev/null || true
  else
    printf '%s\n' "$UPDATED" | crontab -
  fi
  echo "[+] Removed ${UNIT_PREFIX} entry (${SELECTED_TARGETS[*]}) from root crontab."
  exit 0
fi

CURRENT="$(crontab -l 2>/dev/null || true)"
if [[ "$MODE" == "update-schedule" && "$AUTO_REFRESH_EXPLICIT" == "false" ]]; then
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
NEW_BLOCK="$(render_cron_block)"
BLOCK="$("$PYTHON_BIN" -c '
import re, sys
begin, end = sys.argv[1], sys.argv[2]
mode = sys.argv[3]
selected = set(sys.argv[4].split())
vm_exp = sys.argv[5] == "true"
steam_exp = sys.argv[6] == "true"
hoyo_exp = sys.argv[7] == "true"
garena_exp = sys.argv[8] == "true"
auto_exp = sys.argv[9] == "true"
auto_val = sys.argv[10]
current_text = sys.argv[11]
new_block_text = sys.argv[12]

def classify(line: str) -> str | None:
    if "--log-prefix vm-update" in line or ("--skip-hoyo" in line and "--skip-steam" in line and "--skip-garena" in line):
        return "vm"
    if "--log-prefix steam-update" in line or ("--skip-hoyo" in line and "--skip-fco" in line and "--skip-garena" in line):
        return "steam"
    if "--log-prefix hoyo-update" in line or ("--skip-steam" in line and "--skip-fco" in line and "--skip-garena" in line):
        return "hoyo"
    if "--log-prefix garena-update" in line or ("--skip-hoyo" in line and "--skip-steam" in line and "--skip-fco" in line):
        return "garena"
    return None

def parse_block(text: str) -> tuple[dict[str, list[str]], list[str]]:
    by_t: dict[str, list[str]] = {"vm": [], "steam": [], "hoyo": [], "garena": []}
    other: list[str] = []
    inside = False
    for ln in text.splitlines():
        if ln == begin:
            inside = True
            continue
        if ln == end:
            inside = False
            continue
        if inside:
            if not ln.strip() or ln.startswith("#"):
                continue
            t = classify(ln)
            if t:
                by_t[t].append(ln)
            else:
                other.append(ln)
    return by_t, other

old_by_t, old_other = parse_block(current_text)
new_by_t, _ = parse_block(new_block_text)

explicit_map = {"vm": vm_exp, "steam": steam_exp, "hoyo": hoyo_exp, "garena": garena_exp}
final_lines: list[str] = []
for t in ("vm", "steam", "hoyo", "garena"):
    if t in selected:
        if mode == "update-schedule" and not explicit_map[t] and old_by_t[t]:
            lines_t = old_by_t[t]
            if auto_exp:
                lines_t = [
                    re.sub(r"AUTO_REFRESH_CLONES=(true|false)", f"AUTO_REFRESH_CLONES={auto_val}", ln)
                    for ln in lines_t
                ]
            final_lines.extend(lines_t)
        else:
            final_lines.extend(new_by_t[t])
    elif old_by_t[t]:
        final_lines.extend(old_by_t[t])
final_lines.extend(old_other)

header = next(
    (ln for ln in new_block_text.splitlines() if ln.startswith("# Split NAS updater schedules:")),
    "# Split NAS updater schedules",
)
print(begin)
print(header)
for ln in final_lines:
    print(ln)
print(end)
' "$BEGIN_MARK" "$END_MARK" "$MODE" "${SELECTED_TARGETS[*]}" \
  "$( [[ "$VM_TIMES_EXPLICIT" == "true" || "$USE_RAW_CRON_SCHEDULE" == "true" ]] && echo true || echo false )" \
  "$STEAM_INTERVAL_EXPLICIT" "$HOYO_INTERVAL_EXPLICIT" \
  "$( [[ "$GARENA_MODE_EXPLICIT" == "true" || "$GARENA_TIMES_EXPLICIT" == "true" || "$GARENA_INTERVAL_EXPLICIT" == "true" ]] && echo true || echo false )" \
  "$AUTO_REFRESH_EXPLICIT" "$AUTO_REFRESH_CLONES" "$CURRENT" "$NEW_BLOCK")"
CLEANED="$(printf '%s\n' "$CURRENT" | strip_cron_block | trim_trailing_blanks)"
if [[ -n "${CLEANED//[[:space:]]/}" ]]; then
  printf '%s\n\n%s\n' "$CLEANED" "$BLOCK" | crontab -
else
  printf '%s\n' "$BLOCK" | crontab -
fi
if [[ "$MODE" == "update-schedule" ]]; then
  echo "[+] Updated ${UNIT_PREFIX} root crontab schedule."
else
  echo "[+] Installed ${UNIT_PREFIX} entries into root crontab."
fi
printf '%s\n' "$BLOCK"
