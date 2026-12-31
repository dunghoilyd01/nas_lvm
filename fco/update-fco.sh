#!/usr/bin/env bash
# ==============================================================================
# Automated FC Online Orchestrator on Linux NAS (Incus VM)
#
# Workflow:
#   1. Verifies the Incus VM is STOPPED and no partition/LV attached to it (or MOUNT_DIR)
#      is mounted on the Linux host before booting the VM.
#   2. Clears the previous VM serial log and starts the Windows Updater VM via Incus.
#   3. Streams logs from the VM's COM1 serial port (/tmp/fco_vm_status.log)
#      while waiting for the VM to shut down cleanly (up to 100 minutes),
#      saving the full run log to <script_dir>/dd-mm-yy-hhmmss.log.
#   4. Reads the updating result (STATUS=...) reported over COM1 and exits
#      with 0 on success/no-update or 1 on error.
# ==============================================================================

set -euo pipefail

CHANGED_EXIT_CODE="${CHANGED_EXIT_CODE:-0}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --changed-exit-code)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --changed-exit-code requires a value." >&2
        exit 2
      fi
      CHANGED_EXIT_CODE="$2"
      shift 2
      ;;
    --changed-exit-code=*)
      CHANGED_EXIT_CODE="${1#--changed-exit-code=}"
      shift
      ;;
    *)
      echo "ERROR: Unknown argument '$1'." >&2
      exit 2
      ;;
  esac
done
if [[ ! "$CHANGED_EXIT_CODE" =~ ^[0-9]+$ ]] || (( CHANGED_EXIT_CODE == 1 || CHANGED_EXIT_CODE > 125 )); then
  echo "ERROR: Invalid CHANGED_EXIT_CODE '${CHANGED_EXIT_CODE}' (expected 0 or 2..125)." >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VM_NAME="${VM_NAME:-tiny10}"
