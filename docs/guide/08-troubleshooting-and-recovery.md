# Page 8 — Troubleshooting, Recovery & Reference Map

[← Page 7: Operations & AI Mode](07-clone-changes-ai-mode-and-operations.md) · [Home](../../README.md) · **Page 8: Troubleshooting & Recovery** · [Next: Guide for Updating README.md & Docs →](09-maintaining-readme-and-docs.md)

---

Use this playbook to diagnose and recover quickly from every common issue in a `nas_updater` deployment.

---

## 1. Quick Diagnostic Commands

Run these first whenever something looks stuck or unexpected:

```bash
# 1. Master quiescence + every clone's IDLE/ACTIVE state & connected sessions
sudo ./clone_serving.py status --include-master

# 2. Check if any host maintenance mount is active
sudo ./maintenance_mount.py status

# 3. Check LVM thin pool usage (abort threshold is 95%)
sudo lvs -o vg_name,lv_name,lv_attr,data_percent,metadata_percent,origin vg_raid0

# 4. Check Windows VM state
incus list tiny10

# 5. Check systemd timers & watcher status
./install_schedule.sh --show-schedule
systemctl status nas-clone-watcher.service

# 6. Check recent logs
journalctl -u nas-game-updater-steam.service -n 100 --no-pager
journalctl -u nas-game-updater-hoyo.service  -n 100 --no-pager
journalctl -u nas-game-updater-vm.service    -n 100 --no-pager
journalctl -u nas-clone-watcher.service      -n 100 --no-pager
ls -lt ./logs/ ./fco/*.log
```

---

## 2. Symptom → Cause → Fix Playbook

### A. `lv_game_master` refuses to mount on Linux (`ntfs3` dirty / hibernated volume)

- **Symptom:** `mount` fails with `dirty volume`, `hibernated`, or `Input/output error`.
- **Cause:** `tiny10` (or a Windows PC that mounted `game_master` via admin iSCSI) shut down with **Fast Startup / Hibernation** enabled, or crashed hard.
- **Fix:**
  1. Ensure `lv_game_master` is unmounted on Linux, then boot `tiny10`.
  2. Inside `tiny10` Admin CMD, run:
     ```cmd
     powercfg /h off
     chkdsk E: /f
     ```
  3. Shut down `tiny10` cleanly from the Start Menu.
  4. Verify on NAS: `sudo ./update_all_games.py --dry-run`.

---

### B. Updates or VM start abort with "Master volume is maintenance-mounted" or "Lock is busy"

- **Symptom:** `LOCK_BUSY`, `Skipping overlapping run`, or `MAINTENANCE_MOUNTED`.
- **Cause:** Either a scheduled update/install/scan is currently running on `/run/lock/nas-game-updater.lock`, OR a Maintenance Mount switch was left ON.
- **Fix:**
  1. Check active manual/scheduled jobs:
     ```bash
     systemctl status nas-game-updater-steam.service nas-game-updater-hoyo.service \
       nas-game-updater-vm.service nas-game-updater-manual.service \
       nas-game-manager-manual.service nas-clone-changes-manual.service
     ```
  2. Check maintenance mounts:
     ```bash
     sudo ./maintenance_mount.py status
     # If mounted and you're done inspecting files:
     sudo ./maintenance_mount.py unmount --target master
     # Use --force if a terminal/process is holding the directory open:
     sudo ./maintenance_mount.py unmount --target master --force
     ```

---

### C. Thin pool hits `>= 95%` Data% or Meta% safety abort

- **Symptom:** `SafetyAbortError: Thin pool vg_raid0/thinpool_game Data% is 95.4% (>= 95.0%)`.
- **Cause:** One or more thin clones accumulated lots of writes while held or connected, deleted game files weren't trimmed yet, or the pool needs expansion.
- **Fix:**
  1. Refresh idle clones to discard old CoW snapshot deltas:
     ```bash
     sudo ./refresh_clones.py
     ```
  2. If a clone has an expired/unneeded review hold, discard it:
     ```bash
     sudo ./refresh_clones.py --clones lv_game_pc1 --discard
     ```
  3. Reclaim free blocks inside `lv_game_master` via `fstrim` (or mount briefly via `maintenance_mount.py`, run `sudo fstrim -v /mnt/game_master`, then unmount).
  4. If truly out of disk space, uninstall unused games (`sudo ./manage_games.py`) or extend `thinpool_game` / metadata (`sudo lvextend -L +500G vg_raid0/thinpool_game` or `sudo lvextend --poolmetadatasize +1G vg_raid0/thinpool_game`).

---

### D. Clone stays `ACTIVE` after Windows PC shuts down (never auto-refreshes)

- **Symptom:** `clone_serving.py status` still shows `ACTIVE` even though the Windows PC is powered off.
- **Cause:** Windows Fast Startup is enabled on that PC, or the PC lost power abruptly without sending an iSCSI logout.
- **Fix:**
  1. On that Windows PC, run `powercfg /h off` in Admin CMD permanently.
  2. Immediately clear the stale session and refresh the clone on the NAS:
     ```bash
     sudo ./refresh_clones.py --clones lv_game_pc1 --force --disconnect-clients
     ```

