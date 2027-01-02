#!/usr/bin/env bash
# NAS Game Updater Installer (`install.sh`)
#
# Default (no parameters):
#   Installs the Cockpit WebUI and ALL tools/scripts needed for both OpenZFS and
#   LVM (packages, .env initialization, script permissions, kernel modules, LIO
#   boot auto-serve persistence, Cockpit WebUI, and optional toolchain-ready
#   updater binaries), then leaves storage/schedule setup for the WebUI.
#
# With action parameters:
#   Runs ONLY the command(s) bound to the specified parameter(s).
#
# Usage:
#   sudo ./install.sh                      # Install WebUI + all ZFS/LVM tools & scripts; finish setup in WebUI
#   sudo ./install.sh --cockpit            # Only install/enable Cockpit WebUI plugin(s)
#   sudo ./install.sh --packages           # Only install OS packages (both LVM & ZFS unless --backend given)
#   sudo ./install.sh --env                # Only create/update .env, directories, and script permissions
#   sudo ./install.sh --storage-services   # Only load modules & enable LVM/ZFS boot services
#   sudo ./install.sh --boot-persistence   # Only configure LIO iSCSI + LVM/ZFS reboot auto-serve
#   sudo ./install.sh --hoyo               # Only build HoYoPlay Sophon backend
#   sudo ./install.sh --agl                # Only build headless Anime Games Launcher (AGL) runner
#   sudo ./install.sh --backends           # Only build both HoYoPlay Sophon and AGL backends
#   sudo ./install.sh --incus              # Only install Incus & Cockpit Incus sidebar plugin
#   sudo ./install.sh --timers             # Only install/enable split update timers (install_schedule.sh)
#   sudo ./install.sh --watcher            # Only install/enable iSCSI disconnect watcher (install_watcher.sh)
#   sudo ./install.sh --wine               # Only install Wine dependencies & setup Wine FCO prefix
#   sudo ./install.sh --all                # Run every component including timers & watcher
#   ./install.sh --check                   # Only run read-only readiness audit
#
# Action Parameters (passing any runs ONLY those bound command(s)):
#   --packages, packages               Install required OS packages/tools
#   --env, env                         Initialize/update .env, state dirs & executable bits
#   --storage-services, storage-services  Load kernel modules & enable LVM/ZFS boot services
#   --cockpit, cockpit                 Enable cockpit.socket & install NAS Game Updater plugin
#   --incus, incus                     Install Incus + QEMU/OVMF & Cockpit Incus UI plugin
#   --hoyo, hoyo                       Build HoYoPlay Sophon backend (sophon-tools / sophon-downloader)
#   --agl, agl                         Build headless AGL runner (agl-nas-runner)
#   --backends, backends               Build both HoYoPlay Sophon & AGL backends
#   --timers, --schedule, timers       Run install_schedule.sh
#   --watcher, watcher                 Run install_watcher.sh
#   --boot-persistence, --auto-serve   Configure LIO iSCSI + LVM/ZFS reboot auto-serve
#   --wine, wine                       Run wine/install_wine_deps.sh & wine/setup_wine.sh
#   --all, all                         Run full setup (base + backends + timers + watcher)
#   --check, -c, check                 Read-only installation & reboot auto-serve audit
#
# Modifiers (can combine with default or action parameters):
#   --backend <auto|lvm|zfs|both>      Select backend scope (default: both when no action given)
#   --run-as <user>                    Set NAS_RUN_AS_USER
#   --vg <name>                        Set NAS_VG in .env
#   --zfs-pool <name>                  Set NAS_ZFS_POOL in .env
#   --zfs-parent-dataset <name>        Set NAS_ZFS_PARENT_DATASET in .env
#   --master-lv <name>                 Set NAS_MASTER_LV in .env
#   --clones <csv>                     Set NAS_CLONES in .env
#   --steam-user <user>                Set STEAM_USER in .env (default: auto)
#   --steam-staging <path>             Set STEAM_DOWNLOAD_STAGING in .env
#   --with-incus                       Also include Incus + Cockpit Incus plugin
#   --with-rustup / --skip-rustup      Install Rust (>= 1.85 via rustup) if missing (default: install)
#   --with-steamcmd / --skip-steamcmd  Include/exclude SteamCMD during package install (default: include on apt)
#   --with-build-deps / --skip-build-deps  Include/exclude C/C++ build tools (default: include on apt)
#   --non-interactive, -y, --yes       Non-interactive package installation
#   --dry-run, --print, -p             Preview commands for the selected mode without modifying host
#   -h, --help                         Show this help text

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMMON="${SCRIPT_DIR}/nas_common.py"
SERVING="${SCRIPT_DIR}/clone_serving.py"
ZFS_MOD="${SCRIPT_DIR}/zfs_backend.py"
ENV_FILE="${NAS_ENV_FILE:-${SCRIPT_DIR}/.env}"
ENV_EXAMPLE="${SCRIPT_DIR}/.env.example"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || echo /usr/bin/python3)}"

BACKEND="auto"
BACKEND_EXPLICIT="false"
RUN_AS_USER=""
OPT_VG=""
OPT_ZFS_POOL=""
OPT_ZFS_PARENT=""
OPT_MASTER_LV=""
OPT_CLONES=""
OPT_STEAM_USER=""
OPT_STEAM_STAGING=""
WITH_STEAMCMD="true"
WITH_INCUS="false"
WITH_BUILD_DEPS="true"
WITH_RUSTUP="true"
NON_INTERACTIVE="false"
DRY_RUN="false"

DO_PACKAGES="false"
DO_ENV="false"
DO_STORAGE_SERVICES="false"
DO_COCKPIT="false"
DO_INCUS="false"
DO_HOYO="false"
DO_AGL="false"
DO_TIMERS="false"
DO_WATCHER="false"
DO_BOOT_PERSISTENCE="false"
DO_WINE="false"
DO_CHECK="false"
HAS_EXPLICIT_ACTION="false"

