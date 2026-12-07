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

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VM_NAME="${VM_NAME:-tiny10}"
STATUS_FILE="/tmp/fco_vm_status.log"
LOCK_FILE="/tmp/update-fco.lock"
MOUNT_DIR="${MOUNT_DIR:-/mnt/game_master}"
MASTER_LV_PATH="${MASTER_LV_PATH:-}"   # Optional explicit LV/partition device path (e.g. /dev/vg_nas/lv-game-master)
MAX_WAIT_ITERATIONS=600   # 600 * 10s = 100 minutes max wait

LOG_FILE=""
VM_LOG_LINES=0
STALE_STATUS_SIG=""
WARNED_UNREADABLE=0

log() {
  local msg="[$(date '+%Y-%m-%d %H:%M:%S')] $*"
  echo "$msg"
  if [[ -n "$LOG_FILE" ]]; then
    echo "$msg" >> "$LOG_FILE"
  fi
}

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

status_file_ready() {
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

# Read any new complete lines emitted by the VM over COM1 (/tmp/fco_vm_status.log).
# Pass "1" after VM shutdown (or timeout) to flush any trailing line without a newline.
flush_vm_com_log() {
  local include_partial="${1:-0}"
  status_file_ready || return 0

  local cleaned complete_lines
  cleaned=$( { tr -d '\r\0' < "$STATUS_FILE"; } 2>/dev/null || true )
  [[ -n "$cleaned" ]] || return 0

  complete_lines=$( { tr -d '\r\0' < "$STATUS_FILE"; } 2>/dev/null | wc -l || echo 0 )
  if (( complete_lines < VM_LOG_LINES )); then
    VM_LOG_LINES=0
  fi

  if (( complete_lines > VM_LOG_LINES )); then
    local new_lines
    new_lines=$( { tr -d '\r\0' < "$STATUS_FILE"; } 2>/dev/null | sed -n "$((VM_LOG_LINES + 1)),${complete_lines}p" || true )
    if [[ -n "$new_lines" ]]; then
      while IFS= read -r line; do
        [[ -n "$line" ]] && log "[VM] $line"
      done <<< "$new_lines"
    fi
    VM_LOG_LINES=$complete_lines
  fi

  if (( include_partial == 1 )); then
    local total_lines
    total_lines=$(awk 'END { print NR }' <<< "$cleaned")
    if (( total_lines > VM_LOG_LINES )); then
      local tail_lines
      tail_lines=$(awk -v start="$((VM_LOG_LINES + 1))" 'NR >= start { print }' <<< "$cleaned")
      if [[ -n "$tail_lines" ]]; then
        while IFS= read -r line; do
          [[ -n "$line" ]] && log "[VM] $line"
        done <<< "$tail_lines"
      fi
      VM_LOG_LINES=$total_lines
    fi
  fi
}

# Return the Incus instance state ("STOPPED", "RUNNING", etc., or "UNKNOWN").
get_incus_vm_state() {
  local st=""
  st=$(LC_ALL=C incus list "^${VM_NAME}$" --format csv --columns s 2>/dev/null | head -n 1 || true)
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
  incus_cfg=$(LC_ALL=C incus config show "$VM_NAME" --expanded 2>/dev/null || true)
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

ensure_host_unmounted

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
log "Starting Windows Updater VM '$VM_NAME'..."
run_logged incus start "$VM_NAME"

# 2. Wait for the VM to shut down cleanly while streaming COM1 logs
STATE="RUNNING"
for _ in $(seq 1 "$MAX_WAIT_ITERATIONS"); do
  flush_vm_com_log 0
  STATE=$(get_incus_vm_state)
  if [[ "$STATE" == "STOPPED" ]]; then
    break
  fi
  sleep 10
done

# Flush all remaining COM1 output from the VM (including final STATUS=... line)
flush_vm_com_log 1

if [[ "$STATE" != "STOPPED" ]]; then
  log "ERROR: VM '$VM_NAME' is still in state '$STATE' after timeout."
  exit 1
fi

# 3. Inspect updating result reported by the VM over COM1 serial port
# Strip NUL/CR bytes that SeaBIOS/Windows serial init can emit on COM1
CLEAN_STATUS=""
if status_file_ready; then
  CLEAN_STATUS=$( { tr -d '\r\0' < "$STATUS_FILE"; } 2>/dev/null || true )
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
