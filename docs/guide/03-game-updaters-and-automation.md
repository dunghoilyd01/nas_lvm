# Page 3 — Game Updaters, Automated Schedules, Disconnect Watcher & Cockpit WebUI

[← Page 2: OS, Storage & iSCSI](02-linux-nas-os-and-storage-setup.md) · [Home](../../README.md) · **Page 3: Updaters & Automation** · [Next: Windows Updater VM (`tiny10`) Setup →](04-windows-vm-setup-incus.md)

---

With your storage pool and iSCSI thin clones verified, this chapter sets up:
1. **HoYoPlay Sophon** headless backend (`hoyo_sophon/`).
2. **SteamCMD** cached login & Windows-compatible in-place updating (`steamcmd/`).
3. **Installing your first games** via `manage_games.py` or Cockpit.
4. **Split systemd update timers** (`install_schedule.sh`).
5. **Automatic disconnect watcher** (`install_watcher.sh`).
6. **Cockpit WebUI** (all 9 tabs of `NAS Game Updater` + standalone `Incus` plugin).

---

## 1. Set Up HoYoPlay Sophon Backend (`hoyo_sophon/`)

HoYoPlay games (*Genshin Impact*, *Honkai: Star Rail*, *Zenless Zone Zero*, *Honkai Impact 3rd*, etc.) update directly on Linux using HoYoverse's Sophon chunk/diff protocol — no Windows VM required.

Build one of the two supported CLI backends into `./hoyo_sophon/bin/` as your normal user (`NAS_RUN_AS_USER`):

### Option A — Rust `sophon-tools` (Recommended)

```bash
# Install build prerequisites
sudo apt install -y git build-essential cmake pkg-config libssl-dev protobuf-compiler

# Install Rust toolchain if not already installed
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
source "$HOME/.cargo/env"

# Build sophon-tools + hpatchz into ./hoyo_sophon/bin/
cd ~/nas_updater
./hoyo_sophon/setup_backend.sh sophon-tools
```

### Option B — .NET `Sophon.Downloader`

```bash
sudo apt install -y dotnet-sdk-8.0   # or dotnet-sdk-9.0
cd ~/nas_updater
./hoyo_sophon/setup_backend.sh sophon-downloader
```

### How HoYoPlay Automation Works

1. Scans `<mount>/hoyo` against HoYoPlay's live `getGames` / `getGameConfigs` / `getGameBranches` API.
2. Applies diff updates immediately when `main.tag != local_version` and preserves Windows CRLF `config.ini` + `Audio_*_pkg_version` voice markers.
3. Automatically **predownloads** upcoming patches into `.sophon_cache/` without modifying playable files.
4. Immediately **extracts** the cached predownload at disk speed when HoYoverse flips `main.tag` during server maintenance.

> **Important:** Do **not** install `hoyo_sophon/install_cron.sh` separately when using the full `nas_updater` orchestrator. `lv_game_master` stays unmounted outside update runs; the split `nas-game-updater-hoyo.timer` mounts, updates, and unmounts safely under `/run/lock/nas-game-updater.lock`.

---

## 1b. Set Up the Headless Anime Games Launcher (AGL) Bridge (`agl_nas/`)

