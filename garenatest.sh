#!/usr/bin/env bash
set -euo pipefail

# 1. Point these to your Heroic prefix, Proton tool, and umu-run:
HEROIC_PREFIX="$HOME/Games/Heroic/Prefixes/Title"
PROTON_DIR="$HOME/.local/share/Steam/compatibilitytools.d/dwproton-11.0-20"
UMU_RUN="$HOME/.config/heroic/tools/runtimes/umu/umu-run"

if [[ -d "$HEROIC_PREFIX/drive_c" ]]; then
  export WINEPREFIX="$HEROIC_PREFIX"
elif [[ -d "$HEROIC_PREFIX/pfx/drive_c" ]]; then
  export WINEPREFIX="$HEROIC_PREFIX/pfx"
else
  echo "ERROR: drive_c not found under $HEROIC_PREFIX" >&2
  exit 1
fi

# Stop any lingering Garena processes in this prefix
"$PROTON_DIR/files/bin/wineserver" -k 2>/dev/null || true

# 2. Locate newest gxxupdate.exe (same version-sort logic as fco/fco_update.py)
GARENA_ROOT="$WINEPREFIX/drive_c/Program Files (x86)/Garena/Garena"
mapfile -t GXX_MATCHES < <(
  find "$GARENA_ROOT" -mindepth 2 -maxdepth 2 -type f -iname 'gxxupdate.exe' -print 2>/dev/null | sort -V
)
if ((${#GXX_MATCHES[@]} == 0)); then
  echo "ERROR: gxxupdate.exe not found under $GARENA_ROOT" >&2
  exit 1
fi
EXE_LINUX="${GXX_MATCHES[${#GXX_MATCHES[@]}-1]}"
VER_DIR_LINUX="$(dirname "$EXE_LINUX")"
echo "Using: $EXE_LINUX"

# 3. Build WINEPATH with all DLL subfolders (libs\, libs\platforms\, etc.)
to_win_path() {
  local rel="${1#"$WINEPREFIX/drive_c/"}"
  printf 'C:\\%s' "${rel//\//\\}"
}

WINEPATH_LIST="$(
  {
    find "$VER_DIR_LINUX" -type f -iname '*.dll' -printf '%h\n'
    printf '%s\n' "$VER_DIR_LINUX"
  } | sort -u | while IFS= read -r d; do
    to_win_path "$d"
    printf '\n'
  done | paste -sd';' -
)"

# 4. Launch gxxupdate.exe via umu-run (provides Steam Linux Runtime libs: FreeType + GnuTLS)
cd "$VER_DIR_LINUX"
PROTONPATH="$PROTON_DIR" \
GAMEID="umu-0" \
PROTONFIXES_DISABLE=1 \
WINEPATH="$WINEPATH_LIST" \
WINEDEBUG="fixme-all,err+all" \
  "$UMU_RUN" "$EXE_LINUX" \
  -updateapp -lang en -region VN -gameapiurl https://game.garena.com/api/
