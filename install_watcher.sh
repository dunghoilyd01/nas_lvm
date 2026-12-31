#!/usr/bin/env bash
# Install, configure, preview, or remove the systemd service for the NAS iSCSI Clone Disconnect Watcher.
# Automatically refreshes an LVM thin clone (lv_game_pc1..3) after its iSCSI client disconnects
# for DISCONNECT_DELAY_SEC seconds (default: 5 seconds).
#
# Usage:
#   sudo ./install_watcher.sh                               # Install & enable nas-clone-watcher.service
#   sudo ./install_watcher.sh --disconnect-delay 8          # Install with custom 8s disconnect delay
#   sudo ./install_watcher.sh --config-only --disconnect-delay 10
#                                                           # Update disconnect timing after install & restart if active
#   sudo ./install_watcher.sh --no-enable                   # Install unit & config without enabling
#   ./install_watcher.sh --print                            # Preview generated config & systemd unit file
#   sudo ./install_watcher.sh --remove                      # Disable & remove nas-clone-watcher.service
#
# Manage anytime with systemd:
#   sudo systemctl enable --now nas-clone-watcher.service
#   sudo systemctl disable --now nas-clone-watcher.service
#   sudo systemctl status nas-clone-watcher.service
#   journalctl -u nas-clone-watcher.service -f
#
# Optional environment overrides:
#   RUN_AS_USER=""                                          # Non-root user passed to refresh_clones.py (defaults to .env NAS_RUN_AS_USER / auto-detected)
#   DISCONNECT_DELAY_SEC="5"                                # Seconds disconnected before refreshing clone (alias: DEBOUNCE_SEC)
#   POLL_INTERVAL_SEC="2"                                   # Seconds between iSCSI session checks (alias: POLL_INTERVAL)
#   LOCK_RETRY_SEC="15"                                     # Seconds between retries if shared lock is busy
#   WATCH_CLONES="lv_game_pc1,lv_game_pc2,lv_game_pc3"      # Comma-separated clone LV names to watch
#   CONFIG_PATH="/etc/default/nas-clone-watcher"            # Systemd EnvironmentFile path
#   EXTRA_ARGS=""                                           # Extra flags passed to watch_clones.py

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WATCHER="${SCRIPT_DIR}/watch_clones.py"
REFRESHER="${SCRIPT_DIR}/refresh_clones.py"
SERVING="${SCRIPT_DIR}/clone_serving.py"
COMMON="${SCRIPT_DIR}/nas_common.py"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || echo /usr/bin/python3)}"
UNIT_NAME="nas-clone-watcher"
SERVICE_PATH="${SERVICE_PATH:-/etc/systemd/system/${UNIT_NAME}.service}"
CONFIG_PATH="${CONFIG_PATH:-/etc/default/${UNIT_NAME}}"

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

validate_number() {
  local raw="$1"
  local label="$2"
  local mode="$3" # "nonneg" or "pos"
  if ! "$PYTHON_BIN" - "$raw" "$label" "$mode" <<'PY'
import math, sys
raw, label, mode = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    val = float(raw)
except ValueError:
    print(f"Error: Invalid number for {label}: '{raw}'.", file=sys.stderr)
    sys.exit(1)
if not math.isfinite(val):
    print(f"Error: Invalid number for {label}: '{raw}'.", file=sys.stderr)
    sys.exit(1)
if mode == "pos" and val <= 0:
    print(f"Error: {label} must be > 0 (got '{raw}').", file=sys.stderr)
    sys.exit(1)
if mode == "nonneg" and val < 0:
    print(f"Error: {label} must be >= 0 (got '{raw}').", file=sys.stderr)
    sys.exit(1)
PY
  then
    exit 1
  fi
}

