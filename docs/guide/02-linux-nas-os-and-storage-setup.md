# Page 2 — Linux NAS OS, Storage (RAID / LVM / Thin Pool) & iSCSI Setup

[← Page 1: Architecture & Planning](01-architecture-and-planning.md) · [Home](../../README.md) · **Page 2: OS, Storage & iSCSI** · [Next: Game Updaters, Schedules & Cockpit →](03-game-updaters-and-automation.md)

---

This chapter takes you from a fresh **Ubuntu Server 24.04 LTS** (or Debian 12/13) installation to a working LVM thin-provisioned game volume with iSCSI targets ready to serve client PCs.

You can build the storage and iSCSI layer in **two ways**:
- **Path A (Recommended for humans):** Install Cockpit + the `NAS Game Updater` plugin first, then use the **Storage & Disks** tab's guided **From-Scratch NAS Setup Checklist**, **Setup Mode**, and **Quick Setup New RAID LVM Storage** wizard.
- **Path B (Full CLI):** Run every `mdadm`, `lvm2`, `mkfs.ntfs`, and `targetcli` command directly over SSH.

Both paths produce the exact same Linux RAID/LVM/iSCSI stack.

---

## 1. Prepare the Linux Host

### 1.1 Static IP, Timezone & Non-Root User

1. Give the NAS a **static LAN IP** (via DHCP reservation on your router or Netplan on Ubuntu, e.g., `192.168.1.200`). Gaming PCs connect to this IP on TCP port `3260` (iSCSI).
2. Set the host timezone accurately — systemd timers (`nas-game-updater-vm.timer`, `nas-game-updater-ai.timer`) run in **local host time**:
   ```bash
   sudo timedatectl set-timezone Asia/Ho_Chi_Minh   # Replace with your timezone
   timedatectl
   ```
3. Ensure you have a normal non-root Linux user (for example `nasuser`) with `sudo` access. `nas_updater` runs privileged storage/mount steps as `root`, then automatically drops privileges to `NAS_RUN_AS_USER` when running `steamcmd`, HoYoPlay Sophon, and `incus`.

### 1.2 Install All Required System Packages

On **Ubuntu 24.04 LTS** (enable `multiverse` + `i386` architecture for `steamcmd`):

```bash
sudo dpkg --add-architecture i386
sudo add-apt-repository -y multiverse
sudo apt update

# Core NAS storage, thin provisioning, NTFS, RAID, SMART & iSCSI
sudo apt install -y \
  python3 git curl \
  lvm2 thin-provisioning-tools kpartx \
  ntfs-3g gdisk parted mdadm smartmontools \
  targetcli-fb python3-rtslib-fb \
  cockpit

# Optional — for OpenZFS storage backend:
sudo apt install -y zfsutils-linux

# SteamCMD (accept Valve EULA when prompted)
sudo apt install -y steamcmd
```

*(Tip: Run `sudo ./install.sh` with no parameters from the repository root to install the Cockpit WebUI and all required LVM + OpenZFS tools/scripts and finish setup in the browser, or pass a parameter such as `--packages`, `--cockpit`, `--timers`, `--watcher`, `--boot-persistence`, or `--all` to run only that bound action.)*

> **Note on `ntfs3` vs `ntfs-3g`:** Linux kernel 5.15+ includes the in-kernel `ntfs3` driver, which `nas_updater` uses automatically for fast read/write mounts (falling back to `ntfs-3g` if needed). Installing `ntfs-3g` still provides `mkfs.ntfs` and `ntfsfix`, which are required for formatting and repairing NTFS volumes.

> **Optional — Incus (required only if you will run the Windows updater VM `tiny10` or use the Cockpit-Incus plugin):**
> ```bash
> # Install Incus + canonical WebUI assets (see Page 4 for full Incus initialization)
> sudo apt install -y incus incus-ui-canonical qemu-system-x86 ovmf
> sudo usermod -aG incus-admin "$USER"
> # Log out and back in (or run `newgrp incus-admin`) so group membership takes effect
> ```

### 1.3 Clone the Repository & Create `.env`

Clone as your non-root user (not `root`) into e.g. `~/nas_updater`:

```bash
cd ~
git clone <your-repo-url> nas_updater
cd nas_updater

cp .env.example .env
chmod 600 .env
```

Edit `.env` with `nano .env` and set at minimum:

```ini
NAS_RUN_AS_USER=nasuser
STEAM_USER=auto
```

If you plan to use custom VG/LV names, a custom mount path, or ext4 Steam staging, you can set them in `.env` now — or let Cockpit's **Storage & Disks** tab write them to `.env` for you automatically.

---

## 2. Path A — Guided Storage & iSCSI Setup via Cockpit WebUI (Recommended)

