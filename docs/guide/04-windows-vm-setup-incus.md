# Page 4 — Setting Up the Windows Updater VM (`tiny10`) in Incus

[← Page 3: Updaters & Automation](03-game-updaters-and-automation.md) · [Home](../../README.md) · **Page 4: Windows VM Setup** · [Next: Writing Simple VM Game Update Scripts →](05-writing-vm-game-update-scripts.md)

---

Steam and HoYoPlay update natively on Linux. However, some games — such as **Garena FC Online**, Riot Client (*Valorant*, *League of Legends*), Battle.net, EA App, or Epic/standalone launchers — only have Windows updaters.

To automate those games cleanly without leaving a gaming PC turned on, `nas_updater` boots a lightweight, headless **Windows VM (`tiny10`)** inside **Incus** during scheduled off-peak hours (`04:00, 06:00, 08:00` by default):

1. The Linux host verifies `lv_game_master` is completely unmounted and closed (and unloads Ollama LLM if AI Mode is active).
2. `fco/update-fco.sh` starts `tiny10` via `incus start tiny10`.
3. Windows auto-logs in, runs your boot updater script (`fco/fco_update.py` or a custom multi-game runner), streams every log line and final `STATUS=...` out of **COM1** to `/tmp/fco_vm_status.log` on the NAS, and runs a clean Windows shutdown (`shutdown /s /t 2 /f`).
4. Once Incus reports `STOPPED`, `update_all_games.py` checks `STATUS=UPDATED` / `STATUS=NO_UPDATE`, bumps `master_gen`, and refreshes idle PC thin clones.

---

## 1. Install & Initialize Incus on the NAS

Skip if you already installed Incus in Page 2.

```bash
# Install Incus, QEMU/KVM, UEFI firmware (OVMF), and optional Web UI assets
sudo apt update
sudo apt install -y incus incus-ui-canonical qemu-system-x86 ovmf

# Allow your NAS_RUN_AS_USER to run `incus` without root
sudo usermod -aG incus-admin "$USER"
newgrp incus-admin

# Verify KVM hardware virtualization is available
ls -la /dev/kvm

# Initialize Incus (accept sensible defaults: dir/btrfs/lvm pool on OS SSD, bridge network incusbr0)
sudo incus admin init
```