---

### E. `tiny10` COM1 serial log `/tmp/fco_vm_status.log` unreadable (`EACCES`) or empty

- **Symptom:** `update-fco.sh` reports `Serial log '/tmp/fco_vm_status.log' is unreadable` or `VM reported: NONE`.
- **Cause:** Running `fco/update-fco.sh` directly as non-root let root QEMU create `/tmp/fco_vm_status.log` with mode `0600 root:root`, OR `raw.qemu` COM1 mapping isn't attached.
- **Fix:**
  1. Always run FCO updates through the root orchestrator (which pre-creates the log as `root:<run_as_gid>` `0640`):
     ```bash
     sudo ./update_all_games.py --only fco
     ```
  2. Verify `incus config show tiny10 --expanded` contains the `raw.qemu` `-chardev file,...,path=/tmp/fco_vm_status.log -device isa-serial,...` line (see Page 4, Section 3.2).
  3. Test `echo TEST > \\.\COM1` from inside `tiny10` CMD.

---

### F. `fco_update.py` fails with `STATUS=ERROR_CLICK_FAILED` or `STATUS=ERROR_UI_NOT_FOUND`

- **Symptom:** `tiny10` boots, opens Garena Update, then exits with `ERROR_CLICK_FAILED` or `ERROR_UI_NOT_FOUND`.
- **Cause:** Usually one of four causes:
  1. Task Scheduler isn't running with **Run with highest privileges** (Windows UIPI blocks synthetic clicks into elevated windows).
  2. Display scaling inside `tiny10` isn't **100%**.
  3. `btn_update.png` was cropped too large (whole window instead of just the button).
  4. A new launcher UI layout/popup appeared.
- **Fix:**
  1. Boot `tiny10` manually and inspect `C:\Updater\last_click_failed.png`, `last_error.png`, or `last_unknown.png`.
  2. Re-crop `btn_update.png`, `no_update.png`, and `msg_congrats.png` tightly at 100% DPI scaling.
  3. Verify Task Scheduler runs with **Highest** privilege (`[elevated=True]` in the COM1 log).

---

### G. Steam install is very slow, stuck, or produces `SizeOnDisk=0`

- **Symptom 1 (Very slow install + high NAS CPU):** Installing a game with 100k–1M+ files (e.g., *Punishing: Gray Raven*) crawls at 1–2 MiB/s on NTFS.
  - **Fix:** Configure `STEAM_DOWNLOAD_STAGING=/mnt/steam-staging` on an **ext4** volume with `>= 120 GiB` free (see Page 2 & [docs/pgr-slow-update-ntfs.md](../pgr-slow-update-ntfs.md)).
- **Symptom 2 (`SizeOnDisk=0` or `selected depot language is not licensed`):**
  - **Cause:** A region-locked F2P game (e.g. AppID `4125930`) only grants the language depot for your Steam account's region package, OR SteamCMD fell back to `anonymous`.
  - **Fix:** Re-cache your Steam login as `NAS_RUN_AS_USER` (`steamcmd +login <user> +quit`), verify `STEAM_USER=auto` in `.env`, and select `--language auto` (or the language licensed by your account).

---

### H. Windows junctions missing after a power failure during a Linux master mount

- **Symptom:** Cockpit **Clone Changes** shows a yellow **`recovery pending`** badge on Windows Redirects, or redirected folders appear as broken Linux symlinks in Windows.
- **Cause:** Power was lost while `lv_game_master` was mounted read-write on Linux and junctions were temporarily stashed in `.nas_winlinks/`.
- **Fix:** `nas_updater` automatically checks `/var/lib/nas-game-updater/win_links_swapped.json` before starting `tiny10` or refreshing clones, and you can also trigger recovery manually anytime:
  ```bash
  sudo ./win_redirects.py recover
  ```

---

### I. AI Mode timeouts, RAM pressure, or unwanted AI classification

- **Symptom 1 (Decision shows `error` after timeout):**
  - Increase `llm_timeout_sec` in **Cockpit -> AI Decisions**, verify Ollama is healthy (`./ai_advisor.py test`), and click **Re-evaluate** on the failed decision (or run `sudo ./ai_advisor.py reevaluate --id <id>`).
- **Symptom 2 (Want to undo an applied AI decision):**
  - Click **Revert** in **Cockpit -> AI Decisions** (or run `sudo ./ai_advisor.py revert --id <id>`). This restores any overwritten master files from `.nas_ai_backups/<id>/`, deletes AI-added rules, and blocks ON mode from re-applying that same rule.
- **Symptom 3 (Need to free RAM immediately):**
  - Run `./ai_advisor.py unload` (or switch AI Mode to `off`).

---

## 3. Complete File, Config, Lock & State Reference

