# Page 5 — How to Write a Simple Script to Update Games in the Windows VM

[← Page 4: Windows VM Setup](04-windows-vm-setup-incus.md) · [Home](../../README.md) · **Page 5: Writing VM Update Scripts** · [Next: Client PC Setup (Windows, Linux & Dual-Boot) →](06-client-pc-setup-windows-and-linux.md)

---

This chapter is a practical developer guide showing **how to write your own simple, reliable Windows VM game update script** — whether you are updating a CLI-friendly game patcher, a PowerShell workflow, a GUI-only game launcher (like Riot Client, Battle.net, Garena, Epic, or EA), or **multiple Windows games in a single VM boot**.

---

## 1. Understand the Host ↔ VM Contract (Only 4 Rules!)

You don't need SSH, WinRM, agents, or network APIs between the NAS host and the Windows VM. The entire communication contract uses just **4 simple rules**:

1. **Wait for network + drive `E:`** — Windows boots quickly, so wait a few seconds until the network and `E:\` are ready.
2. **Stream human-readable logs to `\\.\COM1`** — Everything written to `\\.\COM1` is captured automatically in `/tmp/fco_vm_status.log` on the NAS and streamed live into `update_all_games.py` logs and Cockpit's **Windows VM** tab!
3. **Emit a final `STATUS=` line on its own line before shutting down:**
   - `STATUS=NO_UPDATE` -> Host treats the run as **success** (exit `0`, game already up to date).
   - `STATUS=UPDATED` -> Host treats the run as **success** (exit `0`, new patch applied!).
   - `STATUS=ERROR_<REASON>` (or missing `STATUS=` line) -> Host treats the run as **failed** (exit `1`).
4. **Shut down Windows cleanly (`shutdown /s /t 2 /f`)** — With `powercfg /h off` configured, Windows flushes all dirty NTFS buffers on `E:` and powers off. Once Incus sees state `STOPPED`, the NAS host reads the final `STATUS=` line and refreshes idle PC clones.

```mermaid
sequenceDiagram
    participant Host as Linux NAS (update-fco.sh)
    participant VM as Windows VM (tiny10)
    Host->>Host: Verify tiny10 STOPPED & lv_game_master unmounted
    Host->>VM: incus start tiny10
    VM->>VM: Auto-login -> Task Scheduler runs updater script
    VM-->>Host: COM1 log lines ("[MyGame] Checking patch...")
    VM->>VM: Run updater + sync metadata to E:\
    VM-->>Host: COM1 final line: STATUS=UPDATED (or STATUS=NO_UPDATE)
    VM->>VM: shutdown /s /t 2 /f (flushes NTFS cleanly)
    Host->>Host: Sees VM STOPPED, checks STATUS=, refreshes idle clones
```

---

## 2. Pattern 1 — Minimal Python VM Updater (Zero Dependencies, ~90 Lines)

Start with this clean template when your game has a **CLI updater, standalone patcher `.exe`, or silent command-line flag** (or when downloading/unpacking a game archive onto `E:\`). It uses **only the Python standard library** — no `pip install` needed.

Save as `C:\Updater\update_mygame.py`:

```python
"""Minimal unattended Windows VM game updater template (Python stdlib only)."""

import os
import socket
import subprocess
import sys
import time

# ---- Configuration ----------------------------------------------------------
COM_PORT = r"\\.\COM1"
GAME_DRIVE = r"E:\\"
GAME_DIR = r"E:\MyGame"
UPDATER_EXE = r"E:\MyGame\MyGamePatcher.exe"
UPDATER_ARGS = ["--silent", "--update-only"]

INTERNET_HOST = "1.1.1.1"
INTERNET_TIMEOUT = 60
UPDATE_TIMEOUT = 3600           # 60 minutes max
AUTO_SHUTDOWN = True
SHUTDOWN_COUNTDOWN = 15
NO_SHUTDOWN_FLAG = r"C:\Updater\NO_SHUTDOWN"   # Create this file to pause shutdown
# -----------------------------------------------------------------------------