Check Incus readiness from the terminal (or open **Incus** in Cockpit's sidebar):

```bash
./cockpit-incus/install_incus_cockpit.sh --check
```

---

## 2. Create the Windows VM (`tiny10`)

A stripped-down Windows 10 image (such as Tiny10 or Windows 10 LTSC) runs comfortably with **2–4 vCPUs**, **2.5–4 GiB RAM**, and a **35–50 GiB OS disk**.

> **Low-RAM tip (8 GB NAS hosts):** Keep a Windows **pagefile** enabled (`System managed` or 2–4 GiB on `C:`) inside `tiny10` so `limits.memory=2.5GiB` or `3GiB` never hits guest OOM during large FC Online patch extractions.

### 2.1 Prepare a Repacked Windows ISO (with VirtIO Drivers)

Incus VMs use VirtIO SCSI/network devices, so Windows Setup needs VirtIO drivers. The easiest approach is `distrobuilder` (repacks a Windows ISO with VirtIO drivers slipstreamed) or attaching the `virtio-win.iso` as a second CD-ROM during installation:

```bash
# Create an empty VM named tiny10 (must match NAS_VM_NAME in .env)
incus init tiny10 --empty --vm \
  -c limits.cpu=2 \
  -c limits.memory=3GiB \
  -c security.secureboot=false

# Resize the VM's root (C:) disk
incus config device override tiny10 root size=45GiB

# Attach your Windows 10 / Tiny10 ISO (and optionally virtio-win.iso)
incus config device add tiny10 install disk source=/path/to/tiny10-repacked.iso boot.priority=10
# Optional if drivers are not slipstreamed into the ISO:
# incus config device add tiny10 virtio disk source=/path/to/virtio-win.iso
```

Start the VM and open its VGA graphical console to complete Windows installation:

```bash
incus start tiny10 --console=vga
# Or open the VGA console directly inside Cockpit -> Incus sidebar -> tiny10 -> Console
```

After Windows finishes installing (and VirtIO network + QEMU guest agent / `virtio-win-guest-tools.exe` are installed):

1. Shut down Windows cleanly.
2. Remove the install ISO device(s):
   ```bash
   incus config device remove tiny10 install
   # incus config device remove tiny10 virtio   # if attached
   ```

---

## 3. Attach `lv_game_master` & Map COM1 Serial Logging

Before configuring devices, verify **`tiny10` is `STOPPED`** and **`lv_game_master` is unmounted and closed on the Linux host**:

```bash
sudo ./clone_serving.py check-master
```

### 3.1 Attach Raw Master LV to `tiny10`

Attach `/dev/vg_raid0/lv_game_master` as a raw block disk. `fco/update-fco.sh` automatically parses `incus config show tiny10 --expanded` for both `source: /dev/...` devices and `raw.qemu` `/dev/...` paths so it will **refuse to start `tiny10`** if the host ever has that LV mounted!

```bash
incus config device add tiny10 game_master disk source=/dev/vg_raid0/lv_game_master
```

### 3.2 Map QEMU COM1 Serial Port to `/tmp/fco_vm_status.log`

The host updater (`fco/update-fco.sh`) reads real-time VM logs and the final `STATUS=...` result from `/tmp/fco_vm_status.log`. Map the VM's ISA serial port (`COM1` inside Windows) directly to that file via `raw.qemu`:

```bash
incus config set tiny10 raw.qemu -- "-chardev file,id=fcolog,path=/tmp/fco_vm_status.log -device isa-serial,chardev=fcolog"
```

Verify the VM configuration:

```bash
incus config show tiny10 --expanded
```

You should see:
- `game_master` with `source: /dev/vg_raid0/lv_game_master`
- `raw.qemu` containing `/tmp/fco_vm_status.log`

> **How `/tmp/fco_vm_status.log` permissions work (Linux `fs.protected_regular`):**
> QEMU runs as `root` and normally creates `/tmp/fco_vm_status.log` with mode `0600` (`root:root`), which would block non-root `update-fco.sh` from reading it. When you run via `sudo ./update_all_games.py --only fco` (or via Cockpit / `nas-game-updater-vm.timer`), `_prepare_fco_status_file()` automatically pre-creates `/tmp/fco_vm_status.log` as `root:<run_as_gid>` with mode `0640` so both QEMU and `NAS_RUN_AS_USER` work cleanly.

---

## 4. Configure the Windows Guest Inside `tiny10`

Start `tiny10` once manually for setup (always via Cockpit **Windows VM** -> **Start VM**, or after confirming `sudo ./clone_serving.py check-master` exits 0):

```bash
sudo ./clone_serving.py check-master && incus start tiny10 --console=vga
```

Perform every step below inside Windows:

### 4.1 Disable Hibernation & Fast Startup (MANDATORY!)

Open **Command Prompt (Run as Administrator)** and run:

```cmd
powercfg /h off
```

**Why this is mandatory:** With Windows Fast Startup enabled, "Shut down" actually hibernates the kernel and leaves NTFS dirty flags on `E:`. Linux `ntfs3` will then refuse to mount `lv_game_master` read-write during Phase 1 (Steam/HoYo updates). `powercfg /h off` guarantees every shutdown flushes and cleanly unmounts NTFS.

### 4.2 Assign Fixed Drive Letter `E:` to `lv_game_master`

1. Open **Disk Management** (`diskmgmt.msc`).
2. Locate the attached `lv_game_master` disk (the `Games` NTFS volume containing `SteamLibrary` and `hoyo`).
3. If it is Offline, right-click -> **Online**.
4. Right-click the NTFS partition -> **Change Drive Letter and Paths…** -> assign **`E:`** (or update `GAME_PDATA_SYNC_DIR` in your updater script to match your chosen drive letter).

### 4.3 Disable Sleep, Screen Lock & Auto-Logon

Because GUI updaters need an unlocked interactive desktop session after boot:

1. **Disable sleep & display timeout** (Admin CMD):
   ```cmd
   powercfg /change standby-timeout-ac 0
   powercfg /change monitor-timeout-ac 0
   ```
2. **Set fixed display resolution & 100% DPI scaling:**
   Open **Settings -> System -> Display**:
   - Set **Scale** to **100%** (critical so screenshot template matching matches 1:1 pixels).
   - Pick a fixed resolution (e.g., `1280×720` or `1920×1080`).
3. **Enable automatic Windows sign-in:**
   - Run `netplwiz` (or Sysinternals `Autologon.exe`) -> uncheck *"Users must enter a user name and password to use this computer"* -> enter your local Windows username and password.
4. **Pause disruptive Windows Update reboots** so Windows doesn't interrupt a 40-minute game patch mid-download.

### 4.4 Test COM1 Serial Output from Windows

Verify that text written to `\\.\COM1` inside Windows appears immediately in `/tmp/fco_vm_status.log` on the NAS!

Inside Windows CMD:
```cmd
echo HELLO_FROM_TINY10 > \\.\COM1
```

On the Linux NAS (SSH):
```bash
sudo cat /tmp/fco_vm_status.log
# Expected: HELLO_FROM_TINY10
```

If nothing appears, check Device Manager inside Windows under **Ports (COM & LPT)** to ensure **Communications Port (COM1)** exists and matches your `raw.qemu` serial device.

### 4.5 Install Python & GUI Automation Dependencies (if using Python scripts)

1. Download and install **Python 3.11+** for Windows (check **"Add python.exe to PATH"**).
2. Create `C:\Updater\` and install dependencies needed by `fco/fco_update.py` (only needed for GUI image-matching scripts; CLI-only Python scripts need zero packages):
   ```cmd
   mkdir C:\Updater
   pip install pyautogui opencv-python pillow
   ```

---

## 5. Reference Setup: Garena FC Online (`fco/fco_update.py`)

If you are setting up the built-in **FC Online** updater:

1. Install **Garena** to `C:\Program Files (x86)\Garena\Garena` and install/point **FC Online** on `E:\` (your master game volume).
2. Copy `fco/fco_update.py` from this repository into `C:\Updater\fco_update.py`.
3. Check the constants near the top of `C:\Updater\fco_update.py`:
   - `GARENA_ROOT = r"C:\Program Files (x86)\Garena\Garena"`
   - `GARENA_PDATA_SRC = r"C:\ProgramData\Garena"`
   - `GAME_PDATA_SYNC_DIR = r"E:\_garena_pdata"` *(adjust drive letter if not `E:`)*
   - `GARENA_REGION = "VN"` *(adjust if using another Garena region)*
4. Capture 3 tight PNG crops using Windows **Snipping Tool** (at 100% DPI scaling) and save them inside `C:\Updater\` alongside `fco_update.py`:
   - `no_update.png` — tight crop of the *"No app needs to update!"* text.
   - `btn_update.png` — tight crop of **only** the *"Update app selected"* button (not the whole window!).
   - `msg_congrats.png` — tight crop of the *"Congratulations! 1 app updated"* completion message.
5. Test manually first by setting `AUTO_SHUTDOWN = False` temporarily and running **as Administrator**:
   ```cmd
   python C:\Updater\fco_update.py
   ```
   Verify you see `[RESULT] STATUS=NO_UPDATE` or `[RESULT] STATUS=UPDATED` both on screen and in `/tmp/fco_vm_status.log` on the NAS.
6. Set `AUTO_SHUTDOWN = True` back in `C:\Updater\fco_update.py`.

---

## 6. Auto-Run Your Updater Script on Windows Boot (Elevated Task Scheduler)

> **Why Task Scheduler instead of the Startup folder?**
> Windows **UIPI (User Interface Privilege Isolation)** blocks a non-elevated script from clicking buttons inside an elevated game updater window! Creating a Task Scheduler job with **"Run with highest privileges"** solves UIPI cleanly without a UAC prompt.

Run this in an **Administrator PowerShell** inside `tiny10`:

```powershell
$action   = New-ScheduledTaskAction -Execute "python.exe" -Argument "C:\Updater\fco_update.py" -WorkingDirectory "C:\Updater"
$trigger  = New-ScheduledTaskTrigger -AtLogOn
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2)

