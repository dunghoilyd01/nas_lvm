# Page 7 — Day-2 Operations: Clone Changes, Smart Auto-Merge, AI Mode & Maintenance

[← Page 6: Client PC Setup](06-client-pc-setup-windows-and-linux.md) · [Home](../../README.md) · **Page 7: Operations & AI Mode** · [Next: Troubleshooting & Recovery →](08-troubleshooting-and-recovery.md)

---

Once your NAS, schedules, watcher, VM, and client PCs are running, this chapter covers day-to-day operations and the advanced automation systems built into `nas_updater`:

1. **Clone Serving, Manual Refresh & Managing Clones** (`clone_serving.py`, `refresh_clones.py`).
2. **Host Maintenance Mounts** (`maintenance_mount.py`).
3. **Clone Change Review & Smart Multi-Clone Auto-Merge** (`merge_clone_changes.py`).
4. **AI Mode — Autonomous Folder Classification, Local LLM & Rollback** (`ai_advisor.py`).
5. **Storage & SMART Disk Health Monitoring** (`storage_manager.py`).

---

## 1. Clone Serving & Manual Refreshing

```bash
# Inspect master quiescence + all clones (IDLE/ACTIVE, targets, sessions)
sudo ./clone_serving.py status --include-master
sudo ./clone_serving.py status --json

# Refresh all idle clones (safely skips ACTIVE and held clones)
sudo ./refresh_clones.py
sudo ./refresh_clones.py --dry-run

# Refresh one specific clone
sudo ./refresh_clones.py --clones lv_game_pc1

# Force-disconnect a connected client, refresh immediately, and re-serve
sudo ./refresh_clones.py --clones lv_game_pc1 --force --disconnect-clients

# Clear an active review hold, disconnect if needed, and discard client changes
sudo ./refresh_clones.py --clones lv_game_pc1 --discard
```

In **Cockpit -> Clones & Serving**, you can also:
- Toggle **Expose `game_master` via iSCSI** ON/OFF (preserves LIO metadata in backup).
- Click **+ Add Clone** to provision a new thin snapshot + LIO target, remove an unused clone, or click **Edit IQN** to rename a target IQN.

---

## 2. Host Maintenance Mounts (`maintenance_mount.py`)

When you need to browse, repair, copy, or inspect files directly on Linux from `lv_game_master` or one specific thin clone without risking concurrent access:

```bash
# Mount master read-write at /mnt/game_master (requires tiny10 STOPPED)
sudo ./maintenance_mount.py mount --target master

# Mount a single clone at /mnt/game_pc1 (requires no connected client session)
sudo ./maintenance_mount.py mount --target lv_game_pc1

# Check maintenance mount status
sudo ./maintenance_mount.py status

# Unmount cleanly, detach kpartx maps, and restore exact iSCSI export metadata
sudo ./maintenance_mount.py unmount --target lv_game_pc1

# If a shell/process is holding the mountpoint busy, pass --force
sudo ./maintenance_mount.py unmount --target lv_game_pc1 --force
```

In Cockpit, use the **Maintenance mount on host** toggle on the Master card or each row of the **iSCSI Thin Clones** table. While a maintenance mount is ON:
- Idle LIO/`tgt` exports for that LV are detached and saved to `NAS_MAINTENANCE_STATE_DIR` (`/var/lib/nas-game-updater/maintenance`).
- Scheduled updates, clone refreshes, scans, and `tiny10` starts refuse/defer safely until switched OFF.

---

## 3. Clone Change Review & Smart Multi-Clone Auto-Merge (`merge_clone_changes.py`)

Some games download assets **inside the game client** (for example, *Wuthering Waves* or *Punishing: Gray Raven* voice packs, option packs, or small in-game hotfixes). Without merging, those downloads would vanish the next time the PC's thin clone refreshes!

### 3.1 Manual Whole-Clone Scan & Cherry-Pick