The community **Anime Games Launcher** publishes its games as Luau integrations in the
[`game-integrations`](https://github.com/an-anime-team/game-integrations) registry. The NAS
integrates them with a small pinned headless runner built from upstream AGL crates (no GUI):

```bash
cd ~/nas_updater
./agl_nas/setup_backend.sh     # builds agl_nas/bin/agl-nas-runner (needs Rust/Cargo)
```

Use the **AGL** tab in Cockpit or the CLI:

```bash
./agl_nas/agl_nas_updater.py --list
sudo ./manage_games.py --install-agl silver-palace
sudo ./update_all_games.py --only agl
```

HoYoPlay games are still handled by the existing **HoYoPlay** tab / `hoyo_sophon` updater. In the
AGL tab, clicking **Install** on a HoYo-managed game redirects to the **HoYoPlay** tab instead of
starting an AGL install. See [`agl_nas/README.md`](../../agl_nas/README.md) for the data layout,
settings (including Factorio credentials), and current headless caveats.

---

## 2. Cache SteamCMD Login (`steamcmd/`)

Most Steam PC games (including Free-to-Play games and Free DLCs that require `app_license_request`) need a logged-in Steam account rather than `anonymous`.

Log in **once** interactively as `NAS_RUN_AS_USER` (not `root`) so SteamCMD caches your Steam Guard session token in `~/.local/share/Steam/config/config.vdf`:

```bash
steamcmd +login <your_steam_username> +quit
```

Confirm `.env` has:

```ini
NAS_RUN_AS_USER=nasuser
STEAM_USER=auto
# Strongly recommended for games with huge folders (e.g. PGR):
STEAM_DOWNLOAD_STAGING=/mnt/steam-staging
```

With `STEAM_USER=auto`, `steamcmd/update_steam_library.py` automatically detects your cached account from `config.vdf`.

### How Windows Compatibility Is Preserved on Linux

- Instead of `+force_install_dir` (which can break layouts), the updater links `<steamcmd_root>/steamapps -> <mount>/SteamLibrary/steamapps` on the **Linux** filesystem and forces `@sSteamCmdForcePlatformType windows`.
- It snapshots/restores `libraryfolders.vdf` and strips Linux `platform_override_*` metadata so Windows Steam clients immediately show **Play** without re-verifying files.
- For region-split multi-language F2P games (like *Punishing: Gray Raven*, AppID `4125930`), it inspects `licenses_print` so it never leaves an empty `SizeOnDisk=0` install when a language depot isn't licensed by your account's region package (see [steamcmd/README.md](../../steamcmd/README.md)).

---

## 3. Install & Manage Your First Games (`manage_games.py`)

Never mount `lv_game_master` manually just to install a game. Always use `manage_games.py` (or Cockpit), which verifies `tiny10` is `STOPPED`, acquires `/run/lock/nas-game-updater.lock`, stashes Windows junctions safely, mounts `lv_game_master`, drops privileges to `NAS_RUN_AS_USER`, and guarantees clean unmount + optional idle-clone refresh on exit or `Ctrl+C`:

```bash
# Interactive TUI menu (SteamLibrary + HoYoPlay)
sudo ./manage_games.py

# Jump straight into Steam or HoYo menu
sudo ./manage_games.py --steam
sudo ./manage_games.py --hoyo

# Non-interactive Steam install (AppID or comma-separated AppIDs/DLCs)
sudo ./manage_games.py --install-steam 730
sudo ./manage_games.py --install-steam 730 --branch beta --validate
sudo ./manage_games.py --install-steam 4125930 --language english

# List available Steam branches & build IDs (read-only, no mount needed)
./manage_games.py --list-steam-branches 730

# Non-interactive HoYoPlay install with voice packs (ja-jp, en-us, zh-cn, ko-kr)
sudo ./manage_games.py --install-hoyo nap_global --audio en-us,ja-jp

# Uninstall games cleanly
sudo ./manage_games.py --uninstall-steam 730
sudo ./manage_games.py --uninstall-hoyo nap_global
```

### Run a Full Manual Update Test

```bash
# Dry-run first
sudo ./update_all_games.py --dry-run

# Run only Steam or HoYoPlay
sudo ./update_all_games.py --only steam
sudo ./update_all_games.py --only hoyo

# Run everything (HoYo + Steam + FCO VM + refresh idle clones)
sudo ./update_all_games.py
```

*(If you haven't created `tiny10` yet, the `fco` phase detects that the VM is absent and skips cleanly with `SKIPPED`.)*

---

## 4. Install Split Automated Update Schedules (`install_schedule.sh`)

`install_schedule.sh` installs **three coordinated systemd timers/services** (and automatically removes any legacy combined `nas-game-updater.{service,timer}` unit):

| Systemd Timer | Purpose | Default Schedule | Clone Refresh Behavior |
| :--- | :--- | :--- | :--- |
| `nas-game-updater-steam.timer` | SteamLibrary updates (`--only steam`) | Every **10 minutes** | `--refresh-clones-if-changed` (only refreshes idle clones when files actually changed) |
| `nas-game-updater-hoyo.timer` | HoYoPlay Sophon updates + predownload extraction (`--only hoyo`) | Every **10 minutes** | `--refresh-clones-if-changed` |
| `nas-game-updater-vm.timer` | Windows VM updates (`--only fco`, `Persistent=false`) | Daily at **04:00, 06:00, 08:00** local time | Refreshes idle clones if `AUTO_REFRESH_CLONES=true` |

All three services share `/run/lock/nas-game-updater.lock` with `--lock-wait 14400` (4 hours), so they queue politely instead of colliding, and write to separate rotated logs (`steam-update-*.log`, `hoyo-update-*.log`, `vm-update-*.log`).

```bash
# Preview generated /etc/default/nas-game-updater and systemd units
./install_schedule.sh --print

# Install & enable all 3 timers with defaults
sudo ./install_schedule.sh

# Or customize at install time
sudo ./install_schedule.sh --vm-times 03:00,06:00,09:00 --steam-interval 15 --hoyo-interval 15

# Modify schedules later (allowed intervals: 5, 10, 15, 20, 30, 60, 120, 180, 240, 360, 480, 720, 1440 or 1h..24h)
sudo ./install_schedule.sh --set-vm-times 02:30,05:30,08:30
sudo ./install_schedule.sh --set-steam-interval 15
sudo ./install_schedule.sh --set-hoyo-interval 30

# Toggle post-update idle-clone refresh without touching unit files
sudo ./install_schedule.sh --disable-clone-refresh --config-only
sudo ./install_schedule.sh --enable-clone-refresh --config-only

# Inspect active schedule and next triggers
./install_schedule.sh --show-schedule
systemctl list-timers 'nas-game-updater-*.timer'
```

*(Prefer root cron instead of systemd? Pass `--cron`, e.g. `sudo ./install_schedule.sh --cron`.)*

---

## 5. Install the Disconnect Watcher (`install_watcher.sh`)

When a gaming PC shuts down or restarts cleanly, its iSCSI session disconnects. `nas-clone-watcher.service` (`watch_clones.py`) monitors LIO/`tgt` sessions every `2s` (`POLL_INTERVAL_SEC`). After a PC stays disconnected for `DISCONNECT_DELAY_SEC` (default **5 seconds** — fast enough to refresh before a rebooting PC finishes POST!), the watcher:

1. Runs **Smart Auto-Merge** if enabled on that clone, or **AI Triage** if AI Mode is active (unless within 30 minutes of a scheduled VM run).
2. Either holds the clone for review (`CLONE_CHANGE_HOLD_MIN`, default **30 minutes**) if **Review Protection** is ON, OR immediately refreshes that single clone from `lv_game_master`.
3. If Smart Auto-Merge updated `lv_game_master`, automatically refreshes any other clean, idle sibling clones so they pick up the new assets before their next boot.

```bash
# Preview config & service unit
./install_watcher.sh --print

# Install & enable with default 5-second disconnect delay
sudo ./install_watcher.sh

# Adjust disconnect delay after installation (restarts service automatically)
sudo ./install_watcher.sh --config-only --disconnect-delay 10

# Inspect watcher service & live logs
systemctl status nas-clone-watcher.service
journalctl -u nas-clone-watcher.service -f
```

---

## 6. Install & Tour the Cockpit WebUI Plugins

### 6.1 Install Both Plugins

```bash
# 1. NAS Game Updater (9-tab console) -> /usr/share/cockpit/nas-game-updater
sudo ./cockpit/install_cockpit.sh

# 2. Standalone Incus VM WebUI -> /usr/share/cockpit/incus-ui
sudo ./cockpit-incus/install_incus_cockpit.sh
./cockpit-incus/install_incus_cockpit.sh --check
```

*(Developers can pass `--symlink` or `--user`; uninstall anytime with `--remove`.)*

Open `https://<NAS-IP>:9090` and click **Turn on administrative access**.

### 6.2 Live Activity & Install Queue Banner

Across all tabs, the top header shows:
- Shared lock state (`Idle` / active job) and current **AI Mode** pill (`AI: OFF` / `ADVISORY` / `ON`).
- **Active Job Banner** with progress bar, **Cancel Job** button, and live host throughput sampled once per second by `ProgressTracker`:
  ```text
  Network ↓ 42.1 MiB/s ↑ 1.2 MiB/s · Disk R 12.4 MiB/s W 48.0 MiB/s
  ```
  *(Tune via `NAS_PROGRESS_MONITOR=false` or `NAS_PROGRESS_MONITOR_INTERVAL_SEC=2` in `.env`.)*
- **Install Queue** card for queuing and running batch Steam + HoYoPlay installs/uninstalls in one safe mount session (`manage_games.py --process-queue`).

### 6.3 Tour of All 9 Tabs in `NAS Game Updater`

| Tab | What You Manage Here |
| :--- | :--- |
| **1. Clones & Serving** | Master LV & `tiny10` quiescence, **Expose `game_master` via iSCSI** switch + Master IQN setup/edit, **Maintenance mount on host** switches (master & per-clone), Thin Pool Data%/Meta% gauges, Disconnect Watcher quick slider (`5s–15m`), `+ Add Clone`, remove clone, rename IQN, **Force Refresh Now** (disconnects client, refreshes, re-serves), plus **per-clone read/write, IOPS, block-layer latency, and shared cache hit/miss** telemetry with advisory suggestions. |
| **2. Clone Changes** | Editable **Smart Auto-Merge Whitelist** + `master_gen` scopes, **Windows Config & Shader Cache Redirects (`mklink /J`)** editor + PowerShell script generator, per-clone **Auto-merge** and **Hold for review** switches, live hold countdown, whole-clone stoppable **Scan Changes**, collapsible folder/file diff tree, **Merge Selected Files**, and **Discard Changes & Refresh**. |
| **3. AI Decisions** | 3-state **AI Mode** (`OFF` / `ADVISORY` / `ON`), dynamic LLM provider/model selector with installed-model dropdown & streaming `ollama pull` UI, context/batch/token/timeout/keep-alive tuning, Ludusavi manifest sync & SearXNG test, **Nightly Scheduled LLM Batch** (`nas-game-updater-ai.timer`), **Client-Local Paths** editor (`.nas_client_local_paths.txt`), and **AI Decision Log** with Approve, Dismiss, Re-evaluate, and **Revert** buttons. |
| **4. Steam** | Read-only installed Steam game scan, `nas-game-updater-steam.timer` schedule editor, `ext4` staging status/wizard, **Update All Steam**, batch Validate/Uninstall/Combined Queue, direct AppID/DLC install with **Load Branches** + depot language picker + beta password, **Free DLCs** discovery, **Modify / Branch & Build** modal, and paginated **Browse & Search Steam Store (Free-to-Play)**. |
| **5. HoYoPlay** | Read-only installed HoYoPlay scan, `nas-game-updater-hoyo.timer` schedule editor, **Update All HoYo**, live catalog browser (`OSREL` Global / `CNREL` China), voice-pack management, batch/direct install & uninstall. |
| **5b. AGL** | Headless Anime Games Launcher registry browser, installed-game scan, per-edition install/update/uninstall via the pinned AGL runtime bridge. HoYo-managed entries redirect their **Install** button to the HoYoPlay tab. |
| **6. Windows VM** | Safe `tiny10` power controls (**Start VM** with strict quiescence & LLM auto-unload, graceful **Shutdown**, **Force Stop**), `nas-game-updater-vm.timer` time-chip schedule editor, **Windows VM Games** registry (FC Online + custom VM updaters with per-game `Update Now` / `Dry Run`), **Run All VM Updates**, and **COM1 Serial Console & Run Logs** viewer. |
| **7. Updates & Logs** | **Force Update Now** (pick phases `hoyo`, `agl`, `steam`, `garena`, `fco`, clone-refresh override, dry-run, fstrim), Split **Scheduled Updates Summary** table, and live `journalctl` streaming + rotated `./logs/` file viewer. |
| **8. Schedule & Timing** | Unified overview of all split timers, shared `AUTO_REFRESH_CLONES` toggle, full `nas-clone-watcher` timing controls (`DISCONNECT_DELAY_SEC`, `POLL_INTERVAL_SEC`, `LOCK_RETRY_SEC`, `WATCH_CLONES`), and resolved system paths. |
| **9. Storage & Disks** | **From-Scratch NAS Setup Checklist**, **NAS Setup Mode**, `.env` volume path editor, live VG disk activity, **MD RAID & LVM RAID health**, **Predictive SMART/NVMe disk health**, interactive physical disk partitioner, `mdadm` array manager, LVM VG/PV/LV/Thin Pool manager, **SSD/NVMe Cache (`dm-cache`/`dm-writecache`)**, persistent host mounts, and **ext4 Steam Staging** wizard. |

### 6.4 Standalone `Incus` Sidebar Plugin

Selecting **Incus** in Cockpit's left sidebar opens the embedded Incus Web UI alongside a **Settings & Setup** panel that lets you:
- Check `incus.service`, `incus.socket`, and `incus-ui-canonical` readiness.
- Enable `core.https_address` (e.g., `:8443`) and trust browser client certificates or generate trust tokens.

---

[← Page 2: OS, Storage & iSCSI](02-linux-nas-os-and-storage-setup.md) · [Home](../../README.md) · **Page 3: Updaters & Automation** · [Next: Windows Updater VM (`tiny10`) Setup →](04-windows-vm-setup-incus.md)
