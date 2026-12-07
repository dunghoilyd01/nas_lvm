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
    for req in git cargo protoc cmake; do
      if ! command -v "$req" >/dev/null 2>&1; then
        echo "Error: '$req' is required to build sophon-tools." >&2
        echo "  Debian/Ubuntu: sudo apt install git cargo build-essential cmake pkg-config libssl-dev protobuf-compiler" >&2
        exit 1
      fi
    done

    echo "[*] Cloning dawn.wine/dawn-winery/sophon-tools (with hpatchz submodule)..."
    git clone --recurse-submodules https://dawn.wine/dawn-winery/sophon-tools.git "$BUILD_WORK/sophon-tools"
    cd "$BUILD_WORK/sophon-tools"

    echo "[*] Building release binary via Cargo..."
    cargo build --release

    # Copy built binary (and hpatchz if built separately) into ./bin/
    FOUND_BIN=""
    for cand in target/release/sophon-tools target/release/sophon-cli; do
      if [[ -f "$cand" && -x "$cand" ]]; then
        FOUND_BIN="$cand"
        break
      fi
    done

    if [[ -z "$FOUND_BIN" ]]; then
      echo "Error: Could not locate compiled sophon-tools binary in target/release/." >&2
      ls -la target/release/ >&2 || true
      exit 1
    fi

    install -m 0755 "$FOUND_BIN" "${BIN_DIR}/sophon-tools"
    echo "[+] Installed ${BIN_DIR}/sophon-tools"
    if [[ -f "target/release/hpatchz" && -x "target/release/hpatchz" ]]; then
      install -m 0755 "target/release/hpatchz" "${BIN_DIR}/hpatchz"
      echo "[+] Installed ${BIN_DIR}/hpatchz"
    fi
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