```bash
# Enable review protection so disconnecting holds the clone for 30 min (CLONE_CHANGE_HOLD_MIN)
sudo ./merge_clone_changes.py set-protection --clone lv_game_pc1 --enabled true

# Read-only whole-clone scan (skips system folders; stops at 50,000 files; stoppable in Cockpit)
sudo ./merge_clone_changes.py scan --clone lv_game_pc1

# Inspect clone state, protection, auto-merge, hold countdown, and summary
sudo ./merge_clone_changes.py state --clone lv_game_pc1

# Merge explicitly selected files or subtrees back into lv_game_master
sudo ./merge_clone_changes.py merge --clone lv_game_pc1 \
  --path 'SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/Resources'

# Release hold so the watcher refreshes the clone on its next poll
sudo ./merge_clone_changes.py clear-hold --clone lv_game_pc1
```

In **Cockpit -> Clone Changes**, the diff tree starts collapsed by folder with clear badges (`mergeable`, `overwrite`, `blocked`) and supports multi-select **Merge Selected Files**, **Select All Mergeable**, **Stop Scan**, and **Discard Changes & Refresh**.

### 3.2 Smart Multi-Clone Auto-Merge

Enable per-clone auto-merge to automatically scan whitelisted paths right after a client disconnects and copy clean game assets back into `lv_game_master`:

```bash
sudo ./merge_clone_changes.py set-auto-merge --clone lv_game_pc1 --enabled true
```

How **Smart Multi-Clone Auto-Merge** works under the hood:
- **Whitelist-only (`<state_dir>/clone_whitelist.json`):** Seeded with Kuro *Wuthering Waves* (`Client/Saved/Resources`, `Client/Content`), *Punishing: Gray Raven* (`PGR_Data`), and `hoyo`. Editable in Cockpit. Never falls back to whole-disk scanning if no whitelist entry exists.
- **First-Winner Multi-Clone Safety (`master_gen` & Scope Watermarks):** Tracks a monotonic master generation (`master_state.json`). If PC1 and PC2 both update the same game concurrently, the first clean clone to disconnect merges and increments `master_gen`. When PC2 disconnects later, core overwrites from its older base generation are skipped so it cannot roll back PC1's update — **while disjoint additive packs** (e.g. PC1 downloaded `Lang_ja` and PC2 downloaded `Lang_ko` or a different `Option_Pack_*` / HoYo audio pack) **are BOTH preserved!**
- **Automatic Clean-Sibling Refresh:** Right after PC1 merges new assets into master, `watch_clones.py` automatically refreshes any other `IDLE`, unheld, provably clean clone (`pc2`, `pc3`) so they inherit the new assets immediately.
- **Incomplete Download & Binary Consistency Guards:** Skips games with active `.part`/`.tmp`/`.downloading` artifacts or modified executables whose asset set could be out of sync with blocked `.exe`/`.dll` binaries.
- **Automatic Ephemeral Exclusion:** Automatically prunes `logs/`, `crashes/`, `webcache/`, `shadercache/`, `pso/`, `config/`, `savegames/`, `.nas_winlinks*`, `*.log`, `*.dmp`, `*.upipelinecache`, `gameusersettings.ini`, etc.
- **Strict Security Policy (Always Enforced, Even Inside Whitelist):**
  - Blocks all executables and scripts (`.exe`, `.dll`, `.sys`, `.msi`, `.bat`, `.ps1`, `.vbs`, `.js`, `.py`, `.sh`, `.lnk`, `.reg`, etc.) **AND** checks magic-byte headers (MZ/PE, ELF, Mach-O, shebang) so renamed binaries can never slip through.
  - Blocks symlinks, NTFS Alternate Data Streams (`:`), `..` traversal, reserved Windows filenames, and system folders.
  - Copies via temp file + SHA-256 verification + `fsync` + atomic `os.replace`, and **never deletes** files on `lv_game_master`.
  - Non-whitelisted existing master files are add-only unless their path matches a trusted digest in `<state_dir>/vendor_hashes.json`.
  - If auto-merge fails or hits a busy lock, the watcher retries/holds instead of discarding client changes.

---

## 4. AI Mode — Autonomous Folder Classification & Local LLM (`ai_advisor.py`)

