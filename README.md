# NAS Game Updater

Unified multi-PC gaming NAS automation for **SteamLibrary**, **HoYoPlay**, **Anime Games Launcher (AGL)**, and **Windows VM games** (such as **FC Online**) stored on one master LVM thin volume (`vg_raid0/lv_game_master`) and served to Windows, Linux, and dual-boot gaming PCs over iSCSI thin clones (`lv_game_pc1..3`).

Includes a **Cockpit WebUI** (`NAS Game Updater`), a standalone **Incus** Cockpit plugin, full **RAID / LVM / Thin Pool / SSD Cache / SMART** disk management, **Smart Multi-Clone Auto-Merge**, **Windows Junction (`mklink /J`) ↔ Linux Symlink** local-data redirects, and an optional **local AI Mode** (`Ollama` + `Ludusavi` + `SearXNG`).

---

## Quick Install & Getting Started (5-Minute Setup)

Run the first-time installer on a fresh **Ubuntu Server 24.04 LTS** (or Debian 12/13) NAS host as your normal non-root `sudo` user:

```bash
git clone <your-repo-url> ~/nas_updater
cd ~/nas_updater
sudo ./install.sh
```

- **With no parameters (`sudo ./install.sh`):** installs the **Cockpit WebUI**, all required packages/tools/scripts for **both OpenZFS and LVM**, initializes `.env`, and configures LIO reboot auto-serve — then opens setup in the Cockpit WebUI (`https://<NAS-IP>:9090`).
- **With action parameters (`sudo ./install.sh --<action>`):** runs only the command bound to that parameter (e.g., `--cockpit`, `--packages`, `--env`, `--storage-services`, `--boot-persistence`, `--hoyo`, `--agl`, `--incus`, `--timers`, `--watcher`, `--wine`, `--all`, or `--check`; combine with `--dry-run` to preview or `--backend lvm|zfs|both`).

Or run the individual steps manually:

### 1. Install Required Packages
```bash
sudo dpkg --add-architecture i386 && sudo add-apt-repository -y multiverse && sudo apt update
sudo apt install -y python3 git curl lvm2 thin-provisioning-tools kpartx ntfs-3g \
  gdisk parted mdadm smartmontools targetcli-fb python3-rtslib-fb steamcmd cockpit

# For OpenZFS backend (optional / alternative to LVM):
sudo apt install -y zfsutils-linux

# Optional — only needed for Windows Updater VM (tiny10) & Cockpit Incus UI:
sudo apt install -y incus incus-ui-canonical qemu-system-x86 ovmf
sudo usermod -aG incus-admin "$USER"
```

### 2. Clone Repo & Configure `.env`
```bash
git clone <your-repo-url> ~/nas_updater
cd ~/nas_updater
cp .env.example .env && chmod 600 .env
# Edit .env: set NAS_RUN_AS_USER=<your-linux-user> and STEAM_USER=auto
nano .env
```

