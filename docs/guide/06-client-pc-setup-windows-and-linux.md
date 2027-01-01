# Page 6 — Client Gaming PC Setup (Windows, Linux & Dual-Boot)

[← Page 5: Writing VM Update Scripts](05-writing-vm-game-update-scripts.md) · [Home](../../README.md) · **Page 6: Client PC Setup** · [Next: Clone Changes, AI Mode & Day-2 Operations →](07-clone-changes-ai-mode-and-operations.md)

---

Every gaming PC connects to its **own dedicated iSCSI thin clone** (`lv_game_pc1`, `lv_game_pc2`, `lv_game_pc3`, …). This chapter covers:
1. Connecting **Windows gaming PCs** over iSCSI cleanly.
2. Keeping per-PC configs & GPU shader caches on each PC's local SSD (`C:\GameData`) using **NTFS Junction Redirects** (`win_redirects.py`, `client/setup-master-junctions.ps1`, `client/setup-windows-client.ps1`).
3. Connecting **Linux** and **Dual-Boot (Windows + Linux)** gaming PCs using `client/nas-games-mount` (with OpenRC or systemd) so Steam `compatdata`, Anime Games Launcher HoYo bind mounts, and Windows junctions coexist seamlessly!

---

## 1. Windows Gaming PC Setup

Repeat these steps on each Windows PC (using its own assigned target: `game-pc1` for PC1, `game-pc2` for PC2, etc.).

### 1.1 Disable Windows Fast Startup (MANDATORY!)

Open **Command Prompt (Run as Administrator)** and run:

```cmd
powercfg /h off
```

**Why:** With Fast Startup enabled, clicking "Shut down" hibernates Windows instead of cleanly logging out of iSCSI. The NAS would still see the clone as `ACTIVE` and skip refreshing it. With `powercfg /h off`, every shutdown and restart cleanly logs out of iSCSI so `nas-clone-watcher.service` refreshes the clone within 5 seconds!

### 1.2 Connect the PC's iSCSI Clone Target

1. Press `Win+R`, type `iscsicpl`, and press **Enter**. If prompted to start the Microsoft iSCSI service automatically on boot, click **Yes**.
2. *(Recommended for static ACL security)* Open the **Configuration** tab, copy the **Initiator Name** (e.g. `iqn.1991-05.com.microsoft:pc1`), and bind it to that PC's target on the NAS (either via `targetcli` ACLs or Cockpit **Clones & Serving**).
3. Open the **Discovery** tab -> **Discover Portal…** -> enter your NAS IP (e.g. `192.168.1.200`), port `3260` -> **OK**.
4. Open the **Targets** tab -> select **only this PC's target** (e.g. `iqn.2026-01.lan.nas-host:game-pc1`) -> click **Connect**.
5. Check **"Add this connection to the list of Favorite Targets"** -> **OK** (Windows will reconnect automatically on every boot).
6. Open **Disk Management** (`diskmgmt.msc`):
   - Bring the new iSCSI disk **Online** if marked Offline.
   - Right-click the `Games` NTFS partition -> **Change Drive Letter and Paths…** -> assign **`E:`** (keeping the same letter across PCs simplifies shortcuts and scripts).

### 1.3 Point Your Game Launchers at `E:`