When you install a brand-new game, you normally have to figure out manually:
- Which subfolder holds **shared downloadable assets/voice packs** (should be whitelisted for auto-merge)?
- Which subfolder holds **per-PC configs or GPU shader caches** (should be redirected to `C:\GameData` / local SSD)?
- Which subfolder is just **ephemeral logs/crashdumps/telemetry** (should be ignored)?

**AI Mode** automates that triage using a Python-stdlib-only 2-pass engine designed to fit on a **4-core / 8 GB RAM NAS**.

### 4.1 The 3 AI Modes

| Mode | Behavior |
| :--- | :--- |
| **`off`** *(default)* | Completely disabled. Zero network requests, zero model loads, zero disk changes. |
| **`advisory`** | Runs full 2-pass classification and logs every decision to `ai_decisions.json` (visible in Cockpit **AI Decisions** tab) with **ZERO changes** to disks, whitelists, or redirects. Ideal for trying AI Mode safely first! |
| **`on`** | Same pipeline, plus automatically applies **high-confidence (`>= 0.85`)**, policy-verified decisions to `clone_whitelist.json`, `win_redirects.json` / `.nas_client_local_paths.txt`, and eligible non-executable assets on `lv_game_master` (always backing up any overwritten file into `.nas_ai_backups/<decision_id>/` first!). Always fails closed on executables, unsafe paths, low confidence, or offline APIs. |

### 4.2 How the 2-Pass Scanning Pipeline Works

1. **Pass 1 — Deterministic Fast-Path (`< 1 ms`, zero LLM / zero network):**
   - Checks the **Ludusavi PCGamingWiki manifest** (`ludusavi_index.sqlite` + `ludusavi_meta.json`), existing redirect rules, and deterministic rule tables (known shader cache folder names/extensions, crash/telemetry/log folders, executable safety blocks).
   - Resolves obvious cases immediately without waking Ollama or touching SearXNG!
2. **Pass 2 — Grounded Local LLM (only for remaining unknown folders):**
   - Checks the persistent **folder decision cache** (`folder_decisions.json`) first (`Cached` badge in Cockpit).
   - Queries optional self-hosted **SearXNG** (`http://127.0.0.1:8080`) for web grounding (cached 7 days in `search_cache.json`).
   - Sends a compact reason-first structured JSON prompt to **Ollama** (default starter model: **`qwen3.5:2b`**, `num_ctx=2048`, `num_thread=3`, `num_batch=128`, `num_predict=256`, `keep_alive=5m`, `disable_thinking=True`) or any OpenAI-compatible endpoint.
   - Classifies each folder into one of 5 categories:
     - `shared_game_asset` -> `merge_and_whitelist` or `merge_once`
     - `shader_cache` -> `add_win_redirect`
     - `user_config` -> `add_win_redirect`
     - `ephemeral_junk` -> `ignore`
     - `suspicious_review` -> `manual_review` (never auto-applied)

### 4.3 Installing Ollama (& Optional SearXNG) on the NAS

```bash
# Install Ollama locally on the NAS (binds to 127.0.0.1:11434 by default)
curl -fsSL https://ollama.com/install.sh | sh
sudo systemctl enable --now ollama

# Pull the starter model via CLI — OR pull directly from Cockpit -> AI Decisions tab!
./ai_advisor.py pull-model --model qwen3.5:2b

# Sync the Ludusavi PCGamingWiki manifest once
sudo ./ai_advisor.py sync-ludusavi

# Test Ollama + SearXNG + Ludusavi connectivity
./ai_advisor.py test

# Start in safe ADVISORY mode first
sudo ./ai_advisor.py set-mode --mode advisory --model qwen3.5:2b
```

*(Optional: If you self-host SearXNG with `json` format enabled in `settings.yml` at `http://127.0.0.1:8080`, set `NAS_AI_SEARXNG_URL` or configure it in Cockpit **AI Decisions** -> Knowledge Grounding. AI Mode works fine even if SearXNG is disabled.)*

