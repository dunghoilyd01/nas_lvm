# Headless Wine / Proton Updater (`wine/`) & Windows VM Comparison (`fco/`)

`wine/` runs Windows game launchers (**Garena FC Online** via `wine/fco_update_wine.py`) on `lv_game_master`, giving you two choices for `FCO_BACKEND`:

1. **Linux Wine / Proton (`FCO_BACKEND=wine`, recommended for lightweight NAS setups):**
   Runs `gxxupdate.exe` directly on the mounted `/mnt/game_master` NTFS volume inside a headless X11 display (`Xvfb` + `openbox`) — **no Windows VM required**, shares the single Phase 1 mount cycle with Steam & HoYoPlay, uses `tesseract` OCR (zero manual PNG cropping), records MP4 videos of every run, and supports live viewing/setup via VNC, browser noVNC, and Cockpit.
2. **Windows VM (`FCO_BACKEND=vm`, `tiny10` via Incus in [`fco/`](../fco)):**
   Boots the Incus VM in Phase 2 (`fco/update-fco.sh` + `fco/fco_update.py`) and communicates over `COM1`.

---

## Quick Start (From-Scratch Wine Setup)

### 1. Install Dependencies (Root) & Configure Prefix (User)
```bash
# Step A (root): install Xvfb, openbox, xdotool, x11vnc, ffmpeg, tesseract-ocr, Pillow, and umu-run
sudo ./wine/install_wine_deps.sh

# Step B (normal user, NO sudo): create Wine prefix & enable FCO_BACKEND=wine in .env
./wine/setup_wine.sh
```
This prepares your user-owned Wine prefix (`~/.local/share/nas-game-updater/fco-wine`), `wine/recordings/`, and sets `FCO_BACKEND=wine` in `.env` (using `umu-run` with Proton + Steam Linux Runtime for FreeType & GnuTLS).

*(Prefer distro Wine packages instead of `umu-run` + Proton? Pass `--runtime wine` to both commands: `sudo ./wine/install_wine_deps.sh --runtime wine && ./wine/setup_wine.sh --runtime wine`.)*

### 2. First-Time Garena Login & Selecting the FC Online Path

Choose either path:

#### Option A — Interactive VNC / noVNC Desktop Directly on the NAS (True From-Scratch)
1. Download the official Garena PC installer (e.g. from `https://www.garena.vn/gpc`) to the NAS (or let `setup` open `winefile`), then run:
   ```bash
   sudo ./wine/update-wine.sh --setup --installer /path/to/Garena-Installer.exe
   ```
   *(Or start it directly from Cockpit: **FC Online / VM → Setup / Login (VNC)**.)*
2. Connect from your computer over SSH (loopback-only by default — zero LAN exposure):
   - **VNC client (TigerVNC / Remmina / RealVNC):**
     ```bash
     ssh -N -L 5999:127.0.0.1:5999 <user>@<nas-host>
     # Connect VNC viewer to 127.0.0.1:5999
     ```
   - **Web browser (noVNC, when installed):**
     ```bash
     ssh -N -L 6080:127.0.0.1:6080 <user>@<nas-host>
     # Open http://127.0.0.1:6080/vnc.html?autoconnect=1&resize=scale
     ```
3. Inside the desktop: install Garena, sign in once, choose **FC Online**, and **Locate Game** (or install fresh) on **`E:\`** (which points to your mounted `/mnt/game_master` volume).
4. Quit Garena (or press `Ctrl+C` / click **Finish & Save Setup** in Cockpit). The script stops `wineserver`, syncs `ProgramData\Garena` + registry keys to `E:\_garena_pdata`, and cleanly unmounts `lv_game_master`.

#### Option B — Import from an Existing Windows PC (No Garena Login on NAS)
1. On a Windows PC with the NAS master drive mounted as `E:` via iSCSI (where Garena already has FC Online located on `E:\`):
   ```powershell
   .\wine\export-garena-windows.ps1 -IncludeGarenaApp
   ```
2. Disconnect the PC's iSCSI session, then on the NAS run:
   ```bash
   sudo ./wine/update-wine.sh --import
   ```
   *(Or click **Import `_garena_pdata`** in Cockpit.)*

---

## Watching Live Updates & Video Recordings from Your PC

- **Cockpit Live Screen Preview:** During any setup or update run, `fco_update_wine.py` writes a live JPEG preview to `/run/nas-game-updater/fco_live.jpg`, rendered automatically inside **Cockpit → FC Online / VM → Live Screen Preview**.
- **Live VNC / noVNC View:** Unattended updates expose a loopback view-only VNC server on `127.0.0.1:5999` (and noVNC on `127.0.0.1:6080` if installed). Tunnel with `ssh -N -L 5999:127.0.0.1:5999 <user>@<nas-host>` anytime to watch live.
- **Automatic Video Recordings:** Every unattended update records a fragmented `.mp4` (`1280x720`, 5 fps) to `wine/recordings/fco-YYYYMMDD-HHMMSS-update.mp4` (playable mid-run and after interruptions; keeps the last 5 runs by default). Download or delete recordings directly in Cockpit or copy them via `scp`.

---

## Manual & Scheduled Runs

```bash
# Run FC Online Wine update only (inside Phase 1 mount + unmount + optional clone refresh)
sudo ./update_all_games.py --only fco

# Reinstall/refresh systemd units (automatically raises nas-game-updater-vm.service cgroup RAM/Tasks limits for Wine)
sudo ./install_schedule.sh --targets vm
```

Switch back to the Windows VM anytime by setting `FCO_BACKEND=vm` in `.env` (or in Cockpit).