class ComLogger:
    r"""Writes every line to both the console and \\.\COM1."""

    def __init__(self, port: str = COM_PORT) -> None:
        self._fd = None
        try:
            # Windows serial devices MUST be opened without O_CREAT / O_TRUNC
            self._fd = os.open(port, os.O_WRONLY | getattr(os, "O_BINARY", 0))
        except OSError as exc:
            print(f"[WARN] Could not open {port}: {exc}")

    def log(self, msg: str) -> None:
        print(msg, flush=True)
        if self._fd is not None:
            try:
                os.write(self._fd, (msg + "\n").encode("utf-8", errors="replace"))
            except OSError:
                pass

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


def wait_for_network(host: str, port: int = 443, timeout: int = INTERNET_TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=3.0):
                return True
        except OSError:
            time.sleep(2)
    return False


def wait_for_drive(path: str, timeout: int = 30) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.isdir(path):
            return True
        time.sleep(1)
    return False


def dir_fingerprint(root: str) -> tuple[int, int]:
    """Quick (file_count, total_bytes) snapshot to detect whether files changed."""
    count = 0
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            try:
                st = os.stat(os.path.join(dirpath, name))
                count += 1
                total += st.st_size
            except OSError:
                pass
    return count, total


def main() -> int:
    com = ComLogger()
    exit_code = 0
    try:
        com.log("[MyGame] Waiting for game drive and network...")
        if not wait_for_drive(GAME_DRIVE):
            com.log("[MyGame] ERROR: Game drive E:\\ is missing!")
            com.log("STATUS=ERROR_NO_DRIVE")
            return 1
        if not wait_for_network(INTERNET_HOST):
            com.log("[MyGame] ERROR: No internet connectivity.")
            com.log("STATUS=ERROR_NO_INTERNET")
            return 1

        before = dir_fingerprint(GAME_DIR)
        com.log(f"[MyGame] Launching updater: {UPDATER_EXE}")

        proc = subprocess.run(
            [UPDATER_EXE, *UPDATER_ARGS],
            cwd=GAME_DIR,
            timeout=UPDATE_TIMEOUT,
            capture_output=True,
            text=True,
            errors="replace",
            shell=False,
        )
        for line in (proc.stdout or "").splitlines():
            if line.strip():
                com.log(f"[MyGame] {line.strip()}")

        if proc.returncode != 0:
            com.log(f"[MyGame] ERROR: Updater exited with code {proc.returncode}")
            com.log(f"STATUS=ERROR_EXIT_{proc.returncode}")
            return 1

        after = dir_fingerprint(GAME_DIR)
        if after != before:
            com.log("[MyGame] Patch files changed on disk.")
            com.log("STATUS=UPDATED")
        else:
            com.log("[MyGame] Already up to date.")
            com.log("STATUS=NO_UPDATE")
        return 0

    except subprocess.TimeoutExpired:
        com.log("[MyGame] ERROR: Updater timed out.")
        com.log("STATUS=ERROR_TIMEOUT")
        exit_code = 1
        return 1
    except Exception as exc:
        com.log(f"[MyGame] ERROR: Unhandled exception: {exc}")
        com.log("STATUS=ERROR_CRASH")
        exit_code = 1
        return 1
    finally:
        if AUTO_SHUTDOWN and not os.path.exists(NO_SHUTDOWN_FLAG):
            com.log(f"[VM] Shutting down cleanly in {SHUTDOWN_COUNTDOWN}s (Ctrl+C to cancel)...")
            try:
                time.sleep(SHUTDOWN_COUNTDOWN)
                com.close()
                subprocess.run(["shutdown", "/s", "/t", "2", "/f"], shell=False)
            except KeyboardInterrupt:
                com.log("[VM] Shutdown cancelled for manual maintenance.")
                com.close()
        else:
            com.log("[VM] Auto-shutdown skipped (disabled or NO_SHUTDOWN file present).")
            com.close()


if __name__ == "__main__":
    sys.exit(main())
