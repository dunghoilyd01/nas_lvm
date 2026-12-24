#!/usr/bin/env bash
# Normal-user mount/update/unmount wrapper for Ubuntu Server + Incus VM (tiny10).
#
# Prerequisites (one-time on Ubuntu Server):
#   1. In Windows VM (tiny10): run `powercfg /h off` so shutdown leaves NTFS clean.
#   2. In /etc/fstab (using NTFS partition UUID from `lsblk -f`):
#        UUID=<NTFS_UUID>  /mnt/game_master  ntfs3  noauto,user,rw,uid=1000,gid=1000,dmask=002,fmask=113  0  0
#   3. Make sure your normal user can run `incus list` (e.g., member of the `incus-admin` group).
#
# Usage:
#   ./mount_and_sync.sh [/mnt/game_master] [HoYoPlay]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MOUNT_DIR="${1:-${MOUNT_DIR:-/mnt/game_master}}"
HOYO_SUBDIR="${2-${HOYO_SUBDIR-HoYoPlay}}"
VM_NAME="${VM_NAME:-tiny10}"
if [[ ! "$VM_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]]; then
  echo "Error: Invalid VM_NAME '${VM_NAME}'." >&2
  exit 1
fi
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || echo /usr/bin/python3)}"
LOCK_FILE="${XDG_RUNTIME_DIR:-/tmp}/hoyo-mount-sync-${UID:-$(id -u)}.lock"

if [[ -L "$LOCK_FILE" ]]; then
  echo "Error: Refusing symlinked lock file '${LOCK_FILE}'." >&2
  exit 1
fi
exec 9>"$LOCK_FILE"
flock -n 9 || { echo "Another mount_and_sync.sh run is active ($LOCK_FILE). Skipping."; exit 0; }

VM_STATE=$(LC_ALL=C incus list "^${VM_NAME}$" --format csv --columns s 2>/dev/null | head -n 1 || true)
VM_STATE="${VM_STATE:-UNKNOWN}"
if [[ "$VM_STATE" != "STOPPED" ]]; then
  echo "VM '${VM_NAME}' is '${VM_STATE}' (expected 'STOPPED'). Aborting mount."
  exit 1
fi

WE_MOUNTED=0
cleanup() {
  if (( WE_MOUNTED == 1 )); then
    sync
    if mountpoint -q "$MOUNT_DIR" 2>/dev/null; then
      umount "$MOUNT_DIR"
    fi
  fi
}
trap cleanup EXIT

if ! mountpoint -q "$MOUNT_DIR" 2>/dev/null; then
  mount "$MOUNT_DIR"
  WE_MOUNTED=1
fi

TARGET_DIR="${MOUNT_DIR%/}/${HOYO_SUBDIR#/}"
"$PYTHON_BIN" "${SCRIPT_DIR}/hoyo_nas_updater.py" --cli "$TARGET_DIR"
