# Page 1 — Architecture, Hardware & Disk Planning

[Home](../../README.md) · **Page 1: Architecture & Planning** · [Next: Linux NAS OS, Storage & iSCSI →](02-linux-nas-os-and-storage-setup.md)

---

This guide walks you through designing, building, and operating a **shared multi-PC gaming NAS** powered by `nas_updater`. By the end of the handbook you will have a single Linux NAS that:

- Stores **one master copy** of your PC games (`SteamLibrary/`, `hoyo/`, Windows-only games like FC Online) on a single NTFS LVM thin volume (`vg_raid0/lv_game_master`).
- Serves **instant, isolated Copy-on-Write thin clones** (`lv_game_pc1`, `lv_game_pc2`, `lv_game_pc3`, …) to every gaming PC over iSCSI — so multiple PCs can play the exact same games simultaneously at LAN speed without corrupting each other or multiplying disk usage.
- Updates games **automatically in the background** on the Linux host (SteamCMD + HoYoPlay Sophon) and inside an automated Windows VM (`tiny10` via Incus) for Windows-only launchers.
- Refreshes each PC's thin clone automatically **5 seconds after it disconnects** so it starts fresh from the updated master on its next boot.
- Keeps per-PC configs & GPU shader caches on each client's local SSD (`C:\GameData` on Windows, `~/.local/share/nas-game-data` on Linux) — even on dual-boot Windows/Linux PCs.
- Safely captures client-side downloads (like Wuthering Waves / PGR voice packs or in-game hotfixes) back into the master via **Smart Multi-Clone Auto-Merge** and an optional **local AI Advisor** (`ai_advisor.py`).
- Provides a **Cockpit WebUI** (`NAS Game Updater`) plus a standalone **Incus** Cockpit plugin so you can manage storage, RAID, disks, VMs, games, clones, and schedules from a browser.

---

## 1. How the System Works End-to-End

```mermaid
flowchart TB
    subgraph NAS["Linux NAS Host (Ubuntu / Debian)"]
        RAID["Physical Disks -> MD RAID or LVM RAID + Optional SSD/NVMe Cache"]
        TP["LVM Thin Pool (vg_raid0/thinpool_game)"]
        MASTER["Master Thin LV (vg_raid0/lv_game_master)\nGPT + NTFS: SteamLibrary/, hoyo/, AnimeGames/, Windows games"]
        STAGE["Optional ext4 Steam Staging LV (/mnt/steam-staging)\nFast case-sensitive temp dir for SteamCMD"]

        subgraph Clones["Per-PC Copy-on-Write Thin Snapshots"]
            C1["lv_game_pc1"]
            C2["lv_game_pc2"]
            C3["lv_game_pc3"]
        end

        subgraph Updaters["Serialized Updaters (/run/lock/nas-game-updater.lock)"]
            U1["Phase 1: Host Linux Mount (ntfs3)\nHoYoPlay Sophon + AGL + SteamCMD"]
            U2["Phase 2: Incus Windows VM (tiny10)\nCOM1 serial log -> /tmp/fco_vm_status.log"]
            U3["Phase 3: Refresh Idle Clones\n(refresh_clones.py)"]
        end

        WATCH["Disconnect Watcher (nas-clone-watcher.service)\nAuto-Merge / AI Triage / Review Hold / Refresh"]
        LIO["LIO iSCSI Target (targetcli-fb) or tgt"]
        COCKPIT["Cockpit WebUI (9 Tabs + Incus Plugin)"]
    end

    RAID --> TP
    TP --> MASTER
    MASTER -. "Instant CoW Snapshots" .-> C1 & C2 & C3
    U1 <--> MASTER
    U1 -. "transient downloads" .-> STAGE
    U2 <--> MASTER
    U3 -. "recreate idle snapshots" .-> C1 & C2 & C3
    C1 & C2 & C3 --> LIO
    WATCH --> LIO
    WATCH -. "auto-merge / triage / refresh" .-> MASTER
    COCKPIT --> NAS

    LIO -- "iSCSI LUN 0 (E: or /media/nas_games)" --> PC1["Gaming PC 1 (Windows / Linux / Dual-Boot)\nLocal SSD: C:\\GameData or ~/.local/share/nas-game-data"]
    LIO -- "iSCSI LUN 0" --> PC2["Gaming PC 2"]
    LIO -- "iSCSI LUN 0" --> PC3["Gaming PC 3"]
```

### The Golden Rule: Strict Serialization on `lv_game_master`

NTFS is **not** a cluster filesystem. If two kernels (for example, Linux `ntfs3` on the NAS and Windows inside `tiny10`, or an iSCSI initiator connected to `game_master`) mount the same raw NTFS block device read-write at the same time, **the filesystem will be corrupted immediately**.

`nas_updater` prevents concurrent access through five layered safety mechanisms:

1. **Shared Exclusive Lock (`/run/lock/nas-game-updater.lock`)** — Every updater (`update_all_games.py`), interactive manager (`manage_games.py`), clone refresher (`refresh_clones.py`), maintenance mount (`maintenance_mount.py`), disconnect watcher action (`watch_clones.py`), and Cockpit action coordinates on this single `flock` lock.
2. **Master Quiescence Verification (`clone_serving.py`)** — Before Linux mounts `lv_game_master` or starts `tiny10`, it checks that `tiny10` is `STOPPED`, `lv_game_master` is unmounted, has no `kpartx`/loop/DM holders, has no active iSCSI sessions, and is not maintenance-mounted.
3. **Automatic Idle iSCSI Quiesce (`MasterIscsiQuiesce`)** — If `lv_game_master` is exposed via LIO for admin access with no active sessions, updaters temporarily detach that idle LUN (saving exact WWN/ACL/LUN metadata) and restore it on exit.
4. **Thin Pool Headroom Guard (95% Abort)** — Before any mount, update, or snapshot recreation, `nas_common.py` checks `thinpool_game` `Data%` and `Meta%`. If either is `>= 95%`, operations abort cleanly before the pool can fill and freeze I/O.
5. **Windows Junction Rename-Stash (`win_redirects.py`)** — Whenever Linux mounts `lv_game_master` read-write, Windows NTFS junctions (`mklink /J`) are moved aside via same-volume `os.rename()` into `.nas_winlinks/` (preserving the raw NTFS reparse point bit-for-bit), temporarily replaced by Linux symlinks, and restored atomically on unmount.

---

## 2. Core Modules at a Glance

| Module / Script | Role |
| :--- | :--- |
| `nas_common.py` | Shared locking, logging, progress + live network/disk I/O monitoring, `.env` resolution, thin-pool checks, schedule normalization. |
| `clone_serving.py` | Auto-discovers LIO (`targetcli-fb`) and `tgt` (`tgtadm`) targets; reports `IDLE` / `ACTIVE` sessions; quiesces/restores LUNs preserving WWNs & ACLs. |
| `refresh_clones.py` | Recreates idle thin snapshots (`lvremove -y` + `lvcreate --snapshot --setactivationskip n`) while safely skipping `ACTIVE` or held clones. |
| `watch_clones.py` | Systemd daemon (`nas-clone-watcher.service`) watching iSCSI sessions; runs Smart Auto-Merge, AI triage, review holds, and post-disconnect refreshes. |
| `update_all_games.py` | Serialized multi-phase updater: Phase 1 (HoYoPlay + AGL headless bridge + Steam on Linux `ntfs3`), Phase 2 (`tiny10` Windows VM via `fco/update-fco.sh`), Phase 3 (refresh idle clones). |
| `manage_games.py` | Interactive TUI + CLI + install queue processor for installing/uninstalling/modifying Steam, HoYoPlay, and AGL games safely on `lv_game_master`. |
| `agl_nas/` | Headless Anime Games Launcher runtime bridge: pinned Rust runner (`setup_backend.sh`), Python engine/CLI (`agl_nas_updater.py`), registry catalog, and tests. |
| `maintenance_mount.py` | Persistent host read-write maintenance mounts for `master` or one clone (detaches idle iSCSI export on ON, restores on OFF). |
| `merge_clone_changes.py` | Read-only clone change scanner, cherry-pick merger, Smart Multi-Clone Auto-Merge (`master_gen` watermarks), and review hold state manager. |
| `win_redirects.py` | Manages per-PC local config & shader-cache redirects (`mklink /J` <-> Linux symlink swapper) and generates Windows setup/client PowerShell scripts. |
| `ai_advisor.py` | Optional 3-mode (`off`/`advisory`/`on`) local AI engine using 2-pass scanning (rules + Ludusavi manifest -> SearXNG + Ollama LLM), 30-min VM pre-start guard, and full decision rollback. |
| `storage_manager.py` | Disk/partition/MD RAID/LVM RAID/thin-pool/LVM cache/ext4 staging/SMART health management backend for Cockpit. |
| `cockpit/` | **NAS Game Updater** Cockpit WebUI plugin (`nas_cockpit_api.py`), including the AGL game library tab. |
| `cockpit-incus/` | Standalone **Incus** Cockpit WebUI plugin (`incus_cockpit_api.py`). |
| `client/` | Ready-to-deploy Windows PowerShell scripts and Linux OpenRC/mount scripts for client gaming PCs. |
| `fco/` | Host wrapper (`update-fco.sh`) and Windows VM updater (`fco_update.py`) for Garena FC Online — also the reference implementation for custom VM updaters. |

---

## 3. Hardware & Network Planning

### Minimum vs. Recommended NAS Hardware

