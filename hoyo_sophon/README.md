# HoYoPlay Sophon NAS Auto-Updater & Terminal UI (`hoyo_nas_updater.py`)

Headless auto-updater, predownload manager, and interactive `curses` Terminal UI (TUI) for managing **all HoYoPlay games** (*Genshin Impact*, *Honkai: Star Rail*, *Zenless Zone Zero*, *Honkai Impact 3rd*, and future HoYoPlay titles) on a Linux NAS using HoYoverse's **Sophon** chunk/diff protocol.

* **Zero external Python dependencies** — uses Python 3.10+ standard library only (`urllib.request`, `curses`, `fcntl`, `argparse`, `json`).
* **Windows/NTFS & Linux Client Ready** — preserves Windows CRLF `config.ini` (`game_version=...`), `Audio_*_pkg_version` voiceover markers, and supports `--check-only --fail-on-outdated` (exit code `10`) for LVM/iSCSI master-volume mount scripts.

---

## How All 5 Lifecycle Rules Work

1. **Scan all HoYo games in folder**: Scans `<games_dir>` (both `<games_dir>/<Game>` and `<games_dir>/games/<Game>`) against HoYoPlay's live `getGames` + `getGameConfigs` + `getGameBranches` API, detecting installed versions and voice packs (`en-us`, `ja-jp`, `zh-cn`, `ko-kr`).
2. **Immediate Update (`UPDATE_AVAILABLE`)**: If `main.tag != local_version` (and no matching predownload is cached), immediately updates the game + installed voice packs via Sophon (falling back to full chunk verification if `local_version` is older than `main.diff_tags`), then updates `config.ini`.
3. **Immediate Predownload (`PREDOWNLOAD_AVAIL`)**: If `main.tag == local_version` and `pre_download` is published (`pre_download.tag != local_version`), immediately downloads the predownload into `<games_dir>/.sophon_cache/<biz>/<pre_tag>/` **without modifying live playable files**, and creates `.sophon_cache/.predownload_armed`.
4. **Immediate Maintenance Extraction (`EXTRACT_PREDOWNLOAD`)**: As soon as server maintenance begins (e.g. `06:00 UTC+8`), HoYoverse flips `main.tag` to match the predownloaded tag. The 2-minute `--watch-maintenance` job detects `main.tag == cached_predownload_tag`, extracts/applies the cached Sophon patches locally at disk speed (~0 WAN traffic), updates `config.ini`, and clears `.predownload_armed`.
5. **Interactive Terminal UI (`--tui`)**: Fetches the full HoYoPlay catalog dynamically (`OSREL` Global, `CNREL` China, or both), inspects Sophon `getBuild` download/unpacked GiB sizes per voice pack, and lets you **install**, **update**, **predownload**, or **uninstall** games interactively over SSH.

---

## 1. Setup Backend Binary on the Linux NAS

Build either **`dawn-winery/sophon-tools`** (Rust + `hpatchz`) or **`DangoRepo/SophonDownloader`** (.NET CLI built on `Hi3Helper.Sophon`) into `./bin/`:

```bash
chmod +x setup_backend.sh hoyo_nas_updater.py

# Option A: Rust sophon-tools (requires git, cargo, cmake, protobuf-compiler)
./setup_backend.sh sophon-tools

# Option B: .NET Sophon.Downloader (requires git, dotnet-sdk-8.0 or 9.0)
./setup_backend.sh sophon-downloader
```

*(If `sophon-tools` upstream changes CLI flags, override command templates without editing code via `SOPHON_TOOLS_DOWNLOAD_CMD`, `SOPHON_TOOLS_UPDATE_CMD`, and `SOPHON_TOOLS_PREDOWNLOAD_CMD`.)*

---

## 2. Interactive Terminal UI (Install / Remove / Manage Games)

Launching interactively on a terminal defaults to the TUI (or pass `--tui` explicitly):

```bash
./hoyo_nas_updater.py /mnt/game_master/HoYoPlay
# or:
./hoyo_nas_updater.py --tui /mnt/game_master/HoYoPlay
```

| Key | Action |
| :--- | :--- |
| `Up` / `Down` or `j` / `k` | Navigate HoYoPlay game list |
| `Enter` or `i` | **Install / Manage Voice Packs** (defaults to `ja-jp` Japanese; toggle any voice pack(s) with `Space`) |
| `u` | **Update** or **Extract Predownload** for selected game immediately |
| `p` | **Predownload** upcoming version for selected game immediately |
| `a` | **Sync All** installed games (extracts ready predownloads, updates, and predownloads) |
| `x` or `Delete` | **Uninstall / Remove** selected game (with path + disk size confirmation dialog) |
| `g` | Cycle catalog region (`OSREL` Global -> `CNREL` China -> `OSREL+CNREL`) |
| `r` / `q` | Refresh catalog / Quit |

---

## 3. Headless Terminal CLI & Cron Automation

### Run Full Auto-Check (Update + Predownload + Extraction) in Terminal CLI
Pass `--cli` / `-c` (or aliases `--auto` / `-a` / `--sync`) along with the target folder path:
```bash
./hoyo_nas_updater.py --cli /mnt/game_master/HoYoPlay
# aliases (-c, --auto, -a, --sync; flag-first or path-first both work):
./hoyo_nas_updater.py --auto /mnt/game_master/HoYoPlay
```

### Check-Only Mode (for LVM / iSCSI Read-Write Mount Wrappers)
```bash
# Exits 0 if nothing pending, or 10 if any update / predownload / extraction is needed:
./hoyo_nas_updater.py /mnt/game_master/HoYoPlay --check-only --fail-on-outdated
```

### Direct CLI Install / Voice-Pack Add / Uninstall
```bash
# Default install downloads Japanese voice pack (ja-jp):
./hoyo_nas_updater.py /mnt/game_master/HoYoPlay --install hk4e_global

# Download specific selected voice pack(s) (accepts ja-jp,en-us,zh-cn,ko-kr or shorthands jp,en,cn,kr):
./hoyo_nas_updater.py /mnt/game_master/HoYoPlay --install hk4e_global --audio en-us,ko-kr

# Running --install on an already-installed up-to-date game downloads ONLY the missing voice pack(s):
./hoyo_nas_updater.py /mnt/game_master/HoYoPlay --install hk4e_global --audio en

# Uninstall game:
./hoyo_nas_updater.py /mnt/game_master/HoYoPlay --uninstall hk4e_global --yes
```

### Automated Cron Setup
Use the included helper script to preview, install, or remove the managed cron jobs:
```bash
chmod +x install_cron.sh

# Preview generated crontab entries
./install_cron.sh --print /mnt/game_master/HoYoPlay

# Install into your user crontab
./install_cron.sh /mnt/game_master/HoYoPlay

# Remove managed cron entries later
./install_cron.sh --remove
```

Or add them manually via `crontab -e`:
```cron
# 1. Check every 6 hours (or daily) for updates and newly opened predownloads:
5 */6 * * * /usr/bin/python3 ~/nas_updater/hoyo_sophon/hoyo_nas_updater.py --cli /mnt/game_master/HoYoPlay >> ~/nas_updater/hoyo_sophon/hoyo-nas.log 2>&1

# 2. Check every 2 minutes ONLY when .predownload_armed exists (exits in 1ms when idle;
#    extracts predownloaded update within <=2 min of server maintenance starting):
*/2 * * * * /usr/bin/python3 ~/nas_updater/hoyo_sophon/hoyo_nas_updater.py --watch-maintenance /mnt/game_master/HoYoPlay >> ~/nas_updater/hoyo_sophon/hoyo-nas.log 2>&1
```