mark_action() {
  HAS_EXPLICIT_ACTION="true"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --packages|packages)
      DO_PACKAGES="true"
      mark_action
      shift
      ;;
    --env|env)
      DO_ENV="true"
      mark_action
      shift
      ;;
    --storage-services|storage-services)
      DO_STORAGE_SERVICES="true"
      mark_action
      shift
      ;;
    --cockpit|cockpit)
      DO_COCKPIT="true"
      mark_action
      shift
      ;;
    --incus|incus)
      DO_INCUS="true"
      WITH_INCUS="true"
      mark_action
      shift
      ;;
    --hoyo|hoyo)
      DO_HOYO="true"
      mark_action
      shift
      ;;
    --agl|agl)
      DO_AGL="true"
      mark_action
      shift
      ;;
    --backends|backends)
      DO_HOYO="true"
      DO_AGL="true"
      mark_action
      shift
      ;;
    --timers|--schedule|timers|schedule)
      DO_TIMERS="true"
      mark_action
      shift
      ;;
    --watcher|watcher)
      DO_WATCHER="true"
      mark_action
      shift
      ;;
    --boot-persistence|--auto-serve|boot-persistence|auto-serve)
      DO_BOOT_PERSISTENCE="true"
      mark_action
      shift
      ;;
    --wine|wine)
      DO_WINE="true"
      mark_action
      shift
      ;;
    --all|all)
      DO_PACKAGES="true"
      DO_ENV="true"
      DO_STORAGE_SERVICES="true"
      DO_COCKPIT="true"
      DO_HOYO="true"
      DO_AGL="true"
      DO_TIMERS="true"
      DO_WATCHER="true"
      DO_BOOT_PERSISTENCE="true"
      mark_action
      shift
      ;;
    --check|-c|check)
      DO_CHECK="true"
      mark_action
      shift
      ;;
    --backend)
      BACKEND="${2:-}"
      BACKEND_EXPLICIT="true"
      shift 2
      ;;
    --run-as)
      RUN_AS_USER="${2:-}"
      shift 2
      ;;
    --vg)
      OPT_VG="${2:-}"
      shift 2
      ;;
    --zfs-pool)
      OPT_ZFS_POOL="${2:-}"
      shift 2
      ;;
    --zfs-parent-dataset)
      OPT_ZFS_PARENT="${2:-}"
      shift 2
      ;;
    --master-lv)
      OPT_MASTER_LV="${2:-}"
      shift 2
      ;;
    --clones)
      OPT_CLONES="${2:-}"
      shift 2
      ;;
    --steam-user)
      OPT_STEAM_USER="${2:-}"
      shift 2
      ;;
    --steam-staging)
      OPT_STEAM_STAGING="${2:-}"
      shift 2
      ;;
    --with-steamcmd)
      WITH_STEAMCMD="true"
      shift
      ;;
    --skip-steamcmd)
      WITH_STEAMCMD="false"
      shift
      ;;
    --with-incus)
      WITH_INCUS="true"
      shift
      ;;
    --with-build-deps)
      WITH_BUILD_DEPS="true"
      shift
      ;;
    --skip-build-deps)
      WITH_BUILD_DEPS="false"
      shift
      ;;
    --with-rustup)
      WITH_RUSTUP="true"
      shift
      ;;
    --skip-rustup)
      WITH_RUSTUP="false"
      shift
      ;;
    --non-interactive|-y|--yes)
      NON_INTERACTIVE="true"
      shift
      ;;
    --print|--dry-run|-p)
      DRY_RUN="true"
      shift
      ;;
    -h|--help)
      awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "$0"
      exit 0
      ;;
    *)
      echo "Error: Unknown option '$1'. Run '$0 --help' for usage." >&2
      exit 1
      ;;
  esac
done

case "${BACKEND,,}" in
  auto|lvm|zfs|both)
    BACKEND="${BACKEND,,}"
    ;;
  *)
    echo "Error: Invalid --backend '${BACKEND}' (expected: auto, lvm, zfs, or both)." >&2
    exit 1
    ;;
esac

if [[ "$(uname -s)" != "Linux" ]]; then
  echo "Error: install.sh must be run on a Linux host." >&2
  exit 1
fi

if [[ ! -x "$PYTHON_BIN" ]] && ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "Error: python3 is required before running install.sh." >&2
  exit 1
fi

DEFAULT_WEBUI_PREP="false"
if [[ "$HAS_EXPLICIT_ACTION" != "true" ]]; then
  # No action parameter given -> install WebUI + all tools & scripts needed (both LVM & ZFS)
  # and let the user configure storage, clones, and schedules in the WebUI.
  DEFAULT_WEBUI_PREP="true"
  DO_PACKAGES="true"
  DO_ENV="true"
  DO_STORAGE_SERVICES="true"
  DO_COCKPIT="true"
  DO_HOYO="true"
  DO_AGL="true"
  DO_BOOT_PERSISTENCE="true"
  if [[ "$BACKEND_EXPLICIT" != "true" && -z "$OPT_ZFS_POOL" && -z "$OPT_VG" ]]; then
    BACKEND="both"
  fi
fi

log_step() {
  printf '\n==> %s\n' "$1"
}

log_info() {
  printf '[*] %s\n' "$1"
}

log_ok() {
  printf '[+] %s\n' "$1"
}

log_warn() {
  printf '[!] %s\n' "$1" >&2
}

run_cmd() {
  if [[ "$DRY_RUN" == "true" ]]; then
    printf '[DRY-RUN] %s\n' "$*"
    return 0
  fi
  "$@"
}

read_env_key() {
  local key="$1"
  if [[ ! -f "$ENV_FILE" ]]; then
    return 0
  fi
  "$PYTHON_BIN" - "$SCRIPT_DIR" "$ENV_FILE" "$key" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import nas_common as nc
vals = nc.parse_env_file(Path(sys.argv[2]))
print(vals.get(sys.argv[3], ""))
PY
}

detect_distro() {
  DISTRO_ID="unknown"
  DISTRO_LIKE=""
  PKG_MGR="none"
  if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    DISTRO_ID="${ID:-unknown}"
    DISTRO_LIKE="${ID_LIKE:-}"
  fi
  if command -v apt-get >/dev/null 2>&1; then
    PKG_MGR="apt"
  elif command -v dnf >/dev/null 2>&1; then
    PKG_MGR="dnf"
  elif command -v pacman >/dev/null 2>&1; then
    PKG_MGR="pacman"
  fi
}

resolve_run_as_user() {
  if [[ -z "$RUN_AS_USER" ]]; then
    RUN_AS_USER="$(read_env_key "NAS_RUN_AS_USER" || true)"
  fi
  if [[ -z "$RUN_AS_USER" ]]; then
    RUN_AS_USER="$("$PYTHON_BIN" "$COMMON" --default-run-as 2>/dev/null || true)"
  fi
  if [[ -z "$RUN_AS_USER" ]]; then
    RUN_AS_USER="${SUDO_USER:-$(id -un)}"
  fi
  if [[ ! "$RUN_AS_USER" =~ ^[A-Za-z_][A-Za-z0-9_.-]*\$?$ ]]; then
    echo "Error: Invalid NAS_RUN_AS_USER '${RUN_AS_USER}'." >&2
    exit 1
  fi
  if [[ "$DRY_RUN" != "true" && "$DO_CHECK" != "true" ]] && ! id "$RUN_AS_USER" >/dev/null 2>&1; then
    echo "Error: Linux user '${RUN_AS_USER}' does not exist. Pass --run-as <existing_user>." >&2
    exit 1
  fi
}

