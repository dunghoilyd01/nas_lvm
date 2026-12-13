# NAS Game Updater

Automates **HoYoPlay**, **Steam**, and **FC Online** updates on a master LVM volume (`vg_raid0/lv_game_master`), then refreshes idle iSCSI thin clones (`lv_game_pc1..3`) without interrupting connected PCs.

## How It Works

1. **Linux Updates (`update_all_games.py`)**: Acquires `/run/lock/nas-game-updater.lock`, checks `tiny10` is `STOPPED` and thin pool `< 95%`, mounts `lv_game_master` (`ntfs3`), updates `hoyo/` and `SteamLibrary/` as `NAS_RUN_AS_USER`, then runs `fstrim`, `sync`, and unmounts.
2. **FCO VM (`fco/update-fco.sh`)**: Confirms master LV is closed, boots Incus VM `tiny10` (`fco/fco_update.py`), and waits for clean shutdown.
3. **Clone Refresh (`refresh_clones.py` + `clone_serving.py`)**: Recreates **idle** thin snapshots (preserving LIO/`tgt` WWNs and ACLs); skips connected (`ACTIVE`) clones.
4. **Disconnect Watcher (`watch_clones.py`)**: Systemd daemon that refreshes a clone `5s` (default) after its client disconnects. When per-clone **review protection** is ON, the clone is held for `CLONE_CHANGE_HOLD_MIN` (default **30 minutes**) instead, so client changes can be reviewed and cherry-picked.
5. **Clone Change Review (`merge_clone_changes.py` + Cockpit)**: Scans changed files in a thin clone read-only, groups them by folder in the **Clone Changes** tab, and merges only selected, policy-approved game data back into `lv_game_master`. Executables, scripts, symlinks, path tricks, and unverified overwrites are always blocked.

## Prerequisites

- **Linux NAS**: Python 3.10+ (stdlib only), `lvm2`, `kpartx`, `ntfs3` (or `ntfs-3g`), `targetcli-fb` (or `tgt`), `steamcmd`, `incus`, and `cockpit` (optional WebUI).
  ```bash
  sudo apt update && sudo apt install -y python3 lvm2 kpartx targetcli-fb steamcmd
  ```
  Ensure `NAS_RUN_AS_USER` can run `incus` (e.g., `incus-admin` group).