```

> **Pro tip (`NO_SHUTDOWN` kill-switch):** Whenever you want to boot `tiny10` for manual maintenance without racing the 15-second `Ctrl+C` countdown, create an empty file `C:\Updater\NO_SHUTDOWN` (or check a flag file on `E:\`). Delete it when you're done.

---

## 3. Pattern 2 — Simple Pure PowerShell Script (No Python Required!)

If you prefer not to install Python on `tiny10` at all, you can write the updater in plain PowerShell 5.1 (built into every Windows install).

Save as `C:\Updater\update_mygame.ps1`:

```powershell
#Requires -Version 5.1
$ErrorActionPreference = 'Stop'

$GameDrive       = 'E:\'
$GameDir         = 'E:\MyGame'
$UpdaterExe      = 'E:\MyGame\MyGamePatcher.exe'
$UpdaterArgs     = @('--silent', '--update-only')
$PDataSrc        = 'C:\ProgramData\MyLauncher'     # Optional: set '' if not needed
$PDataDst        = 'E:\_mylauncher_pdata'
$AutoShutdown    = $true
$ShutdownDelay   = 15

# Open COM1 once for unbuffered status streaming
$Serial = $null
try {
    $Serial = [System.IO.File]::Open('\\.\COM1', [System.IO.FileMode]::Open, [System.IO.FileAccess]::Write, [System.IO.FileShare]::ReadWrite)
} catch {
    Write-Warning "COM1 unavailable: $_"
}

function Write-NasLog([string]$Text) {
    Write-Host $Text
    if ($Serial) {
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($Text + "`n")
        $Serial.Write($bytes, 0, $bytes.Length)
        $Serial.Flush()
    }
}

