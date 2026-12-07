#!/usr/bin/env bash
# Build and install a headless Sophon CLI backend into ./bin/ on the Linux NAS.
# Supports:
#   ./setup_backend.sh sophon-tools       (Rust: dawn.wine/dawn-winery/sophon-tools + hpatchz)
#   ./setup_backend.sh sophon-downloader  (.NET: DangoRepo/SophonDownloader)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${SCRIPT_DIR}/bin"
BUILD_WORK="$(mktemp -d "${TMPDIR:-/tmp}/hoyo-sophon-build.XXXXXX")"
BACKEND="${1:-sophon-tools}"

mkdir -p "$BIN_DIR"
cleanup() { rm -rf "$BUILD_WORK"; }
trap cleanup EXIT

case "$BACKEND" in
  sophon-tools)
    for req in git cargo rustc protoc cmake cc pkg-config; do
      if ! command -v "$req" >/dev/null 2>&1; then
        echo "Error: '$req' is required to build sophon-tools." >&2
        echo "  Debian/Ubuntu: sudo apt install git build-essential cmake pkg-config libssl-dev protobuf-compiler" >&2
        exit 1
      fi
    done

    echo "[*] Cloning dawn.wine/dawn-winery/sophon-tools (with hpatchz submodule)..."
    git clone --recurse-submodules https://dawn.wine/dawn-winery/sophon-tools.git "$BUILD_WORK/sophon-tools"
    cd "$BUILD_WORK/sophon-tools"

    HOST_TARGET="$(rustc -vV | sed -n 's/^host: //p')"
    CFG_TARGET=""
    for cfg in .cargo/config.toml .cargo/config; do
      if [[ -f "$cfg" ]]; then
        CFG_TARGET="$(sed -n -E "s/^[[:space:]]*target[[:space:]]*=[[:space:]]*['\"]([^'\"]+)['\"].*/\1/p" "$cfg" | head -n 1 || true)"
        [[ -n "$CFG_TARGET" ]] && break
      fi
    done

    BUILD_ARGS=(--release)
    TARGET_DIR="target/release"
    EFFECTIVE_TARGET="${CARGO_TARGET:-}"

    if [[ -n "$EFFECTIVE_TARGET" ]]; then
      BUILD_ARGS+=(--target "$EFFECTIVE_TARGET")
      TARGET_DIR="target/${EFFECTIVE_TARGET}/release"
    elif [[ -n "$CFG_TARGET" && "$CFG_TARGET" != "$HOST_TARGET" ]]; then
      # Upstream .cargo/config.toml pins a cross/musl target (e.g. x86_64-unknown-linux-musl).
      # Use it if musl-gcc and the Rust target stdlib are ready; otherwise build natively for HOST_TARGET.
      HAS_RUST_TARGET=0
      if rustc --print target-libdir --target "$CFG_TARGET" >/dev/null 2>&1; then
        HAS_RUST_TARGET=1
      elif command -v rustup >/dev/null 2>&1 && { [[ "$CFG_TARGET" != *musl* ]] || command -v musl-gcc >/dev/null 2>&1; }; then
        echo "[*] Adding Rust target '${CFG_TARGET}' via rustup..."
        if rustup target add "$CFG_TARGET"; then
          HAS_RUST_TARGET=1
        fi
      fi

      if (( HAS_RUST_TARGET == 1 )) && { [[ "$CFG_TARGET" != *musl* ]] || command -v musl-gcc >/dev/null 2>&1; }; then
        EFFECTIVE_TARGET="$CFG_TARGET"
        TARGET_DIR="target/${CFG_TARGET}/release"
      else
        echo "[*] Upstream defaults to '${CFG_TARGET}', building natively for host '${HOST_TARGET}' instead..."
        EFFECTIVE_TARGET="$HOST_TARGET"
        BUILD_ARGS+=(--target "$HOST_TARGET")
        TARGET_DIR="target/${HOST_TARGET}/release"
      fi
    fi

    echo "[*] Building release binary via Cargo (${BUILD_ARGS[*]})..."
    if ! cargo build "${BUILD_ARGS[@]}"; then
      echo "Error: Cargo build failed." >&2
      if [[ -n "$CFG_TARGET" && "$CFG_TARGET" == *musl* ]]; then
        echo "  If upstream requires musl, install musl support and retry:" >&2
        echo "    sudo apt install -y musl-tools && rustup target add ${CFG_TARGET}" >&2
      fi
      exit 1
    fi

    # Copy built binary (and hpatchz if built separately) into ./bin/
    FOUND_BIN=""
    SEARCH_DIRS=("$TARGET_DIR" target/release)
    for d in target/*/release; do
      [[ -d "$d" ]] && SEARCH_DIRS+=("$d")
    done

    for dir in "${SEARCH_DIRS[@]}"; do
      for name in sophon-tools sophon-cli; do
        cand="${dir}/${name}"
        if [[ -f "$cand" && -x "$cand" ]]; then
          FOUND_BIN="$cand"
          break 2
        fi
      done
    done

    if [[ -z "$FOUND_BIN" ]]; then
      echo "Error: Could not locate compiled sophon-tools/sophon-cli binary under target/." >&2
      ls -la "${TARGET_DIR}" target/release >&2 2>/dev/null || true
      exit 1
    fi

    install -m 0755 "$FOUND_BIN" "${BIN_DIR}/sophon-tools"
    echo "[+] Installed ${BIN_DIR}/sophon-tools (from ${FOUND_BIN})"
    for dir in "${SEARCH_DIRS[@]}"; do
      if [[ -f "${dir}/hpatchz" && -x "${dir}/hpatchz" ]]; then
        install -m 0755 "${dir}/hpatchz" "${BIN_DIR}/hpatchz"
        echo "[+] Installed ${BIN_DIR}/hpatchz"
        break
      fi
    done
    echo "[*] Verifying CLI flags (--help):"
    "${BIN_DIR}/sophon-tools" --help || true
    ;;

  sophon-downloader)
    for req in git dotnet; do
      if ! command -v "$req" >/dev/null 2>&1; then
        echo "Error: '$req' (.NET 8/9 SDK) is required to build DangoRepo/SophonDownloader." >&2
        exit 1
      fi
    done

    echo "[*] Cloning github.com/DangoRepo/SophonDownloader..."
    git clone --depth 1 https://github.com/DangoRepo/SophonDownloader.git "$BUILD_WORK/SophonDownloader"
    cd "$BUILD_WORK/SophonDownloader"

    echo "[*] Publishing Sophon.Downloader into ${BIN_DIR}/SophonDownloader..."
    mkdir -p "${BIN_DIR}/SophonDownloader"
    dotnet publish -c Release -o "${BIN_DIR}/SophonDownloader"

    if [[ -f "${BIN_DIR}/SophonDownloader/Sophon.Downloader" ]]; then
      chmod +x "${BIN_DIR}/SophonDownloader/Sophon.Downloader"
      ln -sf "${BIN_DIR}/SophonDownloader/Sophon.Downloader" "${BIN_DIR}/Sophon.Downloader"
    fi
    echo "[+] Installed Sophon.Downloader in ${BIN_DIR}/SophonDownloader"
    ;;

  *)
    echo "Usage: $0 [sophon-tools|sophon-downloader]" >&2
    exit 1
    ;;
esac
