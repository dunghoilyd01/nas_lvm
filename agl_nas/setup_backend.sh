#!/usr/bin/env bash
# Build the pinned headless AGL runner used by agl_nas/agl_nas_updater.py.
#
# The runner is built from upstream Anime Games Launcher crates
# (agl-packages, agl-runtime, agl-games) at a pinned tag so it always speaks
# the same package/runtime/API version as the community game integrations.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${SCRIPT_DIR}/bin"
RUNNER_SRC="${SCRIPT_DIR}/runner"
UPSTREAM_URL="${AGL_UPSTREAM_URL:-https://github.com/an-anime-team/anime-games-launcher.git}"
UPSTREAM_REF="${AGL_UPSTREAM_REF:-v2.4.0}"
BUILD_WORK="$(mktemp -d "${TMPDIR:-/tmp}/agl-nas-runner-build.XXXXXX")"
cleanup() { rm -rf "$BUILD_WORK"; }
trap cleanup EXIT

for req in git cargo rustc; do
  if ! command -v "$req" >/dev/null 2>&1; then
    echo "Error: '$req' is required to build the AGL headless runner." >&2
    echo "  Debian/Ubuntu: sudo apt install -y git build-essential pkg-config libssl-dev" >&2
    exit 1
  fi
done

if [[ ! -f "${RUNNER_SRC}/Cargo.toml" || ! -f "${RUNNER_SRC}/src/main.rs" ]]; then
  echo "Error: runner source is missing under ${RUNNER_SRC}" >&2
  exit 1
fi

mkdir -p "$BIN_DIR"

echo "[*] Cloning Anime Games Launcher ${UPSTREAM_REF}..."
git clone --depth 1 --branch "$UPSTREAM_REF" "$UPSTREAM_URL" "$BUILD_WORK/agl"

echo "[*] Patching pinned runtime for headless AnimeGames layout..."
"${PYTHON_BIN:-python3}" - "$BUILD_WORK/agl/crates/agl-runtime/src/api/path_api.rs" <<'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
old = """            path_persist_dir: Box::new(|lua: &Lua, module_context: &ModuleContext| {
                let path = module_context.persistent_dir.to_path_buf();

                lua.create_function(move |_lua: &Lua, key: LuaString| {
                    fn normalize_key(key: LuaString) -> String {
                        let hash = seahash::hash(&key.as_bytes());

                        let key = key.to_string_lossy()
                            .chars()
                            .map(|char| {
                                if char.is_ascii_alphanumeric() {
                                    char
                                } else {
                                    '_'
                                }
                            })
                            .collect::<String>();

                        let key = key.trim_matches('_')
                            .replace("__", "_");

                        // TODO: consider changing it
                        if key.is_empty() {
                            format!("{hash:x}")
                        } else {
                            format!("{hash:x}-{key}")
                        }
                    }

                    Ok(path.join(normalize_key(key)))
                })
            }),"""
new = """            path_persist_dir: Box::new(|lua: &Lua, module_context: &ModuleContext| {
                let path = module_context.persistent_dir.to_path_buf();

                lua.create_function(move |_lua: &Lua, key: LuaString| {
                    let raw_key = key.to_string_lossy().to_string();

                    if let Ok(game_key) = std::env::var("AGL_NAS_GAME_PERSIST_KEY") {
                        if raw_key == game_key {
                            if let Ok(game_dir) = std::env::var("AGL_NAS_GAME_DATA_DIR") {
                                return Ok(std::path::PathBuf::from(game_dir));
                            }
                        }
                    }

                    fn normalize_key(value: &str) -> String {
                        let hash = seahash::hash(value.as_bytes());
                        let key: String = value
                            .chars()
                            .map(|char| {
                                if char.is_ascii_alphanumeric() {
                                    char
                                } else {
                                    '_'
                                }
                            })
                            .collect();
                        let key = key.trim_matches('_').replace("__", "_");
                        if key.is_empty() {
                            format!("{hash:x}")
                        } else {
                            key
                        }
                    }

                    Ok(path.join(".agl").join(normalize_key(&raw_key)))
                })
            }),"""
if old not in text:
    raise SystemExit("Could not find path_persist_dir block to patch in agl-runtime")
path.write_text(text.replace(old, new, 1), encoding="utf-8")
PY

echo "[*] Adding agl-nas-runner crate to upstream workspace..."
cp -a "$RUNNER_SRC" "$BUILD_WORK/agl/crates/agl-nas-runner"

"${PYTHON_BIN:-python3}" - "$BUILD_WORK/agl/Cargo.toml" <<'PY'
import sys
from pathlib import Path

path = Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
if '"crates/agl-nas-runner"' not in text:
    marker = '    "crates/anirun"'
    if marker not in text:
        raise SystemExit("Could not find crates/anirun workspace member to extend")
    text = text.replace(marker, marker + ',\n    "crates/agl-nas-runner"', 1)
    path.write_text(text, encoding="utf-8")
PY

echo "[*] Building headless runner (release)..."
cd "$BUILD_WORK/agl"
cargo build -p agl-nas-runner --release

BUILT="${BUILD_WORK}/agl/target/release/agl-nas-runner"
if [[ ! -x "$BUILT" ]]; then
  echo "Error: built runner binary not found at ${BUILT}" >&2
  exit 1
fi

install -m 0755 "$BUILT" "${BIN_DIR}/agl-nas-runner"
echo "[+] Installed ${BIN_DIR}/agl-nas-runner"