if [[ ! "$VM_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]]; then
  echo "ERROR: Invalid VM_NAME '${VM_NAME}'." >&2
  exit 1
fi
STATUS_FILE="/tmp/fco_vm_status.log"
LOCK_FILE="/tmp/update-fco.lock"
MOUNT_DIR="${MOUNT_DIR:-/mnt/game_master}"
MASTER_LV_PATH="${MASTER_LV_PATH:-}"   # Optional explicit LV/partition device path (e.g. /dev/vg_nas/lv-game-master)
MAX_WAIT_ITERATIONS=600   # 600 * 10s = 100 minutes max wait

LOG_FILE=""
VM_LOG_OFFSET=0
VM_LOG_PARTIAL=""
STALE_STATUS_SIG=""
WARNED_UNREADABLE=0
VM_STARTED_BY_US=0

log() {
  local msg="[$(date '+%Y-%m-%d %H:%M:%S')] $*"
  echo "$msg"
  if [[ -n "$LOG_FILE" ]]; then
    echo "$msg" >> "$LOG_FILE"
  fi
}

ACTIVE_CHILD_PID=""

run_logged() {
  local out rc=0
  out=$("$@" 2>&1) || rc=$?
  if [[ -n "$out" ]]; then
    while IFS= read -r line; do
      log "$line"
    done <<< "$out"
  fi
  return "$rc"
}

run_logged_timeout() {
  local secs="$1"; shift
  local tmp_out child rc=0
  tmp_out="$(mktemp "${TMPDIR:-/tmp}/fco-run.XXXXXX")"
  timeout --kill-after=5 "$secs" "$@" >"$tmp_out" 2>&1 &
  child=$!
  ACTIVE_CHILD_PID="$child"
  wait "$child" || rc=$?
  ACTIVE_CHILD_PID=""
  if [[ -s "$tmp_out" ]]; then
    while IFS= read -r line; do
      log "$line"
    done < "$tmp_out"
  fi
  rm -f "$tmp_out"
  return "$rc"
}

status_file_ready() {
  if [[ -L "$STATUS_FILE" ]]; then
    log "ERROR: Refusing symlinked serial log path '$STATUS_FILE'."
    return 1
  fi
  [[ -f "$STATUS_FILE" ]] || return 1
  if [[ ! -r "$STATUS_FILE" ]]; then
    if (( WARNED_UNREADABLE == 0 )); then
      WARNED_UNREADABLE=1
      log "WARN: Serial log '$STATUS_FILE' exists but is not readable by $(id -un) (likely mode 0600 root:root)."
    fi
    return 1
  fi
  if [[ -n "$STALE_STATUS_SIG" ]]; then
    local cur_sig
    cur_sig="$(stat -c '%y|%z|%s' "$STATUS_FILE" 2>/dev/null || stat -c '%Y:%Z:%s' "$STATUS_FILE" 2>/dev/null || true)"
    if [[ "$cur_sig" == "$STALE_STATUS_SIG" ]]; then
      return 1
    fi
    STALE_STATUS_SIG=""
  fi
  return 0
}

sanitize_com_stream() {
  # Strip NUL, CR, ANSI ESC, and non-tab/non-LF control bytes from untrusted guest COM1 output.
  LC_ALL=C tr -d '\000-\010\013-\037\177'
}

# Read only newly appended bytes from COM1 (/tmp/fco_vm_status.log) in O(delta) time.
# Pass "1" after VM shutdown (or timeout) to flush any trailing line without a newline.
flush_vm_com_log() {
  local include_partial="${1:-0}"
  status_file_ready || return 0

  local file_size
  file_size="$(stat -c '%s' "$STATUS_FILE" 2>/dev/null || echo 0)"
  if (( file_size < VM_LOG_OFFSET )); then
    VM_LOG_OFFSET=0
    VM_LOG_PARTIAL=""
  fi

  if (( file_size > VM_LOG_OFFSET )); then
    local chunk combined ends_nl=0
    local byte_count=$((file_size - VM_LOG_OFFSET))
    chunk="$(tail -c +"$((VM_LOG_OFFSET + 1))" "$STATUS_FILE" 2>/dev/null | head -c "$byte_count" | sanitize_com_stream || true; printf x)"
    chunk="${chunk%x}"
    VM_LOG_OFFSET=$file_size
    if [[ -n "$chunk" ]]; then
      combined="${VM_LOG_PARTIAL}${chunk}"
      if [[ "$chunk" == *$'\n' ]]; then
        ends_nl=1
      fi
      local -a lines=()
      local line
      while IFS= read -r line; do
        lines+=("$line")
      done <<< "$combined"
      local count=${#lines[@]}
      local limit=$count
      if (( ends_nl == 0 && count > 0 )); then
        limit=$((count - 1))
        VM_LOG_PARTIAL="${lines[$limit]}"
      else
        VM_LOG_PARTIAL=""
      fi
      local i
      for (( i = 0; i < limit; i++ )); do
        [[ -n "${lines[$i]}" ]] && log "[VM] ${lines[$i]}"
      done
    fi
  fi

  if (( include_partial == 1 )) && [[ -n "$VM_LOG_PARTIAL" ]]; then
    log "[VM] ${VM_LOG_PARTIAL}"
    VM_LOG_PARTIAL=""
  fi
}

stop_vm_safely() {
  local reason="${1:-cleanup}"
  if (( VM_STARTED_BY_US == 0 )); then
    return 0
  fi
  local cur_state
  cur_state="$(get_incus_vm_state)"
  if [[ "$cur_state" == "STOPPED" ]]; then
    VM_STARTED_BY_US=0
    return 0
  fi
  log "WARN: Stopping VM '$VM_NAME' (${reason}; current state: '${cur_state}') so raw master LV is released safely..."
  run_logged timeout 120 incus stop "$VM_NAME" --timeout 60 || run_logged timeout 90 incus stop --force "$VM_NAME" || true
  local w
  for w in $(seq 1 30); do
    cur_state="$(get_incus_vm_state)"
    if [[ "$cur_state" == "STOPPED" ]]; then
      VM_STARTED_BY_US=0
      log "VM '$VM_NAME' stopped cleanly during ${reason}."
      return 0
    fi
    sleep 2
  done
  log "ERROR: VM '$VM_NAME' is still in state '${cur_state}' after forced stop attempt!"
}

on_signal_abort() {
  log "WARN: update-fco.sh interrupted by signal; shutting down VM '$VM_NAME' before exiting..."
  if [[ -n "${ACTIVE_CHILD_PID:-}" ]]; then
    kill "$ACTIVE_CHILD_PID" 2>/dev/null || true
  fi
  stop_vm_safely "signal"
  exit 143
}
trap on_signal_abort INT TERM HUP

# Return the Incus instance state ("STOPPED", "RUNNING", etc., or "UNKNOWN").
get_incus_vm_state() {
  local st=""
  st=$(LC_ALL=C timeout 30 incus list "^${VM_NAME}$" --format csv --columns s 2>/dev/null | head -n 1 || true)
  echo "${st:-UNKNOWN}"
}

# Abort before incus start if MOUNT_DIR or any disk/partition attached to VM_NAME is mounted on Linux host
ensure_host_unmounted() {
  if [[ -n "$MOUNT_DIR" ]] && mountpoint -q "$MOUNT_DIR" 2>/dev/null; then
    log "ERROR: Host mountpoint '$MOUNT_DIR' is currently mounted on Linux host. Aborting VM start to protect shared volume."
    exit 1
  fi

  local -a block_devs=()
  local dev blk_line blk_name blk_mnt

  if [[ -n "$MASTER_LV_PATH" ]]; then
    block_devs+=("$MASTER_LV_PATH")
  fi

  local incus_cfg=""
  if ! incus_cfg=$(LC_ALL=C timeout 30 incus config show "$VM_NAME" --expanded 2>/dev/null); then
    log "ERROR: Failed to inspect Incus config for '$VM_NAME'; refusing to start VM without verifying host unmount safety."
    exit 1
  fi
  if [[ -n "$incus_cfg" ]]; then
    # Extract both `source: /dev/...` disk entries and any `/dev/...` paths referenced in raw.qemu
    while IFS= read -r dev; do
      [[ -n "$dev" ]] && block_devs+=("$dev")
    done < <(
      {
        awk '/^[[:space:]]*source:[[:space:]]*\// { print $2 }' <<< "$incus_cfg"
        grep -oE '/dev/[^[:space:]",'\'']+' <<< "$incus_cfg" || true
      } | sed 's/['\''",]$//'
    )
  fi

  local -A checked_devs=()
  for dev in "${block_devs[@]}"; do
    [[ -n "${checked_devs[$dev]:-}" ]] && continue
    checked_devs["$dev"]=1

    # Check the device itself and any child partitions / DM holders (e.g. lv-game-masterp1)
    if command -v lsblk >/dev/null 2>&1; then
      while IFS= read -r blk_line; do
        [[ -z "$blk_line" ]] && continue
        blk_name="${blk_line%% *}"
        blk_mnt="${blk_line#"$blk_name"}"
        blk_mnt="${blk_mnt#"${blk_mnt%%[![:space:]]*}"}"
        if [[ -n "$blk_mnt" ]]; then
          log "ERROR: Partition '$blk_name' (backing '$dev') is mounted on Linux host at '$blk_mnt'. Aborting VM start."
          exit 1
        fi
      done < <(lsblk -nrpo NAME,MOUNTPOINT "$dev" 2>/dev/null || true)
    fi

    if command -v findmnt >/dev/null 2>&1; then
      local found_mnt=""
      found_mnt=$(findmnt -nr -S "$dev" -o TARGET 2>/dev/null || true)
      if [[ -n "$found_mnt" ]]; then
        log "ERROR: Block device '$dev' is mounted on Linux host at '$found_mnt'. Aborting VM start."
        exit 1
      fi
    fi
  done
}

# Prevent overlapping runs from clobbering status logs or colliding on VM ops.
# Open existing lock read-only when present so root/user runs in sticky /tmp never
# trigger EACCES or fs.protected_regular=2 failures.
if [[ -L "$LOCK_FILE" ]]; then
  log "ERROR: Refusing symlinked lock path '$LOCK_FILE'. Aborting."
  exit 1
fi
{ exec 9<"$LOCK_FILE"; } 2>/dev/null || exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  log "ERROR: Another instance of update-fco.sh is already running ($LOCK_FILE). Aborting."
  exit 1
fi

LOG_FILE="${SCRIPT_DIR}/$(date '+%d-%m-%y-%H%M%S').log"
: > "$LOG_FILE"
log "Starting FC Online update run (log: ${LOG_FILE})..."

# 1. Verify Incus VM is STOPPED and its partition is NOT mounted on Linux host before booting it
INITIAL_STATE=$(get_incus_vm_state)
if [[ "$INITIAL_STATE" != "STOPPED" ]]; then
  log "ERROR: VM '$VM_NAME' is currently in state '$INITIAL_STATE' (expected 'STOPPED'). Aborting to avoid interrupting an active session."
  exit 1
fi

unload_local_ollama_if_running() {
  # Best-effort: release any local Ollama model RAM before booting the Windows VM
  # (important when update-fco.sh is invoked directly outside update_all_games.py).
  if [[ -n "${NAS_FCO_SKIP_OLLAMA_UNLOAD:-}" ]]; then
    return 0
  fi
  command -v curl >/dev/null 2>&1 || return 0
  local ollama_url="${NAS_AI_OLLAMA_URL:-http://127.0.0.1:11434}"
  ollama_url="${ollama_url%/}"
  case "$ollama_url" in
    http://127.0.0.1:*|http://localhost:*|http://\[::1\]:*) ;;
    *) return 0 ;;
  esac

  local ps_json=""
  ps_json=$(curl -fsS --connect-timeout 1 --max-time 3 "${ollama_url}/api/ps" 2>/dev/null || true)
  [[ -n "$ps_json" ]] || return 0

  local models=""
  if command -v python3 >/dev/null 2>&1; then
    models=$(python3 -c '
import json, sys
try:
    d = json.loads(sys.stdin.read())
    for m in d.get("models") or []:
        n = str((m or {}).get("name") or (m or {}).get("model") or "").strip()
        if n:
            print(n)
except Exception:
    pass
' <<< "$ps_json" 2>/dev/null || true)
  fi
  [[ -n "$models" ]] || return 0

  local model_name=""
  while IFS= read -r model_name; do
    [[ -n "$model_name" ]] || continue
    log "Unloading local Ollama model '${model_name}' to free RAM before VM start..."
    local payload=""
    payload=$(python3 -c 'import json, sys; print(json.dumps({"model": sys.argv[1], "keep_alive": 0, "messages": []}))' "$model_name" 2>/dev/null || true)
    [[ -n "$payload" ]] && curl -fsS --connect-timeout 1 --max-time 5 \
      -H 'Content-Type: application/json' -d "$payload" \
      "${ollama_url}/api/chat" >/dev/null 2>&1 || true
  done <<< "$models"

  local _i=0
  for _i in $(seq 1 15); do
    ps_json=$(curl -fsS --connect-timeout 1 --max-time 3 "${ollama_url}/api/ps" 2>/dev/null || true)
    if [[ -z "$ps_json" ]] || ! grep -q '"name"' <<< "$ps_json"; then
      return 0
    fi
    sleep 1
  done
  log "WARN: Local Ollama still reported resident model(s) after 15s unload wait."
}

ensure_host_unmounted
unload_local_ollama_if_running

ZFS_ARC_RESTORE_BYTES=""
shrink_zfs_arc_if_configured() {
  if [[ -n "${NAS_FCO_SKIP_ZFS_ARC_SHRINK:-}" ]]; then
    return 0
  fi
  local vm_mb="${NAS_ZFS_ARC_VM_MB:-0}"
  local arc_param="/sys/module/zfs/parameters/zfs_arc_max"
  if [[ ! "$vm_mb" =~ ^[0-9]+$ ]] || (( vm_mb <= 0 )) || [[ ! -w "$arc_param" ]]; then
    return 0
  fi
  local daytime_mb="${NAS_ZFS_ARC_DAYTIME_MB:-0}"
  if [[ "$daytime_mb" =~ ^[0-9]+$ ]] && (( daytime_mb > 0 )); then
    ZFS_ARC_RESTORE_BYTES=$(( daytime_mb * 1024 * 1024 ))
  else
    ZFS_ARC_RESTORE_BYTES="$(cat "$arc_param" 2>/dev/null || echo "")"
  fi
  local target_bytes=$(( vm_mb * 1024 * 1024 ))
  log "Shrinking ZFS zfs_arc_max to ${vm_mb} MiB before VM start..."
  echo "$target_bytes" > "$arc_param" 2>/dev/null || true
  echo 3 > /proc/sys/vm/drop_caches 2>/dev/null || true
}

restore_zfs_arc_if_shrunk() {
  local arc_param="/sys/module/zfs/parameters/zfs_arc_max"
  if [[ -n "$ZFS_ARC_RESTORE_BYTES" && -w "$arc_param" ]]; then
    log "Restoring ZFS zfs_arc_max to ${ZFS_ARC_RESTORE_BYTES} bytes after VM stop..."
    echo "$ZFS_ARC_RESTORE_BYTES" > "$arc_param" 2>/dev/null || true
    ZFS_ARC_RESTORE_BYTES=""
  fi
}

trap 'restore_zfs_arc_if_shrunk' EXIT
shrink_zfs_arc_if_configured

# Remove previous COM1 log instead of pre-creating it as non-root in sticky /tmp
# (pre-creating as non-root would block root QEMU open(O_CREAT) under fs.protected_regular=2;
#  truncating a root-owned file as non-root would fail under set -e).
STALE_STATUS_SIG=""
WARNED_UNREADABLE=0
rm -f "$STATUS_FILE" 2>/dev/null || true
if [[ -e "$STATUS_FILE" ]]; then
  if { : > "$STATUS_FILE"; } 2>/dev/null; then
    rm -f "$STATUS_FILE" 2>/dev/null || true
  elif [[ -s "$STATUS_FILE" ]]; then
    STALE_STATUS_SIG="$(stat -c '%y|%z|%s' "$STATUS_FILE" 2>/dev/null || stat -c '%Y:%Z:%s' "$STATUS_FILE" 2>/dev/null || true)"
  fi
fi
if [[ -L "$STATUS_FILE" ]]; then
  log "ERROR: Refusing symlinked serial status file '$STATUS_FILE'. Aborting."
  exit 1
fi
log "Starting Windows Updater VM '$VM_NAME'..."
VM_STARTED_BY_US=1
if ! run_logged_timeout 120 incus start "$VM_NAME"; then
  if [[ "$(get_incus_vm_state)" == "STOPPED" ]]; then
    VM_STARTED_BY_US=0
  else
    stop_vm_safely "failed_start"
  fi
  exit 1
fi

# 2. Wait for the VM to shut down cleanly while streaming COM1 logs
STATE="RUNNING"
for _ in $(seq 1 "$MAX_WAIT_ITERATIONS"); do
  flush_vm_com_log 0
  STATE=$(get_incus_vm_state)
  if [[ "$STATE" == "STOPPED" ]]; then
    VM_STARTED_BY_US=0
    break
  fi
  sleep 10
done

# Flush all remaining COM1 output from the VM (including final STATUS=... line)
flush_vm_com_log 1

if [[ "$STATE" != "STOPPED" ]]; then
  log "ERROR: VM '$VM_NAME' is still in state '$STATE' after timeout."
  stop_vm_safely "timeout"
  exit 1
fi

# 3. Inspect updating result reported by the VM over COM1 serial port
# Strip NUL/CR/control bytes that SeaBIOS/Windows serial init can emit on COM1
CLEAN_STATUS=""
if status_file_ready; then
  CLEAN_STATUS=$( { sanitize_com_stream < "$STATUS_FILE"; } 2>/dev/null || true )
elif [[ -f "$STATUS_FILE" && ! -r "$STATUS_FILE" ]]; then
  log "ERROR: Serial log '$STATUS_FILE' is unreadable by $(id -un) (QEMU likely created it with mode 0600 root:root). Run via 'sudo $(dirname "$SCRIPT_DIR")/update_all_games.py --only fco' so permissions are pre-configured."
  exit 1
fi
VM_STATUS_LINE=$(grep -E '^STATUS=' <<< "$CLEAN_STATUS" | tail -n 1 || true)
VM_REPORT="${VM_STATUS_LINE:-$(awk 'NF { last=$0 } END { print last }' <<< "$CLEAN_STATUS")}"

if [[ "$VM_STATUS_LINE" =~ ^STATUS=NO_UPDATE[[:space:]]*$ ]]; then
  log "No new FC Online patch available (VM reported: '${VM_REPORT}')."
  exit 0
fi

if [[ ! "$VM_STATUS_LINE" =~ ^STATUS=UPDATED[[:space:]]*$ ]]; then
  log "ERROR: FC Online update did not succeed (VM reported: '${VM_REPORT:-NONE}')."
  exit 1
fi

log "New FC Online update applied successfully!"
exit "$CHANGED_EXIT_CODE"