validate_clones_csv() {
  local raw="$1"
  if [[ "$raw" == *$'\n'* || "$raw" == *$'\r'* ]]; then
    echo "Error: --clones / WATCH_CLONES must not contain newlines." >&2
    exit 1
  fi
  local cleaned
  cleaned="$(printf '%s' "$raw" | tr -d ' \t')"
  if [[ -z "${cleaned//,/}" ]]; then
    echo "Error: --clones / WATCH_CLONES must specify at least one clone LV name (or 'none')." >&2
    exit 1
  fi
  if [[ "${cleaned,,}" == "none" ]]; then
    return 0
  fi
  local -a items=()
  local item
  IFS=',' read -r -a items <<< "$cleaned"
  for item in "${items[@]}"; do
    [[ -n "$item" ]] || continue
    if [[ ! "$item" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]*$ ]]; then
      echo "Error: Invalid clone LV name '${item}' in WATCH_CLONES." >&2
      exit 1
    fi
  done
}

DISCONNECT_DELAY_EXPLICIT="false"
if [[ -n "${DISCONNECT_DELAY_SEC:-}" ]]; then
  validate_number "$DISCONNECT_DELAY_SEC" "DISCONNECT_DELAY_SEC" "nonneg"
  DISCONNECT_DELAY_EXPLICIT="true"
elif [[ -n "${DEBOUNCE_SEC:-}" ]]; then
  DISCONNECT_DELAY_SEC="$DEBOUNCE_SEC"
  validate_number "$DISCONNECT_DELAY_SEC" "DEBOUNCE_SEC" "nonneg"
  DISCONNECT_DELAY_EXPLICIT="true"
else
  DISCONNECT_DELAY_SEC="5"
fi

POLL_INTERVAL_EXPLICIT="false"
if [[ -n "${POLL_INTERVAL_SEC:-}" ]]; then
  validate_number "$POLL_INTERVAL_SEC" "POLL_INTERVAL_SEC" "pos"
  POLL_INTERVAL_EXPLICIT="true"
elif [[ -n "${POLL_INTERVAL:-}" ]]; then
  POLL_INTERVAL_SEC="$POLL_INTERVAL"
  validate_number "$POLL_INTERVAL_SEC" "POLL_INTERVAL" "pos"
  POLL_INTERVAL_EXPLICIT="true"
else
  POLL_INTERVAL_SEC="2"
fi

LOCK_RETRY_EXPLICIT="false"
if [[ -n "${LOCK_RETRY_SEC:-}" ]]; then
  validate_number "$LOCK_RETRY_SEC" "LOCK_RETRY_SEC" "pos"
  LOCK_RETRY_EXPLICIT="true"
else
  LOCK_RETRY_SEC="15"
fi

WATCH_CLONES_EXPLICIT="false"
if [[ -n "${WATCH_CLONES:-}" ]]; then
  validate_clones_csv "$WATCH_CLONES"
  WATCH_CLONES_EXPLICIT="true"
else
  ENV_NAS_CLONES="$("$PYTHON_BIN" "$COMMON" --get-env NAS_CLONES 2>/dev/null || true)"
  if [[ -n "$ENV_NAS_CLONES" ]]; then
    validate_clones_csv "$ENV_NAS_CLONES"
    WATCH_CLONES="$ENV_NAS_CLONES"
  else
    WATCH_CLONES="lv_game_pc1,lv_game_pc2,lv_game_pc3"
  fi
fi