| Component | Minimum (Linux + VM Updates) | Recommended (Multi-PC + Optional AI Mode) |
| :--- | :--- | :--- |
| **CPU** | 2 cores / 4 threads with VT-x / AMD-V (KVM required for `tiny10`) | 4+ cores / 8 threads with KVM (`ai_advisor.py` defaults to `num_thread=3` for 4-core boxes) |
| **RAM** | 8 GB total (leaves ~2.5–3 GB for `tiny10` VM) | 16 GB+ (comfortably fits Linux page cache + `tiny10` + Ollama `qwen3.5:2b` ~2.1 GB) |
| **OS Disk** | Dedicated 64 GB+ SSD for Ubuntu/Debian + Incus root disk for `tiny10` | Dedicated 256 GB+ NVMe/SSD (separate from game data drives) |
| **Game Array** | 1+ large HDD/SSD (2 TB+) dedicated to `vg_raid0` | 2–4× HDDs/SSDs in MD RAID or LVM RAID (RAID0/1/5/6/10) |
| **Cache / Staging SSD** | Optional, but strongly recommended if game array is HDD | 250 GB–1 TB SSD/NVMe split between **LVM cache** (`dm-cache`) and **ext4 Steam Staging** (`120 GB+`) |
| **Network** | 1 Gbps Ethernet (wired; ~115 MB/s shared across PCs) | 2.5 Gbps or 10 Gbps Ethernet on NAS + switch (great for 2–3 PCs loading games simultaneously) |

> **Why keep the OS disk separate from game disks?**
> `storage_manager.py` deliberately protects the OS/root/boot/swap disk from destructive partitioning or RAID creation. Keeping the OS on its own small SSD makes wiping, rebuilding, or expanding your game storage array completely safe.

### RAM Budget & Host Tuning for 8 GB NAS Hosts

If your NAS has 8 GB RAM and you plan to enable **AI Mode** (`qwen3.5:2b` ≈ 2.1 GB RAM) alongside `tiny10` (≈ 2.6–3.3 GB QEMU host RSS):
- `ai_advisor.py` is specifically tuned for 4-core / 8 GB NAS hardware: `num_ctx=2048`, `num_thread=3`, `keep_alive=5m`, `skip_when_vm_running=True`, `unload_after_batch=True`, a **30-minute VM pre-start guard** (`vm_schedule_guard_minutes=30`), SQLite-backed Ludusavi lookup (`ludusavi_index.sqlite`), and externalized per-decision merge rollback manifests.
- Right before `tiny10` starts (whether manually in Cockpit, via `fco/update-fco.sh`, or during scheduled `nas-game-updater-vm.timer`), `nas_updater` queries Ollama's `/api/ps`, unloads **all** resident local models (`keep_alive: 0`), and waits until Ollama releases RAM before QEMU allocates memory.
- Generated systemd units (`install_watcher.sh`, `install_schedule.sh`, `ai_advisor.py`) apply cgroup `MemoryHigh=` / `MemoryMax=` / `MemorySwapMax=` limits, `MALLOC_ARENA_MAX=2`, and I/O nice priorities so updaters never starve live iSCSI gaming or OOM-kill `tiny10`.
- **Recommended Linux host tuning for 8 GB hosts:**
  - Enable compressed RAM swap (`sudo apt install -y zram-tools` or `systemd-zram-generator`, 2–4 GiB zram) so idle daemons and kernel caches compress cleanly during `tiny10` runs.
  - Add `/etc/sysctl.d/99-nas-updater-memory.conf` to reclaim `ntfs3` inode/dentry slab quickly after scanning 1M+ game files and cap dirty writeback spikes:
    ```ini
    vm.vfs_cache_pressure = 150
    vm.dirty_background_bytes = 67108864
    vm.dirty_bytes = 268435456
    ```
    Apply with `sudo sysctl --system`.
  - Optionally set `HOYO_THREADS=4` (and `DOTNET_gcServer=0` + `DOTNET_GCHeapHardLimit=0x18000000` if using the `.NET` Sophon backend) in `.env` to cap Sophon peak RAM.

---

## 4. Storage Layout Planning

### Recommended LVM & Partition Layout