- **LVM & iSCSI**: Thin pool `vg_raid0/thinpool_game` with `lv_game_master` (NTFS containing `hoyo/` and `SteamLibrary/`) and thin clones `lv_game_pc1..3`. Expose each clone in `targetcli` (repeat for `pc2`, `pc3`):
  ```bash
  sudo targetcli <<'EOF'
  /backstores/block create name=game_pc1 dev=/dev/vg_raid0/lv_game_pc1
  /iscsi create iqn.2026-01.lan.nas-host:game-pc1
  /iscsi/iqn.2026-01.lan.nas-host:game-pc1/tpg1/luns create /backstores/block/game_pc1
  /iscsi/iqn.2026-01.lan.nas-host:game-pc1/tpg1 set attribute authentication=0 generate_node_acls=1 demo_mode_write_protect=0 cache_dynamic_acls=0
  saveconfig
  EOF
  sudo systemctl enable --now rtslib-fb-targetctl.service
  ```
  *(For multi-PC safety, set `generate_node_acls=0` and bind each PC's initiator IQN via `.../tpg1/acls create <iqn>`.)*
- **Windows (`tiny10` VM & PC clients)**:
  - Run `powercfg /h off` on Windows so shutdown leaves NTFS clean and logs out iSCSI.
  - On `tiny10`: attach `lv_game_master`, map COM1 to `/tmp/fco_vm_status.log`, install Python + `pip install pyautogui opencv-python pillow`, and auto-run `fco/fco_update.py` at boot with `no_update.png`, `btn_update.png`, `msg_congrats.png` alongside it (adjust `GAME_PDATA_SYNC_DIR` if drive is not `E:`). Keep `tiny10` `STOPPED`.

## Install

1. **Configure `.env`**:
   ```bash
   cp .env.example .env && chmod 600 .env
   # Edit .env: set NAS_RUN_AS_USER=<linux-user> and STEAM_USER=auto
   ```
2. **Build HoYo Sophon backend** (pick one; needs Rust/Cargo + `cmake`, `protobuf-compiler`, `libssl-dev` or .NET 8/9 SDK):
   ```bash
   ./hoyo_sophon/setup_backend.sh sophon-tools      # or: sophon-downloader
   ```
3. **Cache SteamCMD login** (once, as `NAS_RUN_AS_USER`):
   ```bash
   steamcmd +login <steam_username> +quit
   ```
4. **Install scheduled updates & disconnect watcher**:
   ```bash
   sudo ./install_schedule.sh          # Installs 3 split timers (migrates legacy combined timer):
                                       #   vm: 04:00,06:00,08:00 | steam: every 10m | hoyo: every 10m
   sudo ./install_watcher.sh           # Refreshes a clone 5s after disconnect unless review protection holds it (--disconnect-delay N)
   ```
   *(Do **not** install `hoyo_sophon/install_cron.sh` separately; the split `nas-game-updater-{vm,steam,hoyo}.timer` units coordinate all updaters via `/run/lock/nas-game-updater.lock` with `--lock-wait 14400`, and Steam/HoYo only refresh idle clones when updates are applied.)*
5. **Install Cockpit WebUI** *(optional)*:
   ```bash
   sudo ./cockpit/install_cockpit.sh   # Supports --user, --symlink, --remove
   ```
   Open **NAS Game Updater** in Cockpit and enable **Administrative Access** to run tasks or save settings.

## Usage

### Install / Manage Games (`manage_games.py`)
Mounts `lv_game_master` safely, drops privileges to `NAS_RUN_AS_USER`, and unmounts cleanly on exit or `Ctrl+C`:
```bash
sudo ./manage_games.py                                    # Interactive menu (Steam + HoYo TUI)
sudo ./manage_games.py --install-steam 730                # Install Steam AppID or DLC (comma-separated)
sudo ./manage_games.py --install-hoyo nap_global --audio en-us,ja-jp
```

### Run Updates Manually (`update_all_games.py`)
```bash
sudo ./update_all_games.py --dry-run                      # Preflight checks only
sudo ./update_all_games.py                                # Update HoYo + Steam + FCO + idle clones
sudo ./update_all_games.py --only hoyo                    # Subset: hoyo, steam, fco, clones (--skip-clones)
```

### Live Network & Disk Activity
While a game install, update, or verification is running, `ProgressTracker` samples host network and physical-disk throughput once per second and publishes it through the job progress file. Cockpit shows the live rates under the active-job banner and inline job rows:
```text
Network ↓ 42.1 MiB/s ↑ 1.2 MiB/s · Disk R 12.4 MiB/s W 48.0 MiB/s
```
Rates are host-wide (physical NICs and whole disks), so they also include iSCSI client traffic and background I/O. Set `NAS_PROGRESS_MONITOR=false` to disable sampling or `NAS_PROGRESS_MONITOR_INTERVAL_SEC=2` to slow it down.

### Clone Status & Refresh (`clone_serving.py`, `refresh_clones.py`)
```bash
sudo ./clone_serving.py status --include-master           # Show IDLE/ACTIVE state, targets, master status
sudo ./refresh_clones.py                                  # Refresh idle clones (skips ACTIVE and held clones)
sudo ./refresh_clones.py --clones lv_game_pc1             # Refresh one clone (--dry-run)
sudo ./refresh_clones.py --clones lv_game_pc1 --force --disconnect-clients
                                                          # Disconnect client, refresh now, then re-serve
sudo ./refresh_clones.py --clones lv_game_pc1 --discard   # Clear hold, disconnect, and refresh
```

### Maintenance Mounts (`maintenance_mount.py` / Cockpit switches)
Mount the master or one clone read-write on the host for direct file maintenance (inspect/copy/repair files from Linux), then unmount and restore serving:
```bash
sudo ./maintenance_mount.py mount --target master        # Mount vg_raid0/lv_game_master at /mnt/game_master
sudo ./maintenance_mount.py mount --target lv_game_pc1   # Mount one clone at /mnt/game_pc1
sudo ./maintenance_mount.py status                       # JSON: mounted/managed/stale state
sudo ./maintenance_mount.py unmount --target lv_game_pc1 # Unmount, detach maps, restore iSCSI export
```
- In Cockpit, use the **Maintenance mount on host** switch on the master card and the per-clone switch in the **iSCSI Thin Clones** table. ON mounts, OFF unmounts and re-exposes.
- Master mounting requires `tiny10` **STOPPED**; clone mounting requires **no connected client session**. The module refuses otherwise and holds the shared updater lock while switching.
- Idle LIO/tgt exports are detached and recorded (WWN, ACL/MappedLUN, tgt SCSI ID/SN) so they are restored exactly on unmount. Updates, refreshes, scans, and VM starts are blocked while a maintenance mount is active.
- Clone mountpoints default to `/mnt/game_<suffix>` (`NAS_MAINTENANCE_MOUNT_ROOT`); persistent restore state lives in `NAS_MAINTENANCE_STATE_DIR` (default `/var/lib/nas-game-updater/maintenance`).

### Review, Auto-Merge & Cherry-Pick Client Changes (`merge_clone_changes.py`)
When a client changes game data inside its thin clone (voice packs, hotfixes, mods, etc.), either review it manually or let a per-clone auto-merge copy whitelisted assets back after the client disconnects:
```bash
# Manual review: whole-clone read-only scan, then merge selected files
sudo ./merge_clone_changes.py scan --clone lv_game_pc1    # scans the whole clone; stop from Cockpit
sudo ./merge_clone_changes.py merge --clone lv_game_pc1 \
  --path 'SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/Resources'

# Auto-merge after disconnect (whitelist-only, no whole-disk fallback)
sudo ./merge_clone_changes.py set-auto-merge --clone lv_game_pc1 --enabled true
sudo ./merge_clone_changes.py auto-merge --clone lv_game_pc1
sudo ./merge_clone_changes.py state --clone lv_game_pc1   # protection, auto-merge, hold, report summary
sudo ./merge_clone_changes.py clear-hold --clone lv_game_pc1   # refresh at the next watcher poll
```
- **Detection** (`scan`) covers the whole clone and skips system top-level folders (`Windows`, `Program Files*`, `$Recycle.Bin`, etc.). `MERGE_SCAN_ROOTS`/`--roots` narrows a manual scan when needed. A scan can be stopped; the partial report is marked `cancelled` and remains reviewable.
- **Auto-merge whitelist** is editable in Cockpit or stored in `<state_dir>/clone_whitelist.json` (seeded from the Kuro `Wuthering Waves` / `PGR_Data` / `hoyo` paths). Only whitelisted files/folders are scanned and merged; if no whitelist path exists nothing is merged (there is no whole-volume fallback).
- **Merge** is always an explicit server-filtered subset: extension allowlist + executable magic-byte denylist, no symlinks/ADS/traversal, temp-copy + SHA-256 + atomic rename, and **no deletes**. Whitelisted paths may overwrite existing master files; manual merges of non-whitelisted files stay add-only.
- Without a whitelist match, an existing master file can only be replaced when its path matches a trusted SHA-256 in `<state_dir>/vendor_hashes.json`; clone-provided manifests are not trusted.
- After auto-merge, **Hold disconnected clone for review** keeps the clone for the review window; otherwise it is refreshed from the master. A failed auto-merge holds/retries instead of discarding client data.
- A completed manual scan resets the hold to a full review window. Turning protection OFF, clicking **Discard**, or using `--discard` releases the hold and refreshes the clone.
- All state lives in `NAS_CLONE_STATE_DIR` (default `/var/lib/nas-game-updater`, per-clone JSON in `clones/`, whitelist in `clone_whitelist.json`).

### Schedule, Watcher & Logs
```bash
./install_schedule.sh --show-schedule                     # Show VM times, Steam/HoYo intervals & timers
sudo ./install_schedule.sh --set-vm-times 03:00,06:00,09:00
sudo ./install_schedule.sh --set-steam-interval 15        # Allowed: 5,10,15,20,30,60..1440 (or 1h..24h)
sudo ./install_schedule.sh --set-hoyo-interval 30
sudo ./install_schedule.sh --disable-clone-refresh --config-only
sudo ./install_watcher.sh --config-only --disconnect-delay 10
```
- **Logs**: `journalctl -u nas-game-updater-vm.service -n 200`, `journalctl -u nas-game-updater-steam.service -n 200`, `journalctl -u nas-game-updater-hoyo.service -n 200`, `journalctl -u nas-clone-watcher.service -f`, `./logs/` (`vm-update-*.log`, `steam-update-*.log`, `hoyo-update-*.log`), and `fco/*.log`.
- **Uninstall timers/services**: `sudo ./install_schedule.sh --remove` and `sudo ./install_watcher.sh --remove`.
- **Standalone tools** *(only if `lv_game_master` is manually mounted)*: `./hoyo_sophon/hoyo_nas_updater.py --tui|--cli <dir>` and `./steamcmd/update_steam_library.py <SteamLibrary>`.

## Defaults & Overrides

Defaults: `vg_raid0`, `lv_game_master`, `thinpool_game`, `lv_game_pc1..3`, `tiny10`, `/mnt/game_master`, `hoyo/`, `SteamLibrary/`.  
Override via CLI flags (`--vg`, `--master-lv`, `--thinpool`, `--clones`, `--vm-name`, `--mount-dir`, `--hoyo-subdir`, `--steam-subdir`, `--run-as`), `EXTRA_ARGS` in `install_*.sh`, `/etc/default/nas-*`, or `.env` (for `NAS_RUN_AS_USER`, `STEAM_USER`, `STEAM_DOWNLOAD_STAGING`, `steamcmd/`, and Cockpit).

Clone change review additionally honors `CLONE_CHANGE_HOLD_MIN` (default `30`), `MERGE_SCAN_ROOTS` (optional comma-separated manual-scan roots; default whole clone), and `NAS_CLONE_STATE_DIR` (default `/var/lib/nas-game-updater`; the editable auto-merge whitelist lives in `clone_whitelist.json`).

Host maintenance mounts additionally honor `NAS_MAINTENANCE_MOUNT_ROOT` (default `/mnt`, clone mountpoints become `/mnt/game_<suffix>`) and `NAS_MAINTENANCE_STATE_DIR` (default `/var/lib/nas-game-updater/maintenance`).