### 3. Install Cockpit WebUI & Set Up Disks / iSCSI Clones
```bash
sudo systemctl enable --now cockpit.socket
sudo ./cockpit/install_cockpit.sh                # 9-tab NAS Game Updater (/usr/share/cockpit/nas-game-updater)
sudo ./cockpit-incus/install_incus_cockpit.sh    # Optional: Incus sidebar plugin (/usr/share/cockpit/incus-ui)
```
Open **`https://<NAS-IP>:9090`**, enable **Administrative Access**, open **NAS Game Updater → Storage & Disks**, and follow the built-in **From-Scratch NAS Setup Checklist** to create your RAID / LVM Thin Pool (`vg_raid0/thinpool_game`), master NTFS volume (`lv_game_master`), optional `ext4` Steam staging (`/mnt/steam-staging`), and iSCSI PC clones (`lv_game_pc1..3`). *(Prefer CLI? See [Page 2, Path B](docs/guide/02-linux-nas-os-and-storage-setup.md#3-path-b--manual-cli-storage--iscsi-setup).)*

### 4. Set Up SteamCMD & HoYoPlay Sophon
```bash
# Cache SteamCMD login once (as NAS_RUN_AS_USER, not root)
steamcmd +login <your_steam_username> +quit

# Build HoYoPlay Sophon backend (needs Rust/Cargo + cmake, protobuf-compiler, libssl-dev; or use sophon-downloader for .NET)
./hoyo_sophon/setup_backend.sh sophon-tools

# Build the headless Anime Games Launcher (AGL) runtime bridge (needs Rust/Cargo)
./agl_nas/setup_backend.sh
```

### 5. Enable Auto-Update Timers, Disconnect Watcher, Reboot Auto-Serve & Verify
```bash
sudo ./install_schedule.sh               # Split timers: vm (04:00,06:00,08:00), steam (10m), hoyo (10m)
sudo ./install_watcher.sh                # Refreshes a clone 5s after its PC disconnects
sudo ./clone_serving.py ensure-boot-persistence  # Enables LIO boot service, LVM/ZFS boot order & saveconfig.json

# Verify everything is healthy (read-only)
sudo ./clone_serving.py boot-status
sudo ./clone_serving.py status --include-master
sudo ./update_all_games.py --dry-run

# Install your first games (or use Cockpit Steam / HoYoPlay tabs)
sudo ./manage_games.py
```
*(Do **not** install `hoyo_sophon/install_cron.sh` separately; the split systemd timers serialize safely on `/run/lock/nas-game-updater.lock`.)*

### 6. Connect Your Gaming PCs (and Optional Windows VM)
- **Windows PC:** Run `powercfg /h off` in Admin CMD *(mandatory so shutdown logs out iSCSI)* → connect PC's target in **iSCSI Initiator** (`iscsicpl`, Favorite Targets) → assign `E:` → run `.\client\setup-windows-client.ps1 -InstallTask` to keep configs & shader caches on local `C:\GameData`.
- **Linux / Dual-Boot PC:** Configure and install [`client/nas-games-mount`](docs/guide/06-client-pc-setup-windows-and-linux.md#3-linux--dual-boot-gaming-pc-setup-clientnas-games-mount).
- **Windows-only games (e.g. FC Online):** Choose between **headless Wine/Proton** (`sudo ./wine/install_wine_deps.sh` then `./wine/setup_wine.sh` — see [`wine/README.md`](wine/README.md), zero Windows VM needed, with VNC/noVNC setup, live Cockpit screen preview, and MP4 recording) or the `tiny10` Incus VM ([Page 4](docs/guide/04-windows-vm-setup-incus.md) and [Page 5](docs/guide/05-writing-vm-game-update-scripts.md)).

---

## Complete Multi-Page Handbook

Want full step-by-step explanations, diagrams, VM scripting templates, and recovery procedures? Read the 9-page handbook:

| Page | Guide | What It Covers |
| :--- | :--- | :--- |
| **Page 1** | [Architecture, Hardware & Disk Planning](docs/guide/01-architecture-and-planning.md) | End-to-end architecture, safety locks, hardware/RAM sizing, RAID + thin-pool + `ext4` staging layout, defaults checklist. |
| **Page 2** | [Linux NAS OS, Storage (RAID/LVM) & iSCSI Setup](docs/guide/02-linux-nas-os-and-storage-setup.md) | Ubuntu/Debian packages, `.env`, Path A (Cockpit **Setup Mode** & guided RAID/LVM/iSCSI wizards) and Path B (full CLI `mdadm`/`lvm2`/`targetcli`). |
| **Page 3** | [Game Updaters, Schedules, Watcher & Cockpit WebUI](docs/guide/03-game-updaters-and-automation.md) | HoYoPlay Sophon build, SteamCMD login cache, `manage_games.py`, split systemd timers, disconnect watcher, tour of all 9 Cockpit tabs + Incus plugin. |
| **Page 4** | [Windows Updater VM (`tiny10`) Setup in Incus](docs/guide/04-windows-vm-setup-incus.md) | Installing Incus, creating `tiny10`, raw `lv_game_master` passthrough, QEMU COM1 serial logging, `powercfg /h off`, elevated Task Scheduler, FC Online setup. |
| **Page 5** | [How to Write Simple Scripts to Update Games in the VM](docs/guide/05-writing-vm-game-update-scripts.md) | Host ↔ VM COM1/`STATUS=` contract, minimal Python template, pure PowerShell template, GUI (`pyautogui` + OpenCV) best practices, multi-game runner, `ProgramData` sync, wiring new phases into Cockpit. |
| **Page 6** | [Client Gaming PC Setup (Windows, Linux & Dual-Boot)](docs/guide/06-client-pc-setup-windows-and-linux.md) | Windows iSCSI + `powercfg /h off`, `setup-master-junctions.ps1`, silent logon `setup-windows-client.ps1`, Linux/dual-boot `nas-games-mount` (OpenRC & systemd), Steam `compatdata`, Anime Games Launcher binds. |
| **Page 7** | [Day-2 Operations: Clone Changes, AI Mode & Maintenance](docs/guide/07-clone-changes-ai-mode-and-operations.md) | Clone serving/refresh, host maintenance mounts, Smart Multi-Clone Auto-Merge (`master_gen`), AI Mode (`off`/`advisory`/`on`, 2-pass scan, Ollama pull, 30-min VM guard, rollback), SMART/RAID monitoring. |
| **Page 8** | [Troubleshooting, Recovery & Reference Map](docs/guide/08-troubleshooting-and-recovery.md) | Symptom → cause → fix playbook (dirty NTFS, thin pool 95%, COM1 permissions, slow NTFS Steam installs, junction crash recovery, AI revert) + complete file/lock/systemd reference. |
| **Page 9** | [Guide for Updating `README.md` & Project Docs](docs/guide/09-maintaining-readme-and-docs.md) | Documentation architecture, change-to-docs update matrix, automated code-default drift checks, and link verification workflow. |

**Additional docs:** [SteamCMD Updater](steamcmd/README.md) · [HoYoPlay Sophon Updater](hoyo_sophon/README.md) · [AGL Headless Integration](agl_nas/README.md) · [Dev/Test Loop (`dev/nas`)](dev/README.md) · [NTFS Staging Benchmark](docs/pgr-slow-update-ntfs.md)

---

## How It Works

1. **Linux Host Updates (`update_all_games.py`)**: Acquires `/run/lock/nas-game-updater.lock`, verifies `tiny10` is `STOPPED`, maintenance mounts are OFF, and `thinpool_game` is `< 95%`, rename-stashes Windows NTFS junctions safely (`win_redirects.py`), mounts `lv_game_master` (`ntfs3`), updates `hoyo/`, `AnimeGames/` via the pinned headless AGL runtime bridge, and `SteamLibrary/` as `NAS_RUN_AS_USER` (using optional `ext4` `STEAM_DOWNLOAD_STAGING`), runs `fstrim` + `sync`, restores junctions, and unmounts.
2. **FC Online / Windows VM Updates (`wine/fco_update_wine.py` or `fco/update-fco.sh` + `fco/fco_update.py`)**: Either runs Garena (`gxxupdate.exe`) inside headless Wine/Proton during Phase 1 (`FCO_BACKEND=wine`, with OCR detection, VNC/noVNC setup, live Cockpit preview, and MP4 video recording) or unloads Ollama, boots Incus VM `tiny10`, streams COM1 logs (`/tmp/fco_vm_status.log`), and waits for clean shutdown (`STATUS=UPDATED` / `STATUS=NO_UPDATE`).
3. **Clone Serving & Refresh (`clone_serving.py`, `refresh_clones.py`)**: Auto-discovers LIO (`targetcli-fb`) and `tgt` exports, recreates **idle** thin snapshots while preserving exact WWNs/ACLs/MappedLUNs, and safely skips connected (`ACTIVE`) or held clones.
4. **Disconnect Watcher (`watch_clones.py`)**: Systemd daemon (`nas-clone-watcher.service`) that runs Smart Auto-Merge, AI disconnect triage, review holds (`CLONE_CHANGE_HOLD_MIN`, default **30m**), and single-clone refresh **5s** after a client logs out of iSCSI — plus auto-refreshes clean idle siblings when master advances.
5. **Clone Changes & Smart Auto-Merge (`merge_clone_changes.py`)**: Whole-clone stoppable read-only scan + cherry-pick merge, OR per-clone whitelist auto-merge with multi-clone `master_gen` conflict resolution (first clean winner merges core updates while disjoint voice/option packs from multiple PCs are both kept). Executables, scripts, magic-byte binaries, symlinks, and unsafe paths are always blocked.
6. **Per-PC Local Configs & Shader Caches (`win_redirects.py`, `client/`)**: Keeps GPU shader caches and configs on each PC's local SSD (`C:\GameData` on Windows via `setup-windows-client.ps1`, `~/.local/share/nas-game-data` on Linux/dual-boot via `nas-games-mount`) while protecting Windows `mklink /J` junctions bit-for-bit across Linux mounts.
7. **Optional AI Mode (`ai_advisor.py`)**: 3-state (`off` / `advisory` / `on`) 2-pass classifier (Stage 1 deterministic rules + Ludusavi manifest -> Stage 2 folder cache + SearXNG + Ollama LLM, starter `qwen3.5:2b`) with streaming `ollama pull` in Cockpit, a **30-minute VM pre-start guard**, nightly batch timer (`nas-game-updater-ai.timer`), in-place re-evaluation, and full one-click **Revert** (with `.nas_ai_backups/` restore).
8. **Storage & Disk Management (`storage_manager.py`, `io_telemetry.py`) + Cockpit WebUI (`cockpit/`, `cockpit-incus/`)**: 9-tab Cockpit console covering from-scratch RAID/LVM/Thin Pool/SSD Cache/`ext4` staging provisioning, **NAS Setup Mode**, SMART & RAID health monitoring, batch/queued game installs, live physical-disk and **per-clone read/write/IOPS/latency** telemetry, shared LVM/OpenZFS cache hit/miss insights, **L1 ARC + L2ARC** dashboard status, and a standalone **Incus** VM sidebar app.

---

## Common CLI Commands

### Install & Manage Games (`manage_games.py`)
```bash
sudo ./manage_games.py                                         # Interactive TUI (Steam + HoYoPlay)
./manage_games.py --list-steam-branches 730                    # Read-only branch/build listing
sudo ./manage_games.py --install-steam 730 --branch public     # Install Steam AppID/DLC (--language, --validate)
sudo ./manage_games.py --install-hoyo nap_global --audio en-us,ja-jp
sudo ./manage_games.py --install-agl silver-palace          # Headless AGL integration game
sudo ./manage_games.py --uninstall-steam 730
```

### Run Updates Manually (`update_all_games.py`)
```bash
sudo ./update_all_games.py --dry-run                           # Full preflight check only
sudo ./update_all_games.py                                     # HoYo + AGL + Steam + FCO VM + idle clones
sudo ./update_all_games.py --only steam                        # Subset: hoyo, agl, steam, fco, clones (--skip-clones)
```

### Clone Serving, Reboot Auto-Serve, Refresh & Maintenance Mounts (`clone_serving.py`, `refresh_clones.py`, `maintenance_mount.py`)
```bash
sudo ./clone_serving.py status --include-master                # IDLE/ACTIVE state, targets, master quiescence
sudo ./clone_serving.py boot-status                            # Verify LIO + LVM/ZFS reboot auto-serve readiness
sudo ./clone_serving.py ensure-boot-persistence                # Enable LIO boot service, storage ordering & saveconfig.json
sudo ./refresh_clones.py                                       # Refresh idle clones (skips ACTIVE & held)
sudo ./refresh_clones.py --clones lv_game_pc1 --force --disconnect-clients
sudo ./refresh_clones.py --clones lv_game_pc1 --discard        # Clear review hold, disconnect, refresh

sudo ./maintenance_mount.py mount --target master              # Mount master RW at /mnt/game_master
sudo ./maintenance_mount.py mount --target lv_game_pc1         # Mount clone RW at /mnt/game_pc1
sudo ./maintenance_mount.py status
sudo ./maintenance_mount.py unmount --target lv_game_pc1       # Unmount & restore iSCSI (--force if busy)
```

### Clone Changes, Smart Auto-Merge & Redirects (`merge_clone_changes.py`, `win_redirects.py`)
```bash
sudo ./merge_clone_changes.py scan --clone lv_game_pc1         # Whole-clone read-only diff scan
sudo ./merge_clone_changes.py merge --clone lv_game_pc1 --path 'SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/Resources'
sudo ./merge_clone_changes.py set-auto-merge --clone lv_game_pc1 --enabled true
sudo ./merge_clone_changes.py set-protection --clone lv_game_pc1 --enabled true
sudo ./merge_clone_changes.py state --clone lv_game_pc1
sudo ./merge_clone_changes.py clear-hold --clone lv_game_pc1

./win_redirects.py list                                        # Show local config/shader-cache redirects
./win_redirects.py windows-setup-script --drive E:             # Print master mklink /J setup script
./win_redirects.py windows-client-script --drive E:            # Print client C:\GameData bootstrap script
sudo ./win_redirects.py recover                                # Crash-recover stashed Windows junctions
```

### Optional AI Mode (`ai_advisor.py`)
```bash
./ai_advisor.py pull-model --model qwen3.5:2b                  # Pull Ollama model
sudo ./ai_advisor.py sync-ludusavi                             # Download & index PCGamingWiki manifest
./ai_advisor.py test                                           # Check Ollama + SearXNG + Ludusavi
sudo ./ai_advisor.py set-mode --mode advisory --model qwen3.5:2b   # off | advisory | on
./ai_advisor.py decisions --limit 30                           # Inspect AI decision log
sudo ./ai_advisor.py reevaluate --id <decision_id>             # Re-evaluate error/pending decision in place
sudo ./ai_advisor.py revert --id <decision_id>                 # Revert applied rules & master file backups
sudo ./ai_advisor.py schedule --action install --times 03:15   # Nightly pending_llm batch timer
```

### Schedules, Watcher & Logs (`install_schedule.sh`, `install_watcher.sh`)
```bash
./install_schedule.sh --show-schedule
sudo ./install_schedule.sh --set-vm-times 03:00,06:00,09:00
sudo ./install_schedule.sh --set-steam-interval 15             # Allowed: 5,10,15,20,30,60..1440 (or 1h..24h)
sudo ./install_schedule.sh --set-hoyo-interval 30
sudo ./install_schedule.sh --disable-clone-refresh --config-only
sudo ./install_watcher.sh --config-only --disconnect-delay 10

# Logs
journalctl -u nas-game-updater-vm.service -n 200
journalctl -u nas-game-updater-steam.service -n 200
journalctl -u nas-game-updater-hoyo.service -n 200
journalctl -u nas-clone-watcher.service -f
```
Uninstall systemd units/plugins anytime with `--remove` (`install_schedule.sh`, `install_watcher.sh`, `cockpit/install_cockpit.sh`, `cockpit-incus/install_incus_cockpit.sh`).

---

## Defaults & Configuration Overrides

Precedence order: **CLI flags → shell environment / `/etc/default/*` → `.env` → built-in defaults / auto-detect**.

| Category | Defaults & Key Environment Variables |
| :--- | :--- |
| **Core Volumes & VM** | `NAS_VG=vg_raid0`, `NAS_THINPOOL_LV=thinpool_game`, `NAS_MASTER_LV=lv_game_master`, `NAS_CLONES=lv_game_pc1,lv_game_pc2,lv_game_pc3`, `NAS_MOUNT_DIR=/mnt/game_master`, `NAS_HOYO_SUBDIR=hoyo`, `NAS_AGL_SUBDIR=AnimeGames`, `NAS_STEAM_SUBDIR=SteamLibrary`, `NAS_VM_NAME=tiny10`, `NAS_RUN_AS_USER` (auto-detected) |
| **Steam & Telemetry** | `STEAM_USER=auto`, `STEAM_DOWNLOAD_STAGING` (optional `ext4` staging mount), `NAS_PROGRESS_MONITOR=true`, `NAS_PROGRESS_MONITOR_INTERVAL_SEC=1` |
| **Clone Changes & Maintenance** | `NAS_CLONE_STATE_DIR=/var/lib/nas-game-updater`, `CLONE_CHANGE_HOLD_MIN=30`, `MERGE_SCAN_ROOTS` (optional manual-scan filter), `NAS_MAINTENANCE_MOUNT_ROOT=/mnt`, `NAS_MAINTENANCE_STATE_DIR=/var/lib/nas-game-updater/maintenance` |
| **AI Mode (Optional)** | `NAS_AI_MODE=off`, `NAS_AI_PROVIDER=ollama`, `NAS_AI_MODEL=qwen3.5:2b`, `NAS_AI_OLLAMA_URL=http://127.0.0.1:11434`, `NAS_AI_KEEP_ALIVE=5m`, `NAS_AI_SCHEDULE_TIMES=03:15`, `NAS_AI_SEARXNG_URL=http://127.0.0.1:8080`, `NAS_AI_LUDUSAVI_URL` (PCGamingWiki manifest) |

See [`.env.example`](.env.example) for the ready-to-copy template, and [Page 9](docs/guide/09-maintaining-readme-and-docs.md) for how to keep this `README.md` and the multi-page handbook updated as the codebase evolves.