```text
Physical Data Disks (e.g., /dev/sdb, /dev/sdc, /dev/sdd)
 └─ MD RAID (/dev/md0) or LVM RAID PVs
     └─ Volume Group: vg_raid0  (NAS_VG)
         ├─ Thin Pool: thinpool_game  (NAS_THINPOOL_LV)  [85–90% of VG, metadata >= 1 GiB]
         │   ├─ Master LV:  lv_game_master  (virtual size e.g. 2T–4T, GPT + NTFS)
         │   │    ├─ SteamLibrary/
         │   │    ├─ hoyo/
         │   │    ├─ AnimeGames/       (headless AGL games directly by game name; runtime cache under .agl/)
         │   │    └─ (Windows VM games, e.g. Garena FC Online + _garena_pdata/)
         │   ├─ Thin Clone: lv_game_pc1  (snapshot of lv_game_master) -> LIO target game-pc1
         │   ├─ Thin Clone: lv_game_pc2  (snapshot of lv_game_master) -> LIO target game-pc2
         │   └─ Thin Clone: lv_game_pc3  (snapshot of lv_game_master) -> LIO target game-pc3
         └─ Optional: LVM SSD Cache attached to thinpool_game (dm-cache / dm-writecache)

Fast SSD/NVMe Partition or Dedicated LV (outside NTFS!)
 └─ ext4 Filesystem mounted at /mnt/steam-staging  (STEAM_DOWNLOAD_STAGING, 120 GB+)
```

### Why Thin Provisioning Works So Well Here

- A thin snapshot (`lv_game_pc1`) takes **0 bytes** of extra disk space at creation time. It shares 100% of its blocks with `lv_game_master`.
- Only blocks **written** by PC1 during a gaming session allocate new Copy-on-Write extents in `thinpool_game`.
- Because `nas-clone-watcher.service` recreates `lv_game_pc1` 5 seconds after PC1 shuts down, those temporary dirty extents are returned to `thinpool_game` automatically.
- **Leave 10–15% headroom** in the thin pool (and keep `fstrim` enabled — it runs automatically after updates) so you never hit the 95% safety abort threshold.

### Why You Should Plan an `ext4` Steam Download Staging Volume

Games with huge flat directories (for example, *Punishing: Gray Raven* has 1,065,302 files in a single folder) suffer severe CPU stalls when SteamCMD stages downloads directly on Linux `ntfs3` (see the real benchmark in [docs/pgr-slow-update-ntfs.md](../pgr-slow-update-ntfs.md)).

Configuring `STEAM_DOWNLOAD_STAGING=/mnt/steam-staging` on an **ext4** partition or LV (at least 100–150 GB free, larger than your biggest single Steam game's `BytesToStage`) redirects only SteamCMD's transient `downloading/` and `temp/` folders onto ext4, then commits finished files cleanly into the NTFS `SteamLibrary` and removes the temporary symlinks on exit.

---

## 5. Default Names & Conventions Checklist

Write down the values you plan to use before installing. You can keep the defaults below or override any of them in `.env`:

| Setting (`.env` Key) | Default Value | Example Custom Value |
| :--- | :--- | :--- |
| Non-root NAS user (`NAS_RUN_AS_USER`) | auto-detected (`SUDO_USER` / repo owner) | `nasuser` |
| Steam account (`STEAM_USER`) | `auto` (reads cached SteamCMD login) | `auto` or `my_steam_login` |
| Volume Group (`NAS_VG`) | `vg_raid0` | `vg_games` |
| Thin Pool (`NAS_THINPOOL_LV`) | `thinpool_game` | `thinpool_game` |
| Master LV (`NAS_MASTER_LV`) | `lv_game_master` | `lv_game_master` |
| Thin Clones (`NAS_CLONES`) | `lv_game_pc1,lv_game_pc2,lv_game_pc3` | `lv_game_pc1,lv_game_pc2` |
| Master Host Mount (`NAS_MOUNT_DIR`) | `/mnt/game_master` | `/mnt/game_master` |
| HoYo Subfolder (`NAS_HOYO_SUBDIR`) | `hoyo` | `hoyo` |
| AGL Data Root (`NAS_AGL_SUBDIR`) | `AnimeGames` | `AnimeGames` |
| Steam Subfolder (`NAS_STEAM_SUBDIR`) | `SteamLibrary` | `SteamLibrary` |
| Windows Updater VM (`NAS_VM_NAME`) | `tiny10` | `tiny10` |
| Steam Staging (`STEAM_DOWNLOAD_STAGING`) | *(unset / disabled)* | `/mnt/steam-staging` |
| Clone/AI State Dir (`NAS_CLONE_STATE_DIR`) | `/var/lib/nas-game-updater` | `/var/lib/nas-game-updater` |
| Maintenance Mount Root (`NAS_MAINTENANCE_MOUNT_ROOT`) | `/mnt` | `/mnt` |
| Maintenance State Dir (`NAS_MAINTENANCE_STATE_DIR`) | `/var/lib/nas-game-updater/maintenance` | `/var/lib/nas-game-updater/maintenance` |
| Static NAS IP | *(your LAN IP)* | `192.168.1.200` |
| iSCSI Base IQN | *(your domain)* | `iqn.2026-01.lan.nas-host:game-pc1` |

---

[Home](../../README.md) · **Page 1: Architecture & Planning** · [Next: Linux NAS OS, Storage & iSCSI →](02-linux-nas-os-and-storage-setup.md)