Register-ScheduledTask `
  -TaskName "NAS-Game-AutoUpdater" `
  -Action $action `
  -Trigger $trigger `
  -Principal $principal `
  -Settings $settings `
  -Force
```

> **Tip — How to cancel auto-shutdown during manual maintenance:**
> `fco_update.py` prints a **15-second countdown** before powering off. Simply press **`Ctrl+C`** in the Python console window (or close it) to stay booted in Windows for manual maintenance! You can also add a `C:\Updater\NO_SHUTDOWN` kill-switch file in your own scripts (see Page 5).

---

## 7. Shut Down `tiny10` & Verify End-to-End from the NAS

1. Shut down `tiny10` cleanly from Windows Start Menu -> Shut down.
2. Confirm on the NAS that `tiny10` is `STOPPED`:
   ```bash
   incus list tiny10
   ```
3. Run the Phase 2 VM update from the NAS:
   ```bash
   sudo ./update_all_games.py --only fco
   ```
4. Watch the live streamed `[FCO] [VM] ...` output! When `tiny10` finishes and shuts down, you should see:
   ```text
   Updater | FCO | OK | VM tiny10 finished cleanly
   ```
5. You can also inspect the COM1 serial log and past `fco/*.log` runs anytime in **Cockpit -> NAS Game Updater -> Windows VM**.

> **Rule of thumb:** Always keep `tiny10` **`STOPPED`** outside scheduled updates or explicit maintenance. All automated Steam, HoYoPlay, clone-refresh, and clone-merge tasks refuse to run while `tiny10` is running.

---

[← Page 3: Updaters & Automation](03-game-updaters-and-automation.md) · [Home](../../README.md) · **Page 4: Windows VM Setup** · [Next: Writing Simple VM Game Update Scripts →](05-writing-vm-game-update-scripts.md)