- **Steam:** Open **Steam -> Settings -> Storage -> Add Drive** -> select `E:\` (Steam detects `E:\SteamLibrary` and all pre-installed games immediately).
- **HoYoPlay:** In HoYoPlay Launcher, click **Locate Game** and point each game to `E:\hoyo\<Game Folder>`.
- **Garena / FC Online:** Point FC Online to its folder on `E:\` and sync `E:\_garena_pdata` -> `C:\ProgramData\Garena` if needed (see Page 5, Section 6).

---

## 2. Per-PC Local Configs & Shader Caches (`win_redirects.py`)

### Why Local Redirects Matter

Without redirects, every time PC1 launches a game (for example *Wuthering Waves*), its GPU shader cache (`PSO/`), display resolution (`Config/`), and Steam `shadercache/` are written into its clone and wiped on the next clone refresh — forcing shader recompilation every boot and fighting with different GPUs/monitors across PCs!

`nas_updater` solves this by redirecting selected per-PC folders onto each PC's own local SSD:
- **Windows PCs:** `C:\GameData\...` (via NTFS directory junctions `mklink /J`)
- **Linux PCs:** `~/.local/share/nas-game-data/<id>` (via swapped Linux symlinks)

Default redirects seeded in `win_redirects.py`:

| ID | Kind | Master Relative Path | Windows Local Target | Seed Defaults |
| :--- | :--- | :--- | :--- | :--- |
| `wuwa_config` | `config` | `SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/Config` | `C:\GameData\WuWa\Config` | Yes |
| `wuwa_pso` | `shader_cache` | `SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/PSO` | `C:\GameData\WuWa\PSO` | No |
| `wuwa_localstorage` | `config` | `SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/LocalStorage` | `C:\GameData\WuWa\LocalStorage` | No |
| `steam_shadercache` | `shader_cache` | `SteamLibrary/steamapps/shadercache` | `C:\GameData\Steam\shadercache` | No |

You can add, edit, or remove entries anytime in **Cockpit -> Clone Changes -> Windows Config & Shader Cache Redirects**, in **AI Decisions -> Client-Local Paths**, or via CLI (`./win_redirects.py list|add|remove|reset`).

### 2.1 Step 1 (One-Time on Master): Create Base Junctions

Run `client/setup-master-junctions.ps1` **once** on `tiny10` (or an admin Windows PC with `lv_game_master` temporarily exposed) to create the initial NTFS junctions and write `E:\.nas_redirects.json`:

```powershell
# Or generate a fresh script matching your custom list from the NAS:
#   ./win_redirects.py windows-setup-script --drive E: > setup-master-junctions.ps1
.\client\setup-master-junctions.ps1 -GameDrive E:
```

> **How Linux `ntfs3` preserves Windows junctions safely (`win_redirects.py`):**
> Linux `ntfs3` cannot recreate true Windows `IO_REPARSE_TAG_MOUNT_POINT` junctions from scratch. Instead, whenever `update_all_games.py`, `manage_games.py`, or `maintenance_mount.py` mounts `lv_game_master` read-write, `win_redirects.py`:
> 1. Moves each original Windows junction via same-volume `os.rename()` into `.nas_winlinks/<id>` (leaving its MFT record & UTF-16LE reparse payload 100% untouched!).
> 2. Places a temporary Linux symlink pointing to an ext4 directory on the NAS host so SteamCMD / HoYo updaters see a normal writable directory.
> 3. On unmount, removes the temporary Linux symlink and atomically renames the original Windows junction right back into place.
> 4. If power fails mid-mount, host sentinel `/var/lib/nas-game-updater/win_links_swapped.json` triggers automatic crash recovery before any clone refresh or VM boot (`sudo ./win_redirects.py recover`).

### 2.2 Step 2 (Once per Windows Client PC): Install Silent Logon Bootstrap

Copy [`client/setup-windows-client.ps1`](../../client/setup-windows-client.ps1) to each Windows gaming PC and run it **once**:

```powershell
# Interactive mode: opens native Windows File Explorer pickers for GameDrive and InstallDir
.\setup-windows-client.ps1 -InstallTask

# Or pass paths explicitly (e.g. drive letter E: or NTFS folder mount, local SSD C:\GameData)
.\setup-windows-client.ps1 -GameDrive E: -InstallDir C:\GameData -InstallTask
```

What `-InstallTask` does automatically:
1. Copies itself to `C:\GameData\sync-nas-gamedata.ps1` and creates a silent wrapper `C:\GameData\sync-nas-gamedata.vbs` (so no PowerShell window flashes on login!).
2. Registers Windows Scheduled Task **`NAS-GameData-Bootstrap`** triggered **At Log On**.
3. On every logon, waits up to 20s for the NAS iSCSI volume (`E:\`), reads **`E:\.nas_client_local_paths.txt`** (dynamically updated by Cockpit or AI Mode — falling back to `.nas_redirects.json`), creates missing local folders under `C:\GameData`, seeds default configs from `E:\.nas_defaults\<id>` on first run, and automatically wires NTFS directory junctions on this PC's thin clone for any newly added games — **without ever editing the client script again!**

---

## 3. Linux & Dual-Boot Gaming PC Setup (`client/nas-games-mount`)

If a gaming PC runs Linux (or **dual-boots Windows and Linux** using the exact same iSCSI thin clone, e.g. `lv_game_pc1`!), [`client/nas-games-mount`](../../client/nas-games-mount) handles the entire mount, link-swapping, Steam `compatdata`, Anime Games Launcher (AGL), and clean-unmount lifecycle.

### 3.1 Install `open-iscsi` & Configure `/etc/fstab`

On the Linux gaming PC:

```bash
# Debian/Ubuntu/Arch/Gentoo — install open-iscsi and python3
sudo apt install -y open-iscsi python3   # (or emerge/pacman equivalent)

# Discover the NAS portal once (replace 192.168.1.200 with your NAS IP)
sudo iscsiadm -m discovery -t sendtargets -p 192.168.1.200:3260

