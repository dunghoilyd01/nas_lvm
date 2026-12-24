#!/usr/bin/env bash
# Install, preview, or remove cron jobs for HoYoPlay Sophon NAS Auto-Updater.
#
# Usage:
#   ./install_cron.sh /mnt/game_master/HoYoPlay                # Install/update crontab entries
#   ./install_cron.sh --print /mnt/game_master/HoYoPlay        # Preview crontab entries without modifying crontab
#   ./install_cron.sh --remove                                 # Remove managed crontab entries
#
# Optional environment overrides:
#   SYNC_SCHEDULE="5 */6 * * *"         (default: every 6 hours at :05)
#   WATCH_SCHEDULE="*/2 * * * *"        (default: every 2 minutes; 1ms no-op unless predownload armed)
#   LOG_FILE="/var/log/hoyo-nas.log"    (default: $HOME/nas_updater/hoyo_sophon/hoyo-nas.log)
#   EXTRA_ARGS=""                       (e.g. "--regions OSREL,CNREL --backend sophon-tools")

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UPDATER_PY="${SCRIPT_DIR}/hoyo_nas_updater.py"
PYTHON_BIN="$(command -v python3 || echo /usr/bin/python3)"

BEGIN_MARK="# BEGIN hoyo-sophon-nas"
END_MARK="# END hoyo-sophon-nas"

SYNC_SCHEDULE="${SYNC_SCHEDULE:-5 */6 * * *}"
WATCH_SCHEDULE="${WATCH_SCHEDULE:-*/2 * * * *}"
LOG_FILE="${LOG_FILE:-${SCRIPT_DIR}/hoyo-nas.log}"
EXTRA_ARGS="${EXTRA_ARGS:-}"
for _chk in "$SYNC_SCHEDULE" "$WATCH_SCHEDULE" "$LOG_FILE" "$EXTRA_ARGS"; do
  if [[ "$_chk" == *$'\n'* || "$_chk" == *$'\r'* ]]; then
    echo "Error: Cron schedule, LOG_FILE, and EXTRA_ARGS must not contain newlines." >&2
    exit 1
  fi
done

MODE="install"
GAMES_DIR=""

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
    -h|--help)
      sed -n '2,14p' "$0"
      exit 0
      ;;
    --)
      shift
      if [[ $# -gt 0 ]]; then
        if [[ -n "$GAMES_DIR" ]]; then
          echo "Error: Unexpected extra argument '$1'." >&2
          exit 1
        fi
        GAMES_DIR="$1"
        shift
      fi
      if [[ $# -gt 0 ]]; then
        echo "Error: Unexpected extra argument '$1'." >&2
        exit 1
      fi
      ;;
    -*)
      echo "Error: Unknown option '$1'. Run '$0 --help' for usage." >&2
      exit 1
      ;;
    *)
      if [[ -n "$GAMES_DIR" ]]; then
        echo "Error: Unexpected extra argument '$1'." >&2
        exit 1
      fi
      GAMES_DIR="$1"
      shift
      ;;
  esac
done

strip_existing_block() {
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

# POSIX single-quote a string and escape "%" as "\%" because crontab(5) treats unescaped "%" as newline
cron_quote() {
  local s="$1"
  s="${s//\'/\'\\\'\'}"
  s="${s//%/\\%}"
  printf "'%s'" "$s"
}

if [[ "$MODE" == "remove" ]]; then
  if ! command -v crontab >/dev/null 2>&1; then
    echo "Error: 'crontab' command not found on this host." >&2
    exit 1
  fi
  CURRENT="$(crontab -l 2>/dev/null || true)"
  UPDATED="$(printf '%s\n' "$CURRENT" | strip_existing_block | trim_trailing_blanks)"
  if [[ -z "${UPDATED//[[:space:]]/}" ]]; then
    crontab -r 2>/dev/null || true
  else
    printf '%s\n' "$UPDATED" | crontab -
  fi
  echo "[+] Removed hoyo-sophon-nas cron jobs."
  exit 0
fi

if [[ -z "$GAMES_DIR" ]]; then
  echo "Error: Specify <games_dir> (e.g. $0 /mnt/game_master/HoYoPlay)" >&2
  exit 1
fi

# Resolve relative GAMES_DIR / LOG_FILE to absolute paths because cron runs in $HOME
if [[ "$GAMES_DIR" != /* ]]; then
  GAMES_DIR="$(pwd)/${GAMES_DIR#./}"
fi
if [[ "$LOG_FILE" != /* ]]; then
  LOG_FILE="$(pwd)/${LOG_FILE#./}"
fi

EXTRA_SUFFIX=""
if [[ -n "$EXTRA_ARGS" ]]; then
  EXTRA_SUFFIX=" ${EXTRA_ARGS//%/\\%}"
fi

Q_PYTHON="$(cron_quote "$PYTHON_BIN")"
Q_UPDATER="$(cron_quote "$UPDATER_PY")"
Q_GAMES_DIR="$(cron_quote "$GAMES_DIR")"
Q_LOG_FILE="$(cron_quote "$LOG_FILE")"

read -r -d '' CRON_BLOCK <<EOF || true
${BEGIN_MARK}
# Periodic check for game updates and newly opened predownloads
${SYNC_SCHEDULE} ${Q_PYTHON} ${Q_UPDATER} --cli ${Q_GAMES_DIR}${EXTRA_SUFFIX} >> ${Q_LOG_FILE} 2>&1
# Fast maintenance watcher (exits in 1ms unless a predownload is staged; extracts immediately when maintenance starts)
${WATCH_SCHEDULE} ${Q_PYTHON} ${Q_UPDATER} --watch-maintenance ${Q_GAMES_DIR}${EXTRA_SUFFIX} >> ${Q_LOG_FILE} 2>&1
${END_MARK}
EOF

if [[ "$MODE" == "print" ]]; then
  printf '%s\n' "$CRON_BLOCK"
  exit 0
fi

if ! command -v crontab >/dev/null 2>&1; then
  echo "Error: 'crontab' command not found on this host." >&2
  exit 1
fi

CURRENT="$(crontab -l 2>/dev/null || true)"
CLEANED="$(printf '%s\n' "$CURRENT" | strip_existing_block | trim_trailing_blanks)"

if [[ -n "${CLEANED//[[:space:]]/}" ]]; then
  printf '%s\n\n%s\n' "$CLEANED" "$CRON_BLOCK" | crontab -
else
  printf '%s\n' "$CRON_BLOCK" | crontab -
fi

echo "[+] Installed hoyo-sophon-nas cron jobs for: ${GAMES_DIR}"
echo "[*] Active managed entries:"
printf '%s\n' "$CRON_BLOCK"