If you prefer a visual wizard with live capacity planning, dry-run command previews, and OS-disk safety guards, install Cockpit first and build your disks from the browser:

### 2.1 Install and Open Cockpit

```bash
sudo systemctl enable --now cockpit.socket
sudo ./cockpit/install_cockpit.sh
# Optional: also install the standalone Incus sidebar plugin
sudo ./cockpit-incus/install_incus_cockpit.sh
```

1. Open `https://<NAS-IP>:9090` in your browser and sign in with your Linux account (`nasuser`).
2. Click **Turn on administrative access** in the top bar (required for all storage, iSCSI, update, and config mutations).
3. Click **NAS Game Updater** in the left sidebar, then open the **Storage & Disks** tab.

### 2.2 Follow the Built-In "From-Scratch NAS Setup Checklist"

At the top of **Storage & Disks**, the **From-Scratch NAS Setup Checklist** tracks each milestone automatically:

1. **Enter NAS Setup Mode (if re-configuring an existing NAS):**
   Click **Setup Mode...** -> enter Setup Mode. This cleanly pauses all `nas-game-updater-*.timer` units and `nas-clone-watcher.service`, and optionally unmounts non-system game mounts / releases arrays so disks can be reshaped without busy-device errors.
2. **Prepare Blank Disks (Physical Disks & Partitioning):**
   - Inspect your non-OS disks in the **Physical Disks & Partitioning** table. (Your OS/root/boot/swap disk is automatically protected.)
   - For a blank drive or SSD you want to split (for example, one NVMe split into an LVM Cache partition + an `ext4` Steam Staging partition), click **Partition & Format** or **Interactive Disk Partitioner** and pick a preset (Whole LVM, Split Cache + Staging, etc.).
   - Always review the generated command list in the dry-run preview before confirming.
3. **Create RAID + LVM Thin Pool + Master Volume:**
   - Option 1 (LVM RAID all-in-one): Click **Quick Setup New RAID LVM Storage** to build a VG (`vg_raid0`), RAID thin pool (`thinpool_game`), master GPT+NTFS volume (`lv_game_master` with `SteamLibrary/` and `hoyo/` pre-seeded), optional SSD/NVMe `dm-cache` or `dm-writecache`, and optional `ext4` Steam staging LV in one guided Space Planner modal.
   - Option 2 (Linux `mdadm` Software RAID): Use **Create RAID Array** under **Software RAID Arrays (`mdadm`)** first (supports RAID0/1/5/6/10 and nested RAID), then create the VG and thin pool on `/dev/md0`.
4. **Configure `ext4` Steam Download Staging:**
   Click **Setup ext4 Steam Staging...** to create/format/mount a dedicated `ext4` volume at `/mnt/steam-staging`, persist it to `/etc/fstab`, and save `STEAM_DOWNLOAD_STAGING=/mnt/steam-staging` into `.env`.
5. **Save `.env` Volume Paths:**
   Under **Mount Points & NAS Volume Paths (`.env`)**, verify `NAS_VG`, `NAS_THINPOOL_LV`, `NAS_MASTER_LV`, `NAS_MOUNT_DIR`, `STEAM_DOWNLOAD_STAGING`, `NAS_STEAM_SUBDIR`, `NAS_HOYO_SUBDIR`, and `NAS_VM_NAME`, then click **Save Paths to `.env`**.
6. **Provision Master iSCSI Target (Optional Admin Export) & Add PC Clones:**
   - Switch to the **Clones & Serving** tab.
   - Click **Setup Master iSCSI...** (optional — lets you toggle `Expose game_master via iSCSI` ON/OFF for one-time Windows administration, kept OFF during normal operation).
   - Click **+ Add Clone** for each gaming PC (`lv_game_pc1`, `lv_game_pc2`, `lv_game_pc3`). The modal creates the LVM thin snapshot (`--setactivationskip n`) or ZFS ZVOL clone, creates the LIO block backstore and iSCSI target IQN, sets ACLs (Static PC IQN or Demo LAN mode), saves LIO config, and automatically configures LIO + LVM/ZFS reboot auto-serve persistence. Once any clone exists, verify or toggle **Auto-serve clones on every reboot** directly on the **Clones & Serving** tab.
7. **Exit NAS Setup Mode:**
   Return to **Storage & Disks** and click **Exit Setup Mode & Restore Schedules...**.