MODE=""
ENABLE_NOW="true"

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
    --config-only|--update-config)
      if [[ -n "$MODE" && "$MODE" != "config-only" ]]; then
        echo "Error: Cannot combine '$1' with '--${MODE}'." >&2
        exit 1
      fi
      MODE="config-only"
      shift
      ;;
    --no-enable)
      ENABLE_NOW="false"
      shift
      ;;
    --disconnect-delay|--debounce)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires a number of seconds." >&2
        exit 1
      fi
      validate_number "$2" "$1" "nonneg"
      DISCONNECT_DELAY_SEC="$2"
      DISCONNECT_DELAY_EXPLICIT="true"
      shift 2
      ;;
    --disconnect-delay=*|--debounce=*)
      val="${1#*=}"
      validate_number "$val" "${1%%=*}" "nonneg"
      DISCONNECT_DELAY_SEC="$val"
      DISCONNECT_DELAY_EXPLICIT="true"
      shift
      ;;
    --poll-interval)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires a number of seconds." >&2
        exit 1
      fi
      validate_number "$2" "$1" "pos"
      POLL_INTERVAL_SEC="$2"
      POLL_INTERVAL_EXPLICIT="true"
      shift 2
      ;;
    --poll-interval=*)
      val="${1#*=}"
      validate_number "$val" "--poll-interval" "pos"
      POLL_INTERVAL_SEC="$val"
      POLL_INTERVAL_EXPLICIT="true"
      shift
      ;;
    --lock-retry-interval)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires a number of seconds." >&2
        exit 1
      fi
      validate_number "$2" "$1" "pos"
      LOCK_RETRY_SEC="$2"
      LOCK_RETRY_EXPLICIT="true"
      shift 2
      ;;
    --lock-retry-interval=*)
      val="${1#*=}"
      validate_number "$val" "--lock-retry-interval" "pos"
      LOCK_RETRY_SEC="$val"
      LOCK_RETRY_EXPLICIT="true"
      shift
      ;;
    --clones)
      if [[ $# -lt 2 ]]; then
        echo "Error: Option '$1' requires a comma-separated list of LV names." >&2
        exit 1
      fi
      validate_clones_csv "$2"
      WATCH_CLONES="$2"
      WATCH_CLONES_EXPLICIT="true"
      shift 2
      ;;
    --clones=*)
      val="${1#*=}"
      validate_clones_csv "$val"
      WATCH_CLONES="$val"
      WATCH_CLONES_EXPLICIT="true"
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

for required_script in "$WATCHER" "$REFRESHER" "$SERVING" "$COMMON"; do
  if [[ ! -f "$required_script" ]]; then
    echo "Error: Required script not found at ${required_script}" >&2
    exit 1
  fi
done

EXTRA_SUFFIX=""
if [[ -n "$EXTRA_ARGS" ]]; then
  EXTRA_SUFFIX=" ${EXTRA_ARGS}"
fi

render_config() {
  cat <<EOF
# Configuration for ${UNIT_NAME}.service
# Loaded automatically via EnvironmentFile=-${CONFIG_PATH}.
# Clones start IDLE by default; after a client disconnects for DISCONNECT_DELAY_SEC
# seconds, watch_clones.py invokes refresh_clones.py for that clone.

DISCONNECT_DELAY_SEC=${DISCONNECT_DELAY_SEC}
POLL_INTERVAL_SEC=${POLL_INTERVAL_SEC}
LOCK_RETRY_SEC=${LOCK_RETRY_SEC}
WATCH_CLONES=${WATCH_CLONES}
EOF
}

upsert_config_keys() {
  local file="$1"
  local tmp_cfg="$2"
  "$PYTHON_BIN" - "$file" "$tmp_cfg" \
    "DISCONNECT_DELAY_SEC:${DISCONNECT_DELAY_EXPLICIT}:${DISCONNECT_DELAY_SEC}" \
    "POLL_INTERVAL_SEC:${POLL_INTERVAL_EXPLICIT}:${POLL_INTERVAL_SEC}" \
    "LOCK_RETRY_SEC:${LOCK_RETRY_EXPLICIT}:${LOCK_RETRY_SEC}" \
    "WATCH_CLONES:${WATCH_CLONES_EXPLICIT}:${WATCH_CLONES}" <<'PY'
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
    echo "[+] Created ${CONFIG_PATH} (DISCONNECT_DELAY_SEC=${DISCONNECT_DELAY_SEC}, POLL_INTERVAL_SEC=${POLL_INTERVAL_SEC})."
    return 0
  fi

  if [[ "$DISCONNECT_DELAY_EXPLICIT" == "true" || "$POLL_INTERVAL_EXPLICIT" == "true" || "$LOCK_RETRY_EXPLICIT" == "true" || "$WATCH_CLONES_EXPLICIT" == "true" ]]; then
    tmp_cfg="$(mktemp "${cfg_dir}/.${UNIT_NAME}.XXXXXX")"
    if ! upsert_config_keys "$CONFIG_PATH" "$tmp_cfg"; then
      rm -f "$tmp_cfg"
      echo "Error: Failed to update ${CONFIG_PATH}" >&2
      exit 1
    fi
    chmod 0644 "$tmp_cfg"
    mv -f "$tmp_cfg" "$CONFIG_PATH"
    local cur_delay
    cur_delay="$(read_config_key "$CONFIG_PATH" "DISCONNECT_DELAY_SEC" || true)"
    echo "[+] Updated ${CONFIG_PATH} (DISCONNECT_DELAY_SEC=${cur_delay:-$DISCONNECT_DELAY_SEC})."
    return 0
  fi

  local existing_delay
  existing_delay="$(read_config_key "$CONFIG_PATH" "DISCONNECT_DELAY_SEC" || true)"
  if [[ -n "$existing_delay" ]]; then
    echo "[*] Kept existing ${CONFIG_PATH} (DISCONNECT_DELAY_SEC=${existing_delay})."
  else
    echo "[*] Kept existing ${CONFIG_PATH} (DISCONNECT_DELAY_SEC unset; defaults to ${DISCONNECT_DELAY_SEC})."
  fi
}

render_service() {
  cat <<EOF
[Unit]
Description=NAS iSCSI Clone Disconnect Watcher (Auto-Refresh Idle Clones on Client Disconnect)
After=network-online.target local-fs.target zfs-import.target zfs-volumes.target rtslib-fb-targetctl.service target.service
Wants=network-online.target
StartLimitIntervalSec=120
StartLimitBurst=5

[Service]
Type=simple
User=root
WorkingDirectory=${SCRIPT_DIR}
Environment="PYTHONDONTWRITEBYTECODE=1"
Environment="MALLOC_ARENA_MAX=2"
Environment="PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/usr/games:/snap/bin"
EnvironmentFile=-${SCRIPT_DIR}/.env
EnvironmentFile=-${CONFIG_PATH}
ExecStart=${PYTHON_BIN} ${WATCHER} --run-as ${RUN_AS_USER}${EXTRA_SUFFIX}
Nice=5
IOSchedulingClass=best-effort
IOSchedulingPriority=6
MemoryHigh=256M
MemoryMax=512M
MemorySwapMax=128M
OOMPolicy=kill
OOMScoreAdjust=200
TasksMax=64
KillMode=mixed
TimeoutStopSec=120
Restart=on-failure
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF
}

precompile_python_bytecode() {
  # Precompile .pyc files as RUN_AS_USER so root systemd runs (with PYTHONDONTWRITEBYTECODE=1)
  # avoid AST-compiling ~20k lines into heap on startup without creating root-owned __pycache__.
  local py_files=(
    "${SCRIPT_DIR}/nas_common.py"
    "${SCRIPT_DIR}/zfs_backend.py"
    "${SCRIPT_DIR}/clone_serving.py"
    "${SCRIPT_DIR}/merge_clone_changes.py"
    "${SCRIPT_DIR}/watch_clones.py"
    "${SCRIPT_DIR}/refresh_clones.py"
    "${SCRIPT_DIR}/maintenance_mount.py"
    "${SCRIPT_DIR}/win_redirects.py"
    "${SCRIPT_DIR}/ai_advisor.py"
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

make_executable_if_writable() {
  local f
  for f in "$@"; do
    if [[ ! -x "$f" && -w "$f" ]]; then
      chmod +x "$f"
    fi
  done
}

if [[ "$MODE" == "print" ]]; then
  echo "# --- ${CONFIG_PATH} ---"
  render_config
  echo ""
  echo "# --- ${SERVICE_PATH} ---"
  render_service
  exit 0
fi

if [[ "$MODE" == "config-only" ]]; then
  ensure_path_writable "$CONFIG_PATH"
  sync_config_file
  if [[ -f "$SERVICE_PATH" ]] && ! grep -q 'EnvironmentFile=' "$SERVICE_PATH" 2>/dev/null; then
    echo "Warning: ${SERVICE_PATH} does not reference EnvironmentFile=. Run 'sudo $0' once to update the systemd unit." >&2
  fi
  if command -v systemctl >/dev/null 2>&1; then
    local_ctl="$(command -v systemctl)"
    if [[ "${EUID:-$(id -u)}" -eq 0 ]] || [[ "$local_ctl" != /usr/* && "$local_ctl" != /bin/* ]]; then
      if systemctl is-active --quiet "${UNIT_NAME}.service" 2>/dev/null; then
        systemctl restart "${UNIT_NAME}.service"
        echo "[+] Restarted ${UNIT_NAME}.service so updated settings take effect immediately."
      else
        echo "[*] ${UNIT_NAME}.service is not currently active; updated ${CONFIG_PATH} will apply on next start."
      fi
    fi
  fi
  exit 0
fi

if [[ "$MODE" == "remove" ]]; then
  ensure_path_writable "$SERVICE_PATH"
  systemctl disable --now "${UNIT_NAME}.service" 2>/dev/null || true
  rm -f "$SERVICE_PATH"
  systemctl daemon-reload
  echo "[+] Removed ${UNIT_NAME}.service."
  if [[ -f "$CONFIG_PATH" ]]; then
    echo "[*] Kept config file ${CONFIG_PATH} (remove manually if no longer needed)."
  fi
  exit 0
fi

ensure_path_writable "$CONFIG_PATH"
ensure_path_writable "$SERVICE_PATH"
make_executable_if_writable "$WATCHER" "$REFRESHER" "$SERVING" "$COMMON"
precompile_python_bytecode
sync_config_file
mkdir -p "$(dirname "$SERVICE_PATH")"
tmp_svc="$(mktemp "$(dirname "$SERVICE_PATH")/.${UNIT_NAME}.service.XXXXXX")"
if ! render_service > "$tmp_svc"; then
  rm -f "$tmp_svc"
  echo "Error: Failed to write ${SERVICE_PATH}" >&2
  exit 1
fi
chmod 0644 "$tmp_svc"
mv -f "$tmp_svc" "$SERVICE_PATH"

systemctl daemon-reload

was_active="false"
if systemctl is-active --quiet "${UNIT_NAME}.service" 2>/dev/null; then
  was_active="true"
fi
if [[ "$ENABLE_NOW" == "true" ]]; then
  systemctl enable --now "${UNIT_NAME}.service"
  if [[ "$was_active" == "true" ]]; then
    systemctl restart "${UNIT_NAME}.service"
  fi
  effective_delay="$(read_config_key "$CONFIG_PATH" "DISCONNECT_DELAY_SEC" || true)"
  echo "[+] Installed and enabled ${UNIT_NAME}.service (disconnect_delay=${effective_delay:-$DISCONNECT_DELAY_SEC}s)."
  echo "[*] Config file:   ${CONFIG_PATH} (adjust anytime: sudo $0 --config-only --disconnect-delay <sec>)"
  echo "[*] Check status:  systemctl status ${UNIT_NAME}.service"
  echo "[*] Follow logs:   journalctl -u ${UNIT_NAME}.service -f"
  echo "[*] Disable later: sudo systemctl disable --now ${UNIT_NAME}.service"
else
  if [[ "$was_active" == "true" ]]; then
    systemctl restart "${UNIT_NAME}.service"
    echo "[+] Installed ${SERVICE_PATH} and restarted active ${UNIT_NAME}.service with the updated config."
  else
    echo "[+] Installed ${SERVICE_PATH} (disabled) and ${CONFIG_PATH}."
    echo "[*] Enable when ready: sudo systemctl enable --now ${UNIT_NAME}.service"
  fi
fi