$status = 'STATUS=ERROR_UNKNOWN'
try {
    # 1. Wait for E:\ and internet
    for ($i = 0; $i -lt 30 -and -not (Test-Path $GameDrive); $i++) { Start-Sleep 1 }
    if (-not (Test-Path $GameDrive)) { $status = 'STATUS=ERROR_NO_DRIVE'; throw "Drive $GameDrive missing" }

    $online = $false
    for ($i = 0; $i -lt 30; $i++) {
        if (Test-Connection -ComputerName '1.1.1.1' -Count 1 -Quiet -ErrorAction SilentlyContinue) {
            $online = $true; break
        }
        Start-Sleep 2
    }
    if (-not $online) { $status = 'STATUS=ERROR_NO_INTERNET'; throw "No internet" }

    # 2. Record version or file count before updating
    $beforeCount = (Get-ChildItem -LiteralPath $GameDir -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum)

    Write-NasLog "[MyGame] Running $UpdaterExe ..."
    $proc = Start-Process -FilePath $UpdaterExe -ArgumentList $UpdaterArgs -WorkingDirectory $GameDir -Wait -PassThru
    if ($proc.ExitCode -ne 0) {
        $status = "STATUS=ERROR_EXIT_$($proc.ExitCode)"
        throw "Updater exited with code $($proc.ExitCode)"
    }

    # 3. Optional: mirror launcher metadata from C:\ProgramData to E:\
    if ($PDataSrc -and (Test-Path $PDataSrc)) {
        Write-NasLog "[MyGame] Syncing metadata $PDataSrc -> $PDataDst ..."
        & robocopy $PDataSrc $PDataDst /MIR /R:2 /W:2 /NFL /NDL /NJH /NJS | Out-Null
        if ($LASTEXITCODE -ge 8) { Write-NasLog "[WARN] Robocopy code $LASTEXITCODE" }
    }

    $afterCount = (Get-ChildItem -LiteralPath $GameDir -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum)
    if ($afterCount.Count -ne $beforeCount.Count -or $afterCount.Sum -ne $beforeCount.Sum) {
        $status = 'STATUS=UPDATED'
    } else {
        $status = 'STATUS=NO_UPDATE'
    }
} catch {
    Write-NasLog "[MyGame] ERROR: $_"
} finally {
    Write-NasLog $status
    if ($Serial) { $Serial.Close() }
    if ($AutoShutdown -and -not (Test-Path 'C:\Updater\NO_SHUTDOWN')) {
        Write-Host "Shutting down in ${ShutdownDelay}s (Ctrl+C to abort)..."
        Start-Sleep -Seconds $ShutdownDelay
        & shutdown.exe /s /t 2 /f
    }
}
```

Schedule it at logon with:
```powershell
New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -File C:\Updater\update_mygame.ps1"
```

---

## 4. Pattern 3 — Automating a GUI-Only Game Launcher (`pyautogui` + OpenCV)

Many Windows launchers (Garena, Riot, Battle.net, EA, Epic, custom MMOs) **only update through a graphical button**. Look at [`fco/fco_update.py`](../../fco/fco_update.py) for our full production reference, and apply these **7 battle-tested lessons** so your GUI script never gets stuck silently:

### The 7 Rules for Reliable GUI Automation in a Headless VM

1. **Always enable DPI awareness at line 1 of your script:**
   ```python
   import ctypes, sys
   if sys.platform == "win32":
       ctypes.windll.shcore.SetProcessDpiAwareness(2)
   ```
   Without this, Windows scaling shifts screenshot coordinates vs. click coordinates and clicks miss the button.

2. **Crop templates tightly around ONLY the button or unique text:**
   - Good: `btn_update.png` is just the `160×36 px` blue **"Update"** button.
   - Bad: cropping half the window (animated logos, version numbers, or background banners break matching).
   - Keep Windows Display Scale at **100%** and use `confidence=0.80` with `opencv-python`.

3. **Always focus/activate the window before clicking:**
   A single click on an unfocused background window only activates it — Windows swallows the button press! Either call `SetForegroundWindow` + click the window's title bar first, or send a brief real press (`mouseDown()`, `sleep(0.08)`, `mouseUp()`).

4. **Verify that the click actually changed the screen:**
   Hover over the button, capture a small screenshot signature (`before = pyautogui.screenshot(region=...).tobytes()`), click, wait 2 seconds, and check `after != before`. If nothing changed, refocus and retry — or post `WM_LBUTTONDOWN` / `WM_LBUTTONUP` directly to the HWND (see `_post_button_click` in `fco/fco_update.py`).

5. **Run elevated (Administrator) in Task Scheduler:**
   If the game launcher runs elevated (common for anti-cheat / `Program Files` updaters), Windows UIPI silently drops clicks from a non-admin Python process. Set `-RunLevel Highest` in Task Scheduler.

6. **Always capture a diagnostic screenshot BEFORE closing the launcher on error/timeout:**
   ```python
   pyautogui.screenshot(os.path.join(BASE_DIR, "last_error.png"))
   ```
   If an unattended 04:00 AM update fails, `last_error.png` immediately tells you whether a new EULA popup, captcha, or redesigned button appeared!

7. **Detect completion by BOTH UI image AND process/network/disk activity:**
   Some launchers change `"Update"` to `"Play"` when finished, while others exit automatically. Poll every 5 seconds until `find_center("btn_play.png")` matches OR `proc.poll() is not None` (then re-check once!).

### Compact GUI Updater Example (Python + `pyautogui`)

```python
"""Compact GUI launcher auto-updater (install: pip install pyautogui opencv-python pillow)."""

import ctypes, os, subprocess, sys, time
import pyautogui

if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
pyautogui.FAILSAFE = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LAUNCHER_EXE = r"C:\Program Files\SomeLauncher\Launcher.exe"
CONFIDENCE = 0.80

def find_img(name: str):
    path = os.path.join(BASE_DIR, name)
    if not os.path.exists(path):
        return None
    try:
        return pyautogui.locateCenterOnScreen(path, confidence=CONFIDENCE)
    except Exception:
        return None

def safe_click(point) -> None:
    pyautogui.moveTo(int(point.x), int(point.y))
    time.sleep(0.25)
    pyautogui.mouseDown()
    time.sleep(0.08)
    pyautogui.mouseUp()