resolve_backends() {
  INSTALL_LVM="false"
  INSTALL_ZFS="false"
  WRITE_BACKEND_TO_ENV="false"

  local env_backend=""
  env_backend="$(read_env_key "NAS_STORAGE_BACKEND" || true)"
  env_backend="${env_backend,,}"

  if [[ "$BACKEND" == "lvm" ]]; then
    EFFECTIVE_BACKEND="lvm"
    INSTALL_LVM="true"
    WRITE_BACKEND_TO_ENV="true"
  elif [[ "$BACKEND" == "zfs" ]]; then
    EFFECTIVE_BACKEND="zfs"
    INSTALL_ZFS="true"
    WRITE_BACKEND_TO_ENV="true"
  elif [[ "$BACKEND" == "both" ]]; then
    INSTALL_LVM="true"
    INSTALL_ZFS="true"
    if [[ -n "$OPT_ZFS_POOL" ]]; then
      EFFECTIVE_BACKEND="zfs"
      WRITE_BACKEND_TO_ENV="true"
    elif [[ -n "$OPT_VG" ]]; then
      EFFECTIVE_BACKEND="lvm"
      WRITE_BACKEND_TO_ENV="true"
    elif [[ "$env_backend" == "zfs" || "$env_backend" == "lvm" ]]; then
      EFFECTIVE_BACKEND="$env_backend"
    elif command -v zpool >/dev/null 2>&1 && zpool list -H -o name 2>/dev/null | grep -q .; then
      EFFECTIVE_BACKEND="zfs"
    else
      EFFECTIVE_BACKEND="lvm"
    fi
  else
    # auto detection (never prompts; safe for unattended setup)
    if [[ -n "$OPT_ZFS_POOL" ]]; then
      EFFECTIVE_BACKEND="zfs"
      WRITE_BACKEND_TO_ENV="true"
    elif [[ -n "$OPT_VG" ]]; then
      EFFECTIVE_BACKEND="lvm"
      WRITE_BACKEND_TO_ENV="true"
    elif [[ "$env_backend" == "zfs" || "$env_backend" == "lvm" ]]; then
      EFFECTIVE_BACKEND="$env_backend"
    elif command -v zpool >/dev/null 2>&1 && zpool list -H -o name 2>/dev/null | grep -q . && \
         { ! command -v vgs >/dev/null 2>&1 || ! vgs --noheadings -o vg_name 2>/dev/null | grep -qw "vg_raid0"; }; then
      EFFECTIVE_BACKEND="zfs"
    else
      EFFECTIVE_BACKEND="lvm"
    fi
    if [[ "$EFFECTIVE_BACKEND" == "zfs" ]]; then
      INSTALL_ZFS="true"
    else
      INSTALL_LVM="true"
    fi
  fi
}