# Create mount point
sudo mkdir -p /media/nas_games
```

Add a **`noauto`** `ntfs3` entry to `/etc/fstab` (adjust the target IQN and `uid`/`gid` to match your Linux user):

```fstab
/dev/disk/by-path/ip-192.168.1.200:3260-iscsi-iqn.2026-01.lan.nas:game-pc1-lun-0-part1  /media/nas_games  ntfs3  noauto,rw,uid=1000,gid=1000,iocharset=utf8,windows_names,noatime  0 0
```

### 3.2 Install & Configure `/usr/local/sbin/nas-games-mount`

```bash
sudo install -m 0755 client/nas-games-mount /usr/local/sbin/nas-games-mount
```

Edit the defaults at the top of `/usr/local/sbin/nas-games-mount` (or pass them via environment variables) to match your PC:

```sh
NAS="${NAS:-192.168.1.200}"
PORTAL="${PORTAL:-$NAS:3260}"
TARGET="${TARGET:-iqn.2026-01.lan.nas-host:game-pc1}"
MNT="${MNT:-/media/nas_games}"
CLIENT_USER="${CLIENT_USER:-youruser}"
OWNER="${OWNER:-1000:1000}"
LOCAL_DATA_ROOT="${LOCAL_DATA_ROOT:-$CLIENT_HOME/.local/share/nas-game-data}"
```

### 3.3 What `nas-games-mount` Does Automatically

- **On mount (`nas-games-mount`):**
  1. Waits up to 120s for the NAS to respond to ping, logs into the iSCSI target, waits for the partition block device, and mounts `/media/nas_games`.
  2. Reads `/media/nas_games/.nas_client_local_paths.txt` (or `.nas_redirects.json`), **rename-stashes** any existing Windows `mklink /J` junctions into `.nas_winlinks_client/<id>`, and swaps in Linux symlinks pointing to the PC's local SSD. Existing contents of a not-yet-redirected directory (for example a HoYoPass login token or shader cache created before the swap) are seeded into the local folder first. Normal entries use `$LOCAL_DATA_ROOT/<id>`; HoYo entries under `hoyo/<game>/` use the matching AGL `packages/persistent/*-<game>/local_data/<id>` directory when present (so `HoYoPass` stays writable inside AGL's `bwrap` sandbox), falling back to `$LOCAL_DATA_ROOT/<id>` for Honkers Railway Launcher-only installs.
  3. Starts a background **link watcher** (`--watch`, interval `WATCH_INTERVAL`, default 2s) that keeps reconciling redirects while the NAS is mounted. If a game creates missing parent folders later (e.g. `StarRail_Data/SDKCaches/HoYoPass` after launching the game) or the NAS adds a new entry to `.nas_client_local_paths.txt`, the redirect is applied automatically without remounting. `--unmount` stops the watcher before restoring links.
  4. Redirects `SteamLibrary/steamapps/compatdata` to your PC's local `~/.local/share/Steam/steamapps/compatdata` (Proton prefixes stay fast and local!).
  5. Auto-discovers **Anime Games Launcher (AGL)** HoYo game directories under `~/.local/share/anime-games-launcher/packages/persistent/*-<game>` and bind-mounts each NAS HoYo folder (`Star Rail Games`, `Genshin Impact game`, `ZenlessZoneZero Game`, `Petit Planet Game`, `Honkai Impact 3rd game`) onto `global_game_files` so `bwrap` sees it read-write!
  6. Auto-discovers **Honkers Railway Launcher (HRL)** game paths from `~/.local/share/honkers-railway-launcher/config.json` (defaulting to `honkers-railway-launcher/HSR` and `HSR China` on a fresh PC) and bind-mounts the NAS `Star Rail Games` / `Star Rail Game` folders directly onto those paths when the target is missing or empty. HRL runs Wine without `bwrap`, so the standard Linux `HoYoPass -> $LOCAL_DATA_ROOT/hsr_login` redirect works there.
- **On unmount (`nas-games-mount --unmount`):**
  1. Unmounts all AGL and HRL bind mounts and Steam `compatdata` binds.
  2. Removes the temporary Linux symlinks and **restores the exact original Windows junctions** back out of `.nas_winlinks_client/`.
  3. Runs `sync`, unmounts `/media/nas_games`, and runs `iscsiadm --logout` cleanly so the NAS disconnect watcher immediately detects the logout and runs Smart Auto-Merge / clone refresh!
- **Status check (`sudo /usr/local/sbin/nas-games-mount --status`):** Prints mount status, swapped links, Steam compat link, and active AGL/HRL bind mounts.

### 3.4 Automate on Boot & Shutdown

**Option A — OpenRC (Gentoo / Alpine / Artix):**

```bash
sudo install -m 0755 client/nas-games.openrc /etc/init.d/nas-games
sudo rc-update add nas-games default
sudo rc-service nas-games start
```

**Option B — systemd (Ubuntu / Arch / Fedora / SteamOS):**

Create `/etc/systemd/system/nas-games.service`:

```ini
[Unit]
Description=NAS iSCSI Game LUN Mount, Link Swapper & AGL Bind Mounts
After=network-online.target open-iscsi.service iscsid.service
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/nas-games-mount
ExecStop=/usr/local/sbin/nas-games-mount --unmount
TimeoutStartSec=180
TimeoutStopSec=60

[Install]
WantedBy=multi-user.target
```

Enable and start it:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now nas-games.service
```

---

[← Page 5: Writing VM Update Scripts](05-writing-vm-game-update-scripts.md) · [Home](../../README.md) · **Page 6: Client PC Setup** · [Next: Clone Changes, AI Mode & Day-2 Operations →](07-clone-changes-ai-mode-and-operations.md)