def run_gui_update(com_log) -> str:
    """Return 'UPDATED', 'NO_UPDATE', or 'ERROR_*'."""
    proc = subprocess.Popen([LAUNCHER_EXE])
    try:
        # 1. Wait up to 60s for launcher to show either "Play" (up to date) or "Update"
        deadline = time.monotonic() + 60
        state = None
        while time.monotonic() < deadline:
            if find_img("btn_play.png"):
                state = "NO_UPDATE"
                break
            btn = find_img("btn_update.png")
            if btn:
                com_log("[Launcher] Update available! Clicking Update...")
                safe_click(btn)
                state = "UPDATING"
                break
            time.sleep(2)

        if state == "NO_UPDATE":
            return "NO_UPDATE"
        if state != "UPDATING":
            pyautogui.screenshot(os.path.join(BASE_DIR, "last_ui_not_found.png"))
            return "ERROR_UI_NOT_FOUND"

        # 2. Wait up to 90 minutes for "Play" (or "Done") button to reappear
        patch_deadline = time.monotonic() + 5400
        while time.monotonic() < patch_deadline:
            if find_img("btn_play.png"):
                time.sleep(5)  # let disk buffers settle
                return "UPDATED"
            time.sleep(5)

        pyautogui.screenshot(os.path.join(BASE_DIR, "last_timeout.png"))
        return "ERROR_TIMEOUT"
    finally:
        proc.terminate()
        time.sleep(2)
        subprocess.run(["taskkill", "/F", "/IM", os.path.basename(LAUNCHER_EXE)], capture_output=True)
```

---

## 5. Pattern 4 — Updating Multiple Games in ONE VM Boot (Easiest Multi-Game Setup!)

You **do not** need to create a second Windows VM or modify any Linux Python code just to add a second or third Windows-only game!

Simply have Task Scheduler launch one lightweight runner (`C:\Updater\run_all_vm_games.py`) that executes each game updater sequentially, streams logs to COM1, aggregates the final status, and shuts down **once** at the end:

```python
"""Run multiple Windows game updaters in a single tiny10 boot."""

import os, subprocess, sys, time

COM_PORT = r"\\.\COM1"
AUTO_SHUTDOWN = True
SHUTDOWN_COUNTDOWN = 15

# Each child script should accept --no-shutdown and print STATUS=UPDATED / STATUS=NO_UPDATE / STATUS=ERROR_*
GAMES = [
    ("FC Online", [sys.executable, r"C:\Updater\fco_update.py"]),          # or refactored helper
    ("MyGame",    [sys.executable, r"C:\Updater\update_mygame.py", "--no-shutdown"]),
]

def open_com():
    try:
        return os.open(COM_PORT, os.O_WRONLY | getattr(os, "O_BINARY", 0))
    except OSError:
        return None

def com_print(fd, text: str) -> None:
    print(text, flush=True)
    if fd is not None:
        try:
            os.write(fd, (text + "\n").encode("utf-8", errors="replace"))
        except OSError:
            pass

def main() -> int:
    fd = open_com()
    any_updated = False
    any_failed = False
    try:
        for name, cmd in GAMES:
            com_print(fd, f"=== [{name}] Starting update ===")
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
            )
            game_status = ""
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.rstrip("\r\n")
                if line.startswith("STATUS="):
                    game_status = line.strip()
                com_print(fd, f"[{name}] {line}")
            rc = proc.wait()

            if game_status == "STATUS=UPDATED":
                any_updated = True
            elif game_status == "STATUS=NO_UPDATE" and rc == 0:
                pass
            else:
                any_failed = True
                com_print(fd, f"[{name}] FAILED (rc={rc}, status={game_status or 'NONE'})")

        if any_failed:
            com_print(fd, "STATUS=ERROR_PARTIAL_FAILURE")
            return 1
        elif any_updated:
            com_print(fd, "STATUS=UPDATED")
            return 0
        else:
            com_print(fd, "STATUS=NO_UPDATE")
            return 0
    finally:
        if AUTO_SHUTDOWN and not os.path.exists(r"C:\Updater\NO_SHUTDOWN"):
            com_print(fd, f"[VM] All VM games finished. Shutting down in {SHUTDOWN_COUNTDOWN}s...")
            try:
                time.sleep(SHUTDOWN_COUNTDOWN)
                if fd is not None:
                    os.close(fd)
                subprocess.run(["shutdown", "/s", "/t", "2", "/f"], shell=False)
            except KeyboardInterrupt:
                com_print(fd, "[VM] Shutdown cancelled.")
                if fd is not None:
                    os.close(fd)
        elif fd is not None:
            os.close(fd)