### 4.4 Disconnect Auto-Triage, 30-Minute VM Pre-Start Guard & Nightly Batch

- **Automatic Disconnect Triage:** When AI Mode is `advisory` or `on`, `watch_clones.py` automatically runs AI triage as soon as a clone disconnects (after the debounce delay). In advisory/auto-merge flows, advisory triage runs in a **detached background worker** after releasing `/run/lock/nas-game-updater.lock` so clone refreshes and game updates are never blocked waiting for LLM inference!
- **30-Minute VM Pre-Start Guard (`vm_schedule_guard_minutes=30`):** To protect RAM and CPU on 8 GB NAS hosts before `tiny10` boots, AI triage automatically skips LLM work when a scheduled `nas-game-updater-vm.timer` run is within 30 minutes, AND `unload_llm_before_vm_start()` explicitly unloads Ollama from RAM right before `tiny10` starts.
- **Nightly Batch Timer (`nas-game-updater-ai.timer`):** If you enable `defer_llm_to_schedule`, Pass 1 runs immediately while unknown folders queue as `pending_llm` and are processed in one warm LLM batch overnight (default `03:15`) and unloaded immediately after (`unload_after_batch=True`):
  ```bash
  sudo ./ai_advisor.py schedule --action install --times 03:15
  # Or process pending decisions immediately:
  sudo ./ai_advisor.py process-pending
  ```

### 4.5 Reviewing, Re-Evaluating & Reverting AI Decisions

Every decision is logged in `/var/lib/nas-game-updater/ai_decisions.json` and manageable from **Cockpit -> AI Decisions** or CLI:

```bash
# View recent decisions
./ai_advisor.py decisions --limit 30

# Re-evaluate a failed/timed-out decision in place (e.g. after fixing Ollama)
sudo ./ai_advisor.py reevaluate --id <decision_id>

# Revert an applied AI decision completely!
# Removes AI-added whitelist/redirect rules, deletes newly added master files,
# restores overwritten master files from .nas_ai_backups/<id>/, and adds a
# revert-suppression guard so ON mode never re-applies that decision automatically.
sudo ./ai_advisor.py revert --id <decision_id>
```

---

## 5. Storage Health, RAID & Live Disk Monitoring

In **Cockpit -> Storage & Disks**:
- **RAID Array Health:** Monitors `mdadm` MD RAID and LVM RAID arrays for degraded disks, sync/rebuild progress, and mismatches.
- **Predictive Disk Health (SMART / NVMe):** Queries `smartctl` (cached for 30 minutes in `/var/lib/nas-game-updater/smart_health_cache.json`) to surface temperature, wear/spare percentages, reallocated/pending sectors, and SMART health warnings early.
- **Live Disk Activity:** Shows real-time read/write throughput and IOPS per physical backing disk and per served PC clone, including average block-layer latency, queue depth, and rolling 1m/5m averages.
- **Per-Client Telemetry & Shared Cache:** Dashboard and Clones tabs show each clone's read/write/IOPS/latency plus shared LVM `dm-cache` / OpenZFS ARC/L2ARC hit and miss rates. Cache hit/miss is shared by the pool and is not attributed to an individual PC. The dashboard also shows L2ARC hit rate and SSD status alongside L1 ARC. Deterministic, advisory-only suggestions flag sustained latency/cache issues without changing storage settings.
- **LVM SSD/NVMe Cache (`dm-cache` / `dm-writecache`):** Attach or detach an SSD cache volume onto `thinpool_game` or RAID LVs to accelerate multi-PC reads without migrating data.
- **NAS Setup Mode:** Whenever you add/replace disks or reshape RAID/LVM arrays later, enter **Setup Mode** to cleanly pause timers and release game volumes, perform storage changes safely, then exit Setup Mode to restore all schedules automatically.

---

[← Page 6: Client PC Setup](06-client-pc-setup-windows-and-linux.md) · [Home](../../README.md) · **Page 7: Operations & AI Mode** · [Next: Troubleshooting & Recovery →](08-troubleshooting-and-recovery.md)