| Path | Purpose |
| :--- | :--- |
| `<repo>/.env` | Primary local overrides (`NAS_RUN_AS_USER`, `STEAM_USER`, `NAS_VG`, `NAS_MASTER_LV`, `NAS_THINPOOL_LV`, `NAS_CLONES`, `NAS_VM_NAME`, `NAS_MOUNT_DIR`, `STEAM_DOWNLOAD_STAGING`, `NAS_AI_*`, etc.). Mode `0600`. |
| `/etc/default/nas-game-updater` | Managed split-schedule config (`VM_UPDATE_TIMES`, `STEAM_UPDATE_INTERVAL_MIN`, `HOYO_UPDATE_INTERVAL_MIN`, `AUTO_REFRESH_CLONES`). |
| `/etc/default/nas-clone-watcher` | Managed watcher timing config (`DISCONNECT_DELAY_SEC`, `POLL_INTERVAL_SEC`, `LOCK_RETRY_SEC`, `WATCH_CLONES`). |
| `/run/lock/nas-game-updater.lock` | Master exclusive `flock` serializing all game updates, installs, refreshes, merges, maintenance mounts, and VM starts. |
| `/run/lock/nas-game-updater.storage.lock` | Dedicated storage mutation lock for RAID/LVM/partition operations. |
| `/run/lock/nas-game-updater.progress.json` | Live active job progress & host network/disk throughput telemetry read by Cockpit. |
| `/run/lock/nas-game-updater.queue.json` | Persistent Cockpit batch install/uninstall queue. |
| `/tmp/fco_vm_status.log` | Live QEMU COM1 serial log from `tiny10`. |
| `<repo>/logs/` | Rotated timestamped logs (`vm-update-*.log`, `steam-update-*.log`, `hoyo-update-*.log`, `update-*.log`, `refresh-*.log`, `clone-scan-*.log`). |
| `<repo>/fco/*.log` | Per-run FC Online VM wrapper logs (`dd-mm-yy-HHMMSS.log`). |
| `/var/lib/nas-game-updater/` | `NAS_CLONE_STATE_DIR` root: `clone_whitelist.json`, `master_state.json`, `vendor_hashes.json`, `win_redirects.json`, `client_local_paths.txt`, `win_links_swapped.json`, `clones/*.json`, `maintenance/*.json`, `smart_health_cache.json`. |
| `/var/lib/nas-game-updater/ai_*` | AI Mode state: `ai_config.json`, `ai_decisions.json`, `ai_known_games.json`, `ai_reverted_guards.json`, `ai_cache/` (`ludusavi_index.sqlite`, `ludusavi_meta.json`, `merged_files/*.json`, `search_cache.json`, `folder_decisions.json`). |
| `<master>/.nas_winlinks/` | Temporary NTFS same-volume rename-stash used while Linux mounts `lv_game_master` RW. |
| `<master>/.nas_redirects.json` & `.nas_client_local_paths.txt` | Client-readable redirect manifests synced onto `lv_game_master` for Windows & Linux gaming PCs. |
| `<master>/.nas_defaults/<id>/` | Seed default config files copied to fresh Windows/Linux clients on first boot. |
| `<master>/.nas_ai_backups/<decision_id>/` | Automatic pre-overwrite backups enabling one-click AI decision rollback. |
| `/usr/share/cockpit/nas-game-updater/` | Installed system-wide Cockpit **NAS Game Updater** plugin. |
| `/usr/share/cockpit/incus-ui/` | Installed system-wide Cockpit **Incus** plugin. |

### Systemd Units Overview

| Unit | Type | Role |
| :--- | :--- | :--- |
| `nas-game-updater-vm.{timer,service}` | Scheduled | Daily Windows VM (`tiny10`) updates (default `04:00, 06:00, 08:00`, `Persistent=false`). |
| `nas-game-updater-steam.{timer,service}` | Scheduled | Periodic SteamLibrary updates (default every `10m`, refreshes clones if changed). |
| `nas-game-updater-hoyo.{timer,service}` | Scheduled | Periodic HoYoPlay Sophon updates & predownload extraction (default every `10m`). |
| `nas-clone-watcher.service` | Daemon | Watches iSCSI sessions; runs Smart Auto-Merge, AI triage, review holds, and post-disconnect clone refreshes. |
| `nas-game-updater-ai.{timer,service}` | Optional Scheduled | Nightly batch processor for deferred `pending_llm` AI decisions (default `03:15`). |
| `nas-game-updater-manual.service` | Transient (`systemd-run`) | Cockpit-triggered manual Force Update jobs. |
| `nas-game-manager-manual.service` | Transient (`systemd-run`) | Cockpit-triggered Steam/HoYo install, uninstall, modify, and queue jobs. |
| `nas-clone-refresh-manual.service` | Transient (`systemd-run`) | Cockpit-triggered Force Refresh jobs. |
| `nas-clone-changes-manual.service` | Transient (`systemd-run`) | Cockpit-triggered Clone Scan, Merge, and AI Analyze jobs. |

---

[← Page 7: Operations & AI Mode](07-clone-changes-ai-mode-and-operations.md) · [Home](../../README.md) · **Page 8: Troubleshooting & Recovery** · [Next: Guide for Updating README.md & Docs →](09-maintaining-readme-and-docs.md)