if __name__ == "__main__":
    sys.exit(main())
```

> **Note:** When running `fco_update.py` as a child inside `run_all_vm_games.py`, set `AUTO_SHUTDOWN = False` inside `fco_update.py` (so `fco_update.py` doesn't shut down the VM before the second game runs!) and let `run_all_vm_games.py` own `COM1` and the final shutdown.

---

## 6. Handling Launchers That Store Metadata on `C:` Instead of `E:`

Some Windows launchers (like Garena!) install the game files on `E:\` but store the **"installed version / patch manifest"** database on `C:\ProgramData\...` or `%LocalAppData%\...`.

If `tiny10` updates the game on `E:\`, client PC1's own `C:\ProgramData` still thinks the old version is installed — causing the client launcher to re-download the patch!

**The clean 2-step solution (used by `fco/fco_update.py`):**

1. **Inside the VM updater script (after patching succeeds):** mirror the launcher's `C:\ProgramData\<Launcher>` folder onto a hidden/prefixed folder on the master game drive:
   ```cmd
   robocopy "C:\ProgramData\Garena" "E:\_garena_pdata" /MIR /R:2 /W:2
   ```
   *(Remember: Robocopy exit codes `0–7` mean success; `>= 8` means an error!)*
2. **On each client Windows PC (at logon or before launching the game):** mirror `E:\_garena_pdata` back into `C:\ProgramData\Garena` (or run a 2-line logon script / wrapper shortcut):
   ```cmd
   robocopy "E:\_garena_pdata" "C:\ProgramData\Garena" /MIR /R:2 /W:2
   ```
   *(Make sure the launcher service isn't running while syncing, or exclude log files with `/XF *.log`.)*

---

## 7. Optional: Wiring a Separate VM Game Phase into `nas_updater` & Cockpit

If instead of running all games inside `tiny10`'s single `fco` boot you want a **dedicated phase and Cockpit card** (for example, a second Incus VM `tiny10-riot` with its own `--only riot` phase):

1. **Create a host wrapper script** (e.g., `riot/update-riot.sh`) modeled directly on [`fco/update-fco.sh`](../../fco/update-fco.sh) (with its own `VM_NAME`, `STATUS_FILE="/tmp/riot_vm_status.log"`, and `LOCK_FILE="/tmp/update-riot.lock"`).
2. **Add the phase to `update_all_games.py`:**
   - Add `"riot"` to `parse_only_phases()`.
   - Add `run_riot: bool` to `OrchestratorConfig` and `--skip-riot` to `build_arg_parser()`.
   - Call `run_riot_update(cfg, logger)` right after `run_fco_update()` inside `_orchestrate_inner()`, calling `aia.unload_llm_before_vm_start()`, `wr.recover_swapped_links_if_needed()`, and `mcc.bump_master_generation(...)` just like FCO does.
3. **Register it in Cockpit (`cockpit/nas_cockpit_api.py`):**
   - Add an entry to `discover_vm_games()` (around line 4873) returning `id`, `name`, `launcher`, `phase`, `vm_name`, `script`, `script_exists`, `description`, and `last_log`.
   - Cockpit's **Windows VM** tab automatically renders a row with `Update Now` and `Dry Run` buttons for every entry returned by `discover_vm_games()`!
4. **Update docs & unit tests** (see [Page 9 — Maintaining README.md & Docs](09-maintaining-readme-and-docs.md)).

---

[← Page 4: Windows VM Setup](04-windows-vm-setup-incus.md) · [Home](../../README.md) · **Page 5: Writing VM Update Scripts** · [Next: Client PC Setup (Windows, Linux & Dual-Boot) →](06-client-pc-setup-windows-and-linux.md)