Skip ahead to [Section 4 — Verify Storage & iSCSI](#4-verify-storage--iscsi-serving).

---

## 3. Path B — Manual CLI Storage & iSCSI Setup

Use this section if you prefer full terminal control over SSH. Adjust disk names (`/dev/sdb`, `/dev/sdc`) to match your actual blank drives (`lsblk -o NAME,SIZE,MODEL,MOUNTPOINT`).

> **Warning:** Double-check `lsblk` before running `wipefs` or `pvcreate`! Never run destructive disk commands on your OS disk.

### 3.1 Create Physical Volumes & Volume Group

**Example A — Single disk or LVM RAID0/RAID1/RAID5 across multiple disks:**

```bash
# Wipe old signatures on BLANK game disks (replace /dev/sdb /dev/sdc with yours)
sudo wipefs -a /dev/sdb /dev/sdc

# Create LVM Physical Volumes and Volume Group
sudo pvcreate /dev/sdb /dev/sdc
sudo vgcreate vg_raid0 /dev/sdb /dev/sdc
```

*(If you prefer `mdadm` software RAID underneath LVM, create `/dev/md0` with `sudo mdadm --create /dev/md0 --level=5 --raid-devices=3 /dev/sdb /dev/sdc /dev/sdd`, save it to `/etc/mdadm/mdadm.conf`, then run `sudo pvcreate /dev/md0 && sudo vgcreate vg_raid0 /dev/md0`.)*

### 3.2 Create the LVM Thin Pool & Master Volume

```bash
# Create thin pool (e.g. 90% of free VG space, 1 GiB metadata LV)
# For striped RAID0 across 2 disks add: -i 2 -I 64
sudo lvcreate --type thin-pool -n thinpool_game -l 90%FREE --poolmetadatasize 1G vg_raid0

# Create the virtual-sized master thin volume (e.g., 2 TiB)
sudo lvcreate -V 2T -T vg_raid0/thinpool_game -n lv_game_master
```

### 3.3 Partition & Format `lv_game_master` as GPT + NTFS

Windows iSCSI clients expect a partitioned disk (GPT with an NTFS partition). `nas_updater` supports GPT, MBR, or raw NTFS automatically via `kpartx`/`losetup`, and GPT is strongly recommended for disks `>= 2 TiB`.

```bash
# Create a single GPT partition using 100% of lv_game_master (Microsoft Basic Data GUID)
sudo sgdisk --zap-all /dev/vg_raid0/lv_game_master
sudo sgdisk -n 1:2048:0 -t 1:0700 -c 1:"Games" /dev/vg_raid0/lv_game_master

# Map partition, format NTFS quickly, create initial directories, then cleanly detach
sudo kpartx -avs /dev/vg_raid0/lv_game_master
sudo mkfs.ntfs -Q -L "Games" /dev/mapper/vg_raid0-lv_game_masterp1

sudo mkdir -p /mnt/game_master
sudo mount -t ntfs3 /dev/mapper/vg_raid0-lv_game_masterp1 /mnt/game_master
sudo mkdir -p /mnt/game_master/SteamLibrary /mnt/game_master/hoyo
sudo sync
sudo umount /mnt/game_master
sudo kpartx -dvs /dev/vg_raid0/lv_game_master
```

### 3.4 Create Per-PC Thin Clones (`lv_game_pc1..3`)

Crucial flag: `--setactivationskip n` (LVM thin snapshots default to activation-skip `k` on boot; setting `n` ensures clones activate automatically at boot so iSCSI targets always come online).

```bash
for pc in pc1 pc2 pc3; do
  sudo lvcreate --snapshot --setactivationskip n \
    --name "lv_game_${pc}" vg_raid0/lv_game_master
done

sudo lvs -o lv_name,vg_name,lv_attr,origin,pool_lv,data_percent,metadata_percent vg_raid0
```

### 3.5 Optional: Create `ext4` Steam Download Staging Volume

If you have a fast SSD/NVMe partition (e.g., `/dev/nvme0n1p3`) or spare VG space, dedicate `120 GiB+` formatted as **ext4** for `STEAM_DOWNLOAD_STAGING`:

```bash
# Example using a partition /dev/nvme0n1p3 (or create a thick LV on an SSD VG)
sudo mkfs.ext4 -L SteamStage /dev/nvme0n1p3
sudo mkdir -p /mnt/steam-staging

# Persist in /etc/fstab using UUID
UUID=$(sudo blkid -s UUID -o value /dev/nvme0n1p3)
echo "UUID=${UUID} /mnt/steam-staging ext4 defaults,noatime 0 2" | sudo tee -a /etc/fstab
sudo mount -a

# Make writable by your NAS_RUN_AS_USER
sudo chown -R nasuser:nasuser /mnt/steam-staging
```

Add `STEAM_DOWNLOAD_STAGING=/mnt/steam-staging` to `.env`.

### 3.6 Expose Thin Clones via LIO iSCSI (`targetcli-fb`)

Expose each clone as its own iSCSI target.

**Option 1 — Private Trusted LAN (Dynamic Demo ACLs, quick setup):**

```bash
sudo targetcli <<'EOF'
/backstores/block create name=game_pc1 dev=/dev/vg_raid0/lv_game_pc1
/backstores/block create name=game_pc2 dev=/dev/vg_raid0/lv_game_pc2
/backstores/block create name=game_pc3 dev=/dev/vg_raid0/lv_game_pc3

/iscsi create iqn.2026-01.lan.nas-host:game-pc1
/iscsi/iqn.2026-01.lan.nas-host:game-pc1/tpg1/luns create /backstores/block/game_pc1
/iscsi/iqn.2026-01.lan.nas-host:game-pc1/tpg1 set attribute authentication=0 generate_node_acls=1 demo_mode_write_protect=0 cache_dynamic_acls=0

/iscsi create iqn.2026-01.lan.nas-host:game-pc2
/iscsi/iqn.2026-01.lan.nas-host:game-pc2/tpg1/luns create /backstores/block/game_pc2
/iscsi/iqn.2026-01.lan.nas-host:game-pc2/tpg1 set attribute authentication=0 generate_node_acls=1 demo_mode_write_protect=0 cache_dynamic_acls=0

/iscsi create iqn.2026-01.lan.nas-host:game-pc3
/iscsi/iqn.2026-01.lan.nas-host:game-pc3/tpg1/luns create /backstores/block/game_pc3
/iscsi/iqn.2026-01.lan.nas-host:game-pc3/tpg1 set attribute authentication=0 generate_node_acls=1 demo_mode_write_protect=0 cache_dynamic_acls=0

saveconfig
exit
EOF

sudo systemctl enable --now rtslib-fb-targetctl.service
sudo ./clone_serving.py ensure-boot-persistence
```

`ensure-boot-persistence` installs the systemd boot-ordering drop-in (`10-nas-storage-order.conf`) so `rtslib-fb-targetctl.service` (or `target.service`) waits for LVM/mdadm/OpenZFS (`zfs-import.target`, `zfs-volumes.target`), network, and `udevadm settle`, clears any LVM `k` activation-skip flags, enables ZFS import/volume targets when using OpenZFS, and persists `saveconfig.json`.

**Option 2 — Recommended Multi-PC Safety (Static Initiator IQN ACLs):**

To guarantee two PCs can **never** accidentally connect to the same clone simultaneously, bind each target to its specific PC's initiator IQN (on Windows: open **iSCSI Initiator** -> **Configuration** -> **Initiator Name**; on Linux: `cat /etc/iscsi/initiatorname.iscsi`):

```bash
sudo targetcli <<'EOF'
/iscsi/iqn.2026-01.lan.nas-host:game-pc1/tpg1 set attribute generate_node_acls=0
/iscsi/iqn.2026-01.lan.nas-host:game-pc1/tpg1/acls create iqn.1991-05.com.microsoft:gaming-pc1
saveconfig
exit
EOF
```

`clone_serving.py` automatically detects and preserves both static ACLs (including MappedLUNs) and dynamic demo-mode targets across every clone refresh.

### 3.7 Firewall Port Check

If you run `ufw` on the NAS, allow iSCSI (`3260/tcp`) and Cockpit (`9090/tcp`) on your LAN subnet (replace `192.168.1.0/24` with your LAN):

```bash
sudo ufw allow from 192.168.1.0/24 to any port 3260 proto tcp comment 'iSCSI LAN'
sudo ufw allow from 192.168.1.0/24 to any port 9090 proto tcp comment 'Cockpit LAN'
```

---

## 4. Verify Storage & iSCSI Serving

Run these two read-only verification commands from your `nas_updater` directory:

```bash
# 1. Inspect master quiescence + all 3 iSCSI thin clones
sudo ./clone_serving.py status --include-master

# 2. Run full preflight dry-run (checks thin pool, VM state, mounts, lock, clones)
sudo ./update_all_games.py --dry-run
```

Expected healthy output:
- `lv_game_master`: **QUIESCENT** (unmounted, closed, VM `STOPPED` or `NOT_FOUND`/`NOT_INSTALLED` if you haven't created `tiny10` yet).
- `lv_game_pc1`, `lv_game_pc2`, `lv_game_pc3`: **IDLE** with their LIO target IQNs detected.
- `thinpool_game`: `Data%` and `Meta%` well below `95%`.

---

[← Page 1: Architecture & Planning](01-architecture-and-planning.md) · [Home](../../README.md) · **Page 2: OS, Storage & iSCSI** · [Next: Game Updaters, Schedules & Cockpit →](03-game-updaters-and-automation.md)