step_check() {
  log_step "NAS Game Updater — Read-Only System & Reboot Readiness Check"
  log_info "Repo:              ${SCRIPT_DIR}"
  log_info "Env file:          ${ENV_FILE} ($( [[ -f "$ENV_FILE" ]] && echo present || echo missing ))"
  log_info "Run-as user:       ${RUN_AS_USER}"
  log_info "Active backend:    ${EFFECTIVE_BACKEND}"
  log_info "Distro / pkg mgr:  ${DISTRO_ID} (${PKG_MGR})"

  local bins=(python3 git curl mkfs.ntfs sgdisk parted smartctl targetcli kpartx)
  if [[ "$INSTALL_LVM" == "true" ]]; then
    bins+=(lvm lvcreate lvchange mdadm)
  fi
  if [[ "$INSTALL_ZFS" == "true" ]]; then
    bins+=(zpool zfs)
  fi
  local missing=()
  local b
  for b in "${bins[@]}"; do
    if command -v "$b" >/dev/null 2>&1; then
      printf '  [OK]   %-14s %s\n' "$b" "$(command -v "$b")"
    else
      printf '  [MISS] %-14s (not in PATH)\n' "$b"
      missing+=("$b")
    fi
  done

  if "$PYTHON_BIN" -c "import rtslib_fb" >/dev/null 2>&1; then
    printf '  [OK]   %-14s python3 module importable\n' "rtslib_fb"
  else
    printf '  [MISS] %-14s python3-rtslib-fb not importable\n' "rtslib_fb"
  fi

  if command -v systemctl >/dev/null 2>&1; then
    local u
    for u in cockpit.socket rtslib-fb-targetctl.service target.service nas-clone-watcher.service \
             nas-game-updater-steam.timer nas-game-updater-hoyo.timer nas-game-updater-garena.timer; do
      if systemctl list-unit-files "$u" --no-legend 2>/dev/null | grep -q .; then
        printf '  [UNIT] %-32s enabled=%-10s active=%s\n' \
          "$u" \
          "$(systemctl is-enabled "$u" 2>/dev/null || echo unknown)" \
          "$(systemctl is-active "$u" 2>/dev/null || echo unknown)"
      fi
    done
  else
    log_warn "systemctl not found on this host."
  fi

  echo ""
  NAS_ENV_FILE="$ENV_FILE" "$PYTHON_BIN" "$SERVING" boot-status --storage-backend "$EFFECTIVE_BACKEND" || true
  echo ""
  NAS_ENV_FILE="$ENV_FILE" "$PYTHON_BIN" "$SERVING" status --include-master --storage-backend "$EFFECTIVE_BACKEND" || true

  if [[ ${#missing[@]} -gt 0 ]]; then
    echo ""
    log_warn "Missing binaries: ${missing[*]}"
    return 1
  fi
  return 0
}

apt_has_candidate() {
  local cand=""
  cand="$(apt-cache policy "$1" 2>/dev/null | awk '/Candidate:/ { print $2; exit }')" || true
  [[ -n "$cand" && "$cand" != "(none)" ]]
}

has_incus_ui_assets() {
  local p
  for p in \
    /opt/incus/ui/index.html \
    /usr/share/incus-ui/index.html \
    /usr/share/incus-ui-canonical/index.html \
    /var/lib/incus/ui/index.html; do
    [[ -f "$p" ]] && return 0
  done
  return 1
}

install_incus_ui_pkg_if_available() {
  if has_incus_ui_assets; then
    return 0
  fi
  if apt_has_candidate incus-ui-canonical; then
    DEBIAN_FRONTEND=noninteractive apt-get install -y incus-ui-canonical || \
      log_warn "Could not install optional 'incus-ui-canonical'; continuing without it."
  else
    log_info "Optional package 'incus-ui-canonical' is not in configured apt repos (skipping; Incus CLI & VM automation still work, or install Zabbly Incus UI if needed)."
  fi
}

step_packages() {
  log_step "Installing OS Packages (lvm=${INSTALL_LVM}, zfs=${INSTALL_ZFS}, incus=${WITH_INCUS})"

  if [[ "$PKG_MGR" == "apt" ]]; then
    local pkgs=(
      python3 git curl ntfs-3g e2fsprogs gdisk parted smartmontools
      targetcli-fb python3-rtslib-fb cockpit kpartx lsof psmisc
    )
    local optional_pkgs=(liblz4-1)
    if [[ "$INSTALL_LVM" == "true" ]]; then
      pkgs+=(lvm2 thin-provisioning-tools mdadm)
    fi
    if [[ "$INSTALL_ZFS" == "true" ]]; then
      pkgs+=(zfsutils-linux)
    fi
    if [[ "$WITH_BUILD_DEPS" == "true" ]]; then
      pkgs+=(build-essential cmake pkg-config libssl-dev libsqlite3-dev protobuf-compiler)
    fi
    if [[ "$WITH_INCUS" == "true" ]]; then
      pkgs+=(incus qemu-system-x86 ovmf)
    fi

    if [[ "$DISTRO_ID" == "debian" ]] && { [[ "$INSTALL_ZFS" == "true" ]] || [[ "$WITH_STEAMCMD" == "true" ]]; }; then
      if [[ "$DRY_RUN" == "true" ]]; then
        printf '[DRY-RUN] ensure Debian apt sources include contrib non-free (for zfsutils-linux/steamcmd)\n'
      elif command -v apt-add-repository >/dev/null 2>&1; then
        apt-add-repository -y -c contrib -c non-free >/dev/null 2>&1 || true
      elif [[ -f /etc/apt/sources.list.d/debian.sources ]]; then
        "$PYTHON_BIN" - /etc/apt/sources.list.d/debian.sources <<'PY' || true
from pathlib import Path
import sys
p = Path(sys.argv[1])
lines = []
for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
    if raw.startswith("Components:"):
        comps = raw.split(":", 1)[1].split()
        for req in ("main", "contrib", "non-free"):
            if req not in comps:
                comps.append(req)
        lines.append("Components: " + " ".join(comps))
    else:
        lines.append(raw)
p.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
      fi
    fi

    local apt_updated="false"
    local host_arch=""
    host_arch="$(dpkg --print-architecture 2>/dev/null || uname -m)"
    if [[ "$WITH_STEAMCMD" == "true" ]] && ! command -v steamcmd >/dev/null 2>&1; then
      if [[ "$host_arch" == "amd64" || "$host_arch" == "i386" || "$host_arch" == "x86_64" ]]; then
        if [[ "$DRY_RUN" == "true" ]]; then
          printf '[DRY-RUN] dpkg --add-architecture i386\n'
          if [[ "$DISTRO_ID" == "ubuntu" ]]; then
            printf '[DRY-RUN] add-apt-repository -y multiverse\n'
          fi
        else
          dpkg --add-architecture i386 || true
          if [[ "$DISTRO_ID" == "ubuntu" ]]; then
            if ! command -v add-apt-repository >/dev/null 2>&1; then
              apt-get update && apt_updated="true"
              DEBIAN_FRONTEND=noninteractive apt-get install -y software-properties-common || true
            fi
            if command -v add-apt-repository >/dev/null 2>&1; then
              add-apt-repository -y multiverse && apt_updated="true" || true
            fi
          fi
          # Unattended Valve EULA preseed when installing without tty or with -y
          if [[ "$NON_INTERACTIVE" == "true" || "$DEFAULT_WEBUI_PREP" == "true" || ! -t 0 ]]; then
            echo "steam steam/question select I AGREE" | debconf-set-selections || true
            echo "steam steam/license note" | debconf-set-selections || true
          fi
        fi
        pkgs+=(steamcmd)
      else
        log_info "Skipping steamcmd apt package on non-x86 architecture (${host_arch})."
      fi
    fi

    if [[ "$DRY_RUN" == "true" ]]; then
      printf '[DRY-RUN] apt-get update\n'
      printf '[DRY-RUN] DEBIAN_FRONTEND=noninteractive apt-get install -y %s\n' "${pkgs[*]} ${optional_pkgs[*]}"
      if [[ "$WITH_INCUS" == "true" ]]; then
        printf '[DRY-RUN] apt-get install -y incus-ui-canonical  # if available in apt repos\n'
      fi
    else
      if [[ "$apt_updated" != "true" ]]; then
        apt-get update
      fi
      local opt_p
      for opt_p in "${optional_pkgs[@]}"; do
        if apt_has_candidate "$opt_p"; then
          pkgs+=("$opt_p")
        fi
      done
      DEBIAN_FRONTEND=noninteractive apt-get install -y "${pkgs[@]}"
      if [[ "$WITH_INCUS" == "true" ]]; then
        install_incus_ui_pkg_if_available
      fi
    fi
  elif [[ "$PKG_MGR" == "dnf" ]]; then
    local pkgs=(python3 git curl ntfs-3g e2fsprogs gdisk parted smartmontools targetcli python3-rtslib cockpit kpartx lsof psmisc lz4-libs)
    if [[ "$INSTALL_LVM" == "true" ]]; then
      pkgs+=(lvm2 device-mapper-persistent-data mdadm)
    fi
    if [[ "$INSTALL_ZFS" == "true" ]] && ! command -v zpool >/dev/null 2>&1; then
      log_warn "OpenZFS on Fedora/RHEL requires the OpenZFS repo package (zfs); ensure zpool/zfs are installed."
    fi
    if [[ "$WITH_BUILD_DEPS" == "true" ]]; then
      pkgs+=(gcc gcc-c++ cmake pkgconfig openssl-devel sqlite-devel protobuf-compiler)
    fi
    if [[ "$WITH_INCUS" == "true" ]]; then
      pkgs+=(incus qemu-kvm edk2-ovmf)
    fi
    run_cmd dnf install -y "${pkgs[@]}"
  elif [[ "$PKG_MGR" == "pacman" ]]; then
    local pkgs=(python git curl ntfs-3g e2fsprogs gptfdisk parted smartmontools targetcli-fb python-rtslib-fb cockpit multipath-tools lsof psmisc lz4 sqlite)
    if [[ "$INSTALL_LVM" == "true" ]]; then
      pkgs+=(lvm2 thin-provisioning-tools mdadm)
    fi
    if [[ "$WITH_INCUS" == "true" ]]; then
      pkgs+=(incus qemu-full edk2-ovmf)
    fi
    run_cmd pacman -Sy --needed --noconfirm "${pkgs[@]}"
  else
    log_warn "Unsupported package manager (${PKG_MGR}); verify required tools manually with './install.sh --check'."
  fi
}

step_env_and_scripts() {
  log_step "Preparing Scripts, State Directories & .env"

  local chmod_targets=(
    "${SCRIPT_DIR}/install.sh"
    "${SCRIPT_DIR}/install_schedule.sh"
    "${SCRIPT_DIR}/install_watcher.sh"
    "${SCRIPT_DIR}/clone_serving.py"
    "${SCRIPT_DIR}/refresh_clones.py"
    "${SCRIPT_DIR}/watch_clones.py"
    "${SCRIPT_DIR}/update_all_games.py"
    "${SCRIPT_DIR}/manage_games.py"
    "${SCRIPT_DIR}/maintenance_mount.py"
    "${SCRIPT_DIR}/merge_clone_changes.py"
    "${SCRIPT_DIR}/win_redirects.py"
    "${SCRIPT_DIR}/ai_advisor.py"
    "${SCRIPT_DIR}/cockpit/install_cockpit.sh"
    "${SCRIPT_DIR}/cockpit/nas_cockpit_api.py"
    "${SCRIPT_DIR}/cockpit-incus/install_incus_cockpit.sh"
    "${SCRIPT_DIR}/hoyo_sophon/setup_backend.sh"
    "${SCRIPT_DIR}/agl_nas/setup_backend.sh"
    "${SCRIPT_DIR}/wine/install_wine_deps.sh"
    "${SCRIPT_DIR}/wine/setup_wine.sh"
    "${SCRIPT_DIR}/wine/update-wine.sh"
  )
  local existing_chmod=()
  local f
  for f in "${chmod_targets[@]}"; do
    [[ -f "$f" ]] && existing_chmod+=("$f")
  done
  if [[ ${#existing_chmod[@]} -gt 0 ]]; then
    run_cmd chmod +x "${existing_chmod[@]}"
  fi

  run_cmd mkdir -p /var/lib/nas-game-updater "${SCRIPT_DIR}/logs"
  if [[ "$DRY_RUN" != "true" ]]; then
    chown "$RUN_AS_USER:$RUN_AS_USER" "${SCRIPT_DIR}/logs" 2>/dev/null || true
  fi

  if [[ ! -f "$ENV_FILE" ]]; then
    if [[ -f "$ENV_EXAMPLE" ]]; then
      run_cmd cp "$ENV_EXAMPLE" "$ENV_FILE"
    else
      if [[ "$DRY_RUN" == "true" ]]; then
        printf '[DRY-RUN] touch %s\n' "$ENV_FILE"
      else
        : > "$ENV_FILE"
      fi
    fi
    run_cmd chmod 600 "$ENV_FILE"
    if [[ "$DRY_RUN" != "true" ]]; then
      chown "$RUN_AS_USER:$RUN_AS_USER" "$ENV_FILE" 2>/dev/null || true
    fi
    log_ok "Initialized ${ENV_FILE}"
  else
    log_info "Keeping existing ${ENV_FILE}"
  fi

  local steam_user_eff="$OPT_STEAM_USER"
  if [[ -z "$steam_user_eff" ]]; then
    steam_user_eff="$(read_env_key "STEAM_USER" || true)"
  fi
  if [[ -z "$steam_user_eff" ]]; then
    steam_user_eff="auto"
  fi

  local env_backend_val=""
  if [[ "$WRITE_BACKEND_TO_ENV" == "true" ]]; then
    env_backend_val="$EFFECTIVE_BACKEND"
  fi

  if [[ "$DRY_RUN" == "true" ]]; then
    printf '[DRY-RUN] upsert %s: NAS_RUN_AS_USER=%s STEAM_USER=%s' \
      "$ENV_FILE" "$RUN_AS_USER" "$steam_user_eff"
    [[ -n "$env_backend_val" ]] && printf ' NAS_STORAGE_BACKEND=%s' "$env_backend_val"
    [[ -n "$OPT_VG" ]] && printf ' NAS_VG=%s' "$OPT_VG"
    [[ -n "$OPT_ZFS_POOL" ]] && printf ' NAS_ZFS_POOL=%s' "$OPT_ZFS_POOL"
    [[ -n "$OPT_ZFS_PARENT" ]] && printf ' NAS_ZFS_PARENT_DATASET=%s' "$OPT_ZFS_PARENT"
    [[ -n "$OPT_MASTER_LV" ]] && printf ' NAS_MASTER_LV=%s' "$OPT_MASTER_LV"
    [[ -n "$OPT_CLONES" ]] && printf ' NAS_CLONES=%s' "$OPT_CLONES"
    [[ -n "$OPT_STEAM_STAGING" ]] && printf ' STEAM_DOWNLOAD_STAGING=%s' "$OPT_STEAM_STAGING"
    printf '\n'
  else
    "$PYTHON_BIN" - "$SCRIPT_DIR" "$ENV_FILE" "$RUN_AS_USER" "$steam_user_eff" "$env_backend_val" \
      "$OPT_VG" "$OPT_ZFS_POOL" "$OPT_ZFS_PARENT" "$OPT_MASTER_LV" "$OPT_CLONES" "$OPT_STEAM_STAGING" <<'PY'
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
env_path = Path(sys.argv[2])
import nas_common as nc

updates = {
    "NAS_RUN_AS_USER": sys.argv[3],
    "STEAM_USER": sys.argv[4],
}
optional = [
    ("NAS_STORAGE_BACKEND", sys.argv[5]),
    ("NAS_VG", sys.argv[6]),
    ("NAS_ZFS_POOL", sys.argv[7]),
    ("NAS_ZFS_PARENT_DATASET", sys.argv[8]),
    ("NAS_MASTER_LV", sys.argv[9]),
    ("NAS_CLONES", sys.argv[10]),
    ("STEAM_DOWNLOAD_STAGING", sys.argv[11]),
]
for k, v in optional:
    if v:
        updates[k] = v

nc.upsert_env_file(env_path, updates, default_mode=0o600, owner_user=sys.argv[3])
PY
    log_ok "Updated ${ENV_FILE} (NAS_RUN_AS_USER=${RUN_AS_USER})."
  fi
}

step_storage_services() {
  log_step "Loading Kernel Modules & Enabling Storage Boot Services (lvm=${INSTALL_LVM}, zfs=${INSTALL_ZFS})"

  if command -v modprobe >/dev/null 2>&1; then
    for mod in configfs target_core_mod iscsi_target_mod; do
      if [[ "$DRY_RUN" == "true" ]]; then
        printf '[DRY-RUN] modprobe %s\n' "$mod"
      else
        modprobe "$mod" 2>/dev/null || true
      fi
    done
    if [[ "$INSTALL_ZFS" == "true" ]]; then
      if [[ "$DRY_RUN" == "true" ]]; then
        printf '[DRY-RUN] modprobe zfs\n'
      else
        modprobe zfs 2>/dev/null || log_warn "Could not load 'zfs' kernel module right now (check zfs-dkms / kernel headers if using OpenZFS)."
      fi
    fi
  fi

  if [[ "$DRY_RUN" != "true" ]] && [[ -d /sys/kernel/config ]] && ! mountpoint -q /sys/kernel/config 2>/dev/null; then
    mount -t configfs none /sys/kernel/config 2>/dev/null || true
  fi

  if [[ "$DRY_RUN" == "true" ]]; then
    if [[ "$INSTALL_LVM" == "true" ]]; then
      printf '[DRY-RUN] systemctl enable --now lvm2-monitor.service\n'
      printf '[DRY-RUN] systemctl enable --now mdmonitor.service  # if MD RAID arrays exist\n'
    fi
    if [[ "$INSTALL_ZFS" == "true" ]]; then
      printf '[DRY-RUN] systemctl enable zfs-import-cache.service (or zfs-import-scan.service)\n'
      printf '[DRY-RUN] systemctl enable zfs-volumes.target zfs.target\n'
      "$PYTHON_BIN" - "$ZFS_MOD" <<'PY'
import importlib.util, sys
spec = importlib.util.spec_from_file_location("zfs_backend", sys.argv[1])
zb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(zb)
for c in zb.ensure_mdadm_zfs_boot_ordering(dry_run=True)["commands"]:
    print(f"[DRY-RUN] {c}")
PY
    fi
    return 0
  fi

  if ! command -v systemctl >/dev/null 2>&1; then
    log_warn "systemctl not available; skipping systemd storage service setup."
    return 0
  fi

  if [[ "$INSTALL_LVM" == "true" ]]; then
    if systemctl list-unit-files lvm2-monitor.service --no-legend 2>/dev/null | grep -q .; then
      systemctl enable --now lvm2-monitor.service || true
    fi
    if systemctl list-unit-files mdmonitor.service --no-legend 2>/dev/null | grep -q .; then
      if [[ -f /etc/mdadm/mdadm.conf ]] || grep -q '^md[0-9]' /proc/mdstat 2>/dev/null; then
        systemctl enable --now mdmonitor.service || true
      fi
    fi
  fi

  if [[ "$INSTALL_ZFS" == "true" ]]; then
    local zfs_import_unit=""
    if [[ -f /etc/zfs/zpool.cache ]] && systemctl list-unit-files zfs-import-cache.service --no-legend 2>/dev/null | grep -q .; then
      zfs_import_unit="zfs-import-cache.service"
    elif systemctl list-unit-files zfs-import-scan.service --no-legend 2>/dev/null | grep -q .; then
      zfs_import_unit="zfs-import-scan.service"
    elif systemctl list-unit-files zfs-import-cache.service --no-legend 2>/dev/null | grep -q .; then
      zfs_import_unit="zfs-import-cache.service"
    fi
    if [[ -n "$zfs_import_unit" ]]; then
      systemctl enable "$zfs_import_unit" || true
    fi
    for zu in zfs-volumes.target zfs.target; do
      if systemctl list-unit-files "$zu" --no-legend 2>/dev/null | grep -q .; then
        local zstate
        zstate="$(systemctl is-enabled "$zu" 2>/dev/null || true)"
        if [[ "$zstate" == "masked" ]]; then
          systemctl unmask "$zu" || true
        fi
        if [[ "$zstate" == "disabled" || "$zstate" == "masked" ]]; then
          systemctl enable "$zu" || true
        fi
      fi
    done
    "$PYTHON_BIN" - "$SCRIPT_DIR" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import zfs_backend as zb
zb.ensure_mdadm_zfs_boot_ordering(dry_run=False)
PY
    log_ok "Configured OpenZFS boot import/volume targets and mdadm ordering."
  fi
}

step_cockpit() {
  log_step "Installing & Enabling Cockpit WebUI"
  if [[ "$DRY_RUN" == "true" ]]; then
    printf '[DRY-RUN] systemctl enable --now cockpit.socket\n'
  elif command -v systemctl >/dev/null 2>&1; then
    if systemctl list-unit-files cockpit.socket --no-legend 2>/dev/null | grep -q .; then
      systemctl enable --now cockpit.socket
    else
      log_warn "cockpit.socket not found; install package 'cockpit' to enable the WebUI."
    fi
  fi

  run_cmd bash "${SCRIPT_DIR}/cockpit/install_cockpit.sh"

  if [[ "$WITH_INCUS" == "true" ]] || command -v incus >/dev/null 2>&1; then
    if [[ -f "${SCRIPT_DIR}/cockpit-incus/install_incus_cockpit.sh" ]]; then
      run_cmd bash "${SCRIPT_DIR}/cockpit-incus/install_incus_cockpit.sh"
    fi
  fi
}

step_incus() {
  log_step "Setting Up Incus & Cockpit Incus UI Plugin"
  if [[ "$PKG_MGR" == "apt" ]]; then
    if [[ "$DRY_RUN" == "true" ]]; then
      printf '[DRY-RUN] apt-get update && apt-get install -y incus qemu-system-x86 ovmf\n'
      printf '[DRY-RUN] apt-get install -y incus-ui-canonical  # if available in apt repos\n'
    else
      apt-get update
      DEBIAN_FRONTEND=noninteractive apt-get install -y incus qemu-system-x86 ovmf
      install_incus_ui_pkg_if_available
    fi
  fi
  if getent group incus-admin >/dev/null 2>&1; then
    if [[ "$DRY_RUN" == "true" ]]; then
      printf '[DRY-RUN] usermod -aG incus-admin %s\n' "$RUN_AS_USER"
    else
      usermod -aG incus-admin "$RUN_AS_USER" 2>/dev/null || true
    fi
  elif [[ "$DRY_RUN" == "true" ]]; then
    printf '[DRY-RUN] usermod -aG incus-admin %s  # if incus-admin group exists\n' "$RUN_AS_USER"
  fi
  if [[ -f "${SCRIPT_DIR}/cockpit-incus/install_incus_cockpit.sh" ]]; then
    run_cmd bash "${SCRIPT_DIR}/cockpit-incus/install_incus_cockpit.sh"
  fi
}

run_as_target_user() {
  if [[ "${EUID:-$(id -u)}" -ne 0 && "$(id -un)" == "$RUN_AS_USER" ]]; then
    "$@"
  else
    runuser -u "$RUN_AS_USER" -- "$@"
  fi
}

rust_version_ok() {
  local rustc_bin="$1"
  [[ -x "$rustc_bin" ]] || return 1
  local ver
  ver="$("$rustc_bin" --version 2>/dev/null | awk '{print $2}' || true)"
  [[ -n "$ver" ]] || return 1
  "$PYTHON_BIN" - "$ver" <<'PY'
import sys
parts = [int(p) for p in sys.argv[1].split("-", 1)[0].split(".")[:2]]
sys.exit(0 if tuple(parts) >= (1, 85) else 1)
PY
}

ensure_rust_if_requested() {
  local run_as_home="$1"
  local user_cargo="${run_as_home}/.cargo/bin/cargo"
  local user_rustc="${run_as_home}/.cargo/bin/rustc"
  if [[ -x "$user_cargo" ]] && rust_version_ok "$user_rustc"; then
    return 0
  fi
  local sys_cargo sys_rustc
  sys_cargo="$(command -v cargo || true)"
  sys_rustc="$(command -v rustc || true)"
  if [[ -n "$sys_cargo" && -n "$sys_rustc" ]] && rust_version_ok "$sys_rustc"; then
    return 0
  fi
  if [[ "$WITH_RUSTUP" != "true" ]]; then
    return 1
  fi
  if [[ "$DRY_RUN" == "true" ]]; then
    printf '[DRY-RUN] runuser -u %s -- sh -c "curl --proto '\''=https'\'' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y"\n' "$RUN_AS_USER"
    return 0
  fi
  if command -v curl >/dev/null 2>&1; then
    log_info "Installing/updating Rust toolchain (>= 1.85) via rustup for ${RUN_AS_USER}..."
    run_as_target_user sh -c 'curl --proto "=https" --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y'
    return $?
  fi
  return 1
}

step_hoyo_backend() {
  log_step "Checking / Building HoYoPlay Sophon Backend"
  local run_as_home
  run_as_home="$(eval echo "~${RUN_AS_USER}" 2>/dev/null || echo "$HOME")"
  local hoyo_bin="${SCRIPT_DIR}/hoyo_sophon/bin/sophon-tools"
  local hoyo_dl="${SCRIPT_DIR}/hoyo_sophon/bin/Sophon.Downloader"

  if [[ -x "$hoyo_bin" || -x "$hoyo_dl" ]]; then
    log_ok "HoYoPlay Sophon backend already installed."
    return 0
  fi

  if ensure_rust_if_requested "$run_as_home"; then
    if [[ "$DRY_RUN" == "true" ]]; then
      printf '[DRY-RUN] runuser -u %s -- env PATH="%s/.cargo/bin:$PATH" bash %s sophon-tools\n' \
        "$RUN_AS_USER" "$run_as_home" "${SCRIPT_DIR}/hoyo_sophon/setup_backend.sh"
    else
      if run_as_target_user env "PATH=${run_as_home}/.cargo/bin:${PATH}" \
        bash "${SCRIPT_DIR}/hoyo_sophon/setup_backend.sh" sophon-tools; then
        log_ok "Built HoYoPlay sophon-tools backend."
      else
        log_warn "sophon-tools build failed (retry later with ./hoyo_sophon/setup_backend.sh sophon-tools)."
        [[ "$DEFAULT_WEBUI_PREP" == "true" ]] || return 1
      fi
    fi
  elif command -v dotnet >/dev/null 2>&1; then
    if [[ "$DRY_RUN" == "true" ]]; then
      printf '[DRY-RUN] runuser -u %s -- bash %s sophon-downloader\n' \
        "$RUN_AS_USER" "${SCRIPT_DIR}/hoyo_sophon/setup_backend.sh"
    else
      if run_as_target_user bash "${SCRIPT_DIR}/hoyo_sophon/setup_backend.sh" sophon-downloader; then
        log_ok "Built HoYoPlay sophon-downloader backend."
      else
        log_warn "sophon-downloader build failed (retry later with ./hoyo_sophon/setup_backend.sh sophon-downloader)."
        [[ "$DEFAULT_WEBUI_PREP" == "true" ]] || return 1
      fi
    fi
  else
    log_info "Neither cargo (Rust) nor dotnet is installed; skipping HoYoPlay Sophon build (pass --with-rustup --hoyo or build later as ${RUN_AS_USER})."
  fi
}

step_agl_backend() {
  log_step "Checking / Building Headless AGL Runner"
  local run_as_home
  run_as_home="$(eval echo "~${RUN_AS_USER}" 2>/dev/null || echo "$HOME")"
  local agl_bin="${SCRIPT_DIR}/agl_nas/bin/agl-nas-runner"

  if [[ -x "$agl_bin" ]]; then
    log_ok "AGL headless runner already installed."
    return 0
  fi

  if ensure_rust_if_requested "$run_as_home"; then
    if [[ "$DRY_RUN" == "true" ]]; then
      printf '[DRY-RUN] runuser -u %s -- env PATH="%s/.cargo/bin:$PATH" bash %s\n' \
        "$RUN_AS_USER" "$run_as_home" "${SCRIPT_DIR}/agl_nas/setup_backend.sh"
    else
      if run_as_target_user env "PATH=${run_as_home}/.cargo/bin:${PATH}" \
        bash "${SCRIPT_DIR}/agl_nas/setup_backend.sh"; then
        log_ok "Built AGL headless runner."
      else
        log_warn "AGL runner build failed (retry later with ./agl_nas/setup_backend.sh)."
        [[ "$DEFAULT_WEBUI_PREP" == "true" ]] || return 1
      fi
    fi
  else
    log_info "cargo (Rust) not installed; skipping AGL runner build (pass --with-rustup --agl or run ./agl_nas/setup_backend.sh later if needed)."
  fi
}

step_timers() {
  log_step "Installing & Enabling Split Update Timers"
  export RUN_AS_USER
  if [[ "$DRY_RUN" == "true" ]]; then
    printf '[DRY-RUN] bash %s\n' "${SCRIPT_DIR}/install_schedule.sh"
  else
    bash "${SCRIPT_DIR}/install_schedule.sh"
  fi
}

step_watcher() {
  log_step "Installing & Enabling iSCSI Clone Disconnect Watcher"
  [[ -n "$OPT_CLONES" ]] && export WATCH_CLONES="$OPT_CLONES"
  if [[ "$DRY_RUN" == "true" ]]; then
    printf '[DRY-RUN] bash %s\n' "${SCRIPT_DIR}/install_watcher.sh"
  else
    bash "${SCRIPT_DIR}/install_watcher.sh"
  fi
}

step_boot_persistence() {
  local targets=()
  if [[ "$INSTALL_LVM" == "true" && "$INSTALL_ZFS" == "true" ]]; then
    targets=("lvm" "zfs")
  else
    targets=("$EFFECTIVE_BACKEND")
  fi

  local b
  for b in "${targets[@]}"; do
    log_step "Configuring LIO iSCSI Auto-Serve on Every Reboot (backend=${b})"
    local cmd=("$PYTHON_BIN" "$SERVING" ensure-boot-persistence --storage-backend "$b")
    [[ -n "$OPT_VG" ]] && cmd+=(--vg "$OPT_VG")
    [[ -n "$OPT_CLONES" ]] && cmd+=(--clones "$OPT_CLONES")
    if [[ "$DRY_RUN" == "true" ]]; then
      cmd+=(--dry-run)
      printf '[DRY-RUN] %s\n' "${cmd[*]}"
      if ! NAS_ENV_FILE="$ENV_FILE" "${cmd[@]}" 2>/dev/null; then
        printf '[DRY-RUN] write /etc/systemd/system/rtslib-fb-targetctl.service.d/10-nas-storage-order.conf\n'
        printf '[DRY-RUN] systemctl daemon-reload\n'
        printf '[DRY-RUN] systemctl enable rtslib-fb-targetctl.service\n'
        if [[ "$b" == "zfs" ]]; then
          printf '[DRY-RUN] configure ZFS import/volumes/mdadm boot ordering + targetcli saveconfig\n'
        else
          printf '[DRY-RUN] clear LVM activation-skip (lvchange -kn -ay) + lvm2-monitor.service + targetcli saveconfig\n'
        fi
      fi
    else
      if ! NAS_ENV_FILE="$ENV_FILE" "${cmd[@]}"; then
        log_warn "LIO boot persistence could not be fully configured yet for backend=${b} (verify targetcli-fb is installed)."
      fi
    fi
  done
}

step_wine() {
  log_step "Installing & Configuring Headless Wine/Proton FC Online Runtime"
  if [[ "$DRY_RUN" == "true" ]]; then
    printf '[DRY-RUN] bash %s\n' "${SCRIPT_DIR}/wine/install_wine_deps.sh"
    printf '[DRY-RUN] runuser -u %s -- bash %s\n' "$RUN_AS_USER" "${SCRIPT_DIR}/wine/setup_wine.sh"
  else
    bash "${SCRIPT_DIR}/wine/install_wine_deps.sh"
    runuser -u "$RUN_AS_USER" -- bash "${SCRIPT_DIR}/wine/setup_wine.sh"
  fi
}

print_webui_ready_banner() {
  if [[ "$DRY_RUN" == "true" ]]; then
    log_step "Dry-Run Complete"
    echo "Run 'sudo ./install.sh' to apply these steps on your NAS."
    return 0
  fi

  local nas_ip
  nas_ip="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  nas_ip="${nas_ip:-<NAS-IP>}"

  log_step "Installation Ready — Finish Setup in Cockpit WebUI"
  if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -qi "Status: active"; then
    if ! ufw status 2>/dev/null | grep -qE "3260|9090"; then
      log_warn "UFW firewall is active. Allow iSCSI (3260/tcp) and Cockpit (9090/tcp) on your LAN:"
      echo "  sudo ufw allow from 192.168.1.0/24 to any port 3260 proto tcp comment 'iSCSI LAN'"
      echo "  sudo ufw allow from 192.168.1.0/24 to any port 9090 proto tcp comment 'Cockpit LAN'"
    fi
  fi

  echo "Cockpit WebUI: https://${nas_ip}:9090"
  echo "  1. Sign in as '${RUN_AS_USER}' and turn on 'Administrative Access'."
  echo "  2. Open 'NAS Game Updater' in the sidebar and use the Guided Setup Tour (or Storage & Disks)"
  echo "     to set up your OpenZFS pool or LVM thin pool, master volume, PC clones, watcher & timers."
  echo "  3. Whenever clones are created in Cockpit, LIO + LVM/ZFS reboot auto-serve is wired automatically"
  echo "     and controlled via the 'Auto-serve clones on every reboot' checkbox on the Clones tab."
}

detect_distro
resolve_run_as_user
resolve_backends

if [[ "$DO_CHECK" == "true" ]]; then
  step_check
  exit $?
fi

if [[ "$DRY_RUN" != "true" && "${EUID:-$(id -u)}" -ne 0 ]]; then
  local_needs_root="false"
  if [[ "$DO_PACKAGES" == "true" || "$DO_ENV" == "true" || "$DO_STORAGE_SERVICES" == "true" || \
        "$DO_COCKPIT" == "true" || "$DO_INCUS" == "true" || "$DO_TIMERS" == "true" || \
        "$DO_WATCHER" == "true" || "$DO_BOOT_PERSISTENCE" == "true" || "$DO_WINE" == "true" ]]; then
    local_needs_root="true"
  fi
  if [[ "$local_needs_root" == "true" ]]; then
    echo "Error: Run with sudo:  sudo $0 $*" >&2
    echo "Or preview:            $0 --dry-run $*" >&2
    exit 1
  fi
fi

[[ "$DO_PACKAGES" == "true" ]] && step_packages
[[ "$DO_ENV" == "true" ]] && step_env_and_scripts
[[ "$DO_STORAGE_SERVICES" == "true" ]] && step_storage_services
[[ "$DO_COCKPIT" == "true" ]] && step_cockpit
[[ "$DO_INCUS" == "true" ]] && step_incus
[[ "$DO_HOYO" == "true" ]] && step_hoyo_backend
[[ "$DO_AGL" == "true" ]] && step_agl_backend
[[ "$DO_TIMERS" == "true" ]] && step_timers
[[ "$DO_WATCHER" == "true" ]] && step_watcher
[[ "$DO_BOOT_PERSISTENCE" == "true" ]] && step_boot_persistence
[[ "$DO_WINE" == "true" ]] && step_wine

if [[ "$DEFAULT_WEBUI_PREP" == "true" ]]; then
  print_webui_ready_banner
fi
