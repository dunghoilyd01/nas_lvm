#!/usr/bin/env python3
"""Unit tests for storage_manager.py and unified .env path/clone configuration."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import nas_common as nc
import refresh_clones as rc_mod
import storage_manager as sm
import update_all_games as uag
import watch_clones as wc


def _cp(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


SAMPLE_LSBLK_JSON = json.dumps(
    {
        "blockdevices": [
            {
                "name": "/dev/sda",
                "kname": "sda",
                "type": "disk",
                "size": 250_000_000_000,
                "model": "OS SSD",
                "serial": "SER-OS",
                "tran": "sata",
                "rota": False,
                "rm": False,
                "ro": False,
                "fstype": None,
                "children": [
                    {
                        "name": "/dev/sda1",
                        "kname": "sda1",
                        "type": "part",
                        "size": 512_000_000,
                        "fstype": "vfat",
                        "mountpoints": ["/boot/efi"],
                    },
                    {
                        "name": "/dev/sda2",
                        "kname": "sda2",
                        "type": "part",
                        "size": 249_000_000_000,
                        "fstype": "ext4",
                        "mountpoints": ["/"],
                    },
                ],
            },
            {
                "name": "/dev/sdb",
                "kname": "sdb",
                "type": "disk",
                "size": 4_000_000_000_000,
                "model": "WD Black 4TB",
                "serial": "SER-HDD1",
                "tran": "sata",
                "rota": True,
                "rm": False,
                "ro": False,
                "fstype": None,
                "children": [],
            },
            {
                "name": "/dev/nvme0n1",
                "kname": "nvme0n1",
                "type": "disk",
                "size": 500_000_000_000,
                "model": "Samsung 990",
                "serial": "SER-NVME1",
                "tran": "nvme",
                "rota": False,
                "rm": False,
                "ro": False,
                "fstype": None,
                "children": [
                    {
                        "name": "/dev/nvme0n1p1",
                        "kname": "nvme0n1p1",
                        "type": "part",
                        "size": 250_000_000_000,
                        "fstype": "ext4",
                        "label": "SteamStage",
                        "mountpoints": [],
                    },
                    {
                        "name": "/dev/nvme0n1p2",
                        "kname": "nvme0n1p2",
                        "type": "part",
                        "size": 250_000_000_000,
                        "fstype": None,
                        "mountpoints": [],
                    },
                ],
            },
        ]
    }
)

SAMPLE_PVS_JSON = json.dumps(
    {
        "report": [
            {
                "pv": [
                    {
                        "pv_name": "/dev/sdc",
                        "vg_name": "vg_raid0",
                        "pv_size": "4000000000000",
                        "pv_free": "1000000000000",
                        "pv_used": "3000000000000",
                        "dev_size": "4000000000000",
                        "pv_attr": "a--",
                    },
                    {
                        "pv_name": "/dev/sdd",
                        "vg_name": "vg_raid0",
                        "pv_size": "4000000000000",
                        "pv_free": "1000000000000",
                        "pv_used": "3000000000000",
                        "dev_size": "4000000000000",
                        "pv_attr": "a--",
                    },
                    {
                        "pv_name": "/dev/sde",
                        "vg_name": "vg_raid0",
                        "pv_size": "4000000000000",
                        "pv_free": "1000000000000",
                        "pv_used": "3000000000000",
                        "dev_size": "4000000000000",
                        "pv_attr": "a--",
                    },
                ]
            }
        ]
    }
)

SAMPLE_VGS_JSON = json.dumps(
    {
        "report": [
            {
                "vg": [
                    {
                        "vg_name": "vg_raid0",
                        "vg_size": "12000000000000",
                        "vg_free": "3000000000000",
                        "pv_count": "3",
                        "lv_count": "5",
                        "snap_count": "3",
                        "vg_attr": "wz--n-",
                        "vg_extent_size": "4194304",
                    }
                ]
            }
        ]
    }
)

SAMPLE_LVS_JSON = json.dumps(
    {
        "report": [
            {
                "lv": [
                    {
                        "lv_name": "thinpool_game",
                        "vg_name": "vg_raid0",
                        "lv_size": "6000000000000",
                        "lv_attr": "twi-aotz--",
                        "segtype": "thin-pool",
                        "pool_lv": "",
                        "origin": "",
                        "data_percent": "42.50",
                        "metadata_percent": "18.00",
                    },
                    {
                        "lv_name": "[thinpool_game_tdata]",
                        "vg_name": "vg_raid0",
                        "lv_size": "6000000000000",
                        "lv_attr": "Cwi-aoC---",
                        "segtype": "cache",
                        "pool_lv": "[cache_thinpool_game_cvol]",
                        "origin": "[thinpool_game_tdata_corig]",
                        "cache_mode": "writethrough",
                        "cache_total_blocks": "1000",
                        "cache_used_blocks": "640",
                        "cache_dirty_blocks": "0",
                        "cache_read_hits": "900",
                        "cache_read_misses": "100",
                        "cache_write_hits": "200",
                        "cache_write_misses": "50",
                    },
                    {
                        "lv_name": "[thinpool_game_tdata_corig]",
                        "vg_name": "vg_raid0",
                        "lv_size": "6000000000000",
                        "lv_attr": "rwi-aor---",
                        "segtype": "raid5",
                        "stripes": "3",
                        "lv_health_status": "",
                        "copy_percent": "100.00",
                        "raid_sync_action": "idle",
                        "raid_mismatch_count": "0",
                    },
                    {
                        "lv_name": "lv_game_master",
                        "vg_name": "vg_raid0",
                        "lv_size": "2000000000000",
                        "lv_attr": "Vwi-a-tz--",
                        "segtype": "thin",
                        "pool_lv": "thinpool_game",
                        "origin": "",
                        "data_percent": "38.00",
                    },
                    {
                        "lv_name": "lv_steam_staging",
                        "vg_name": "vg_raid0",
                        "lv_size": "200000000000",
                        "lv_attr": "-wi-a-----",
                        "segtype": "linear",
                        "pool_lv": "",
                        "origin": "",
                    },
                ]
            }
        ]
    }
)


class TestStorageManager(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_upsert_env_file_and_unified_cli_defaults(self) -> None:
        env_file = self.tmp_path / ".env"
        env_file.write_text(
            "# Header comment\n"
            "NAS_RUN_AS_USER=nasuser\n"
            "# NAS_VG=vg_raid0\n"
            "# NAS_MOUNT_DIR=/mnt/game_master\n"
            "STEAM_DOWNLOAD_STAGING=/mnt/old-staging\n",
            encoding="utf-8",
        )
        os.chmod(env_file, 0o600)

        parsed = nc.upsert_env_file(
            env_file,
            {
                "NAS_VG": "vg_games",
                "NAS_MOUNT_DIR": "/mnt/custom_master",
                "NAS_CLONES": "lv_game_pc1,lv_game_pc2,lv_game_pc3,lv_game_pc4",
                "STEAM_DOWNLOAD_STAGING": "",
            },
        )
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o600)
        self.assertEqual(parsed["NAS_RUN_AS_USER"], "nasuser")
        self.assertEqual(parsed["NAS_VG"], "vg_games")
        self.assertEqual(parsed["NAS_MOUNT_DIR"], "/mnt/custom_master")
        self.assertEqual(
            parsed["NAS_CLONES"], "lv_game_pc1,lv_game_pc2,lv_game_pc3,lv_game_pc4"
        )
        self.assertNotIn("STEAM_DOWNLOAD_STAGING", parsed)
        self.assertIn("# Header comment", env_file.read_text(encoding="utf-8"))

        with patch.dict(os.environ, {"NAS_ENV_FILE": str(env_file)}, clear=False):
            uag_args = uag.build_arg_parser().parse_args([])
            rc_args = rc_mod.build_arg_parser().parse_args([])
            wc_cfg = wc.resolve_watcher_config(wc.build_arg_parser().parse_args([]))

        self.assertEqual(uag_args.vg, "vg_games")
        self.assertEqual(uag_args.mount_dir, "/mnt/custom_master")
        self.assertEqual(
            uag_args.clones, "lv_game_pc1,lv_game_pc2,lv_game_pc3,lv_game_pc4"
        )
        self.assertEqual(rc_args.vg, "vg_games")
        self.assertEqual(rc_args.mount_dir, "/mnt/custom_master")
        self.assertEqual(
            wc_cfg.clones,
            ("lv_game_pc1", "lv_game_pc2", "lv_game_pc3", "lv_game_pc4"),
        )

        with self.assertRaises(ValueError):
            nc.upsert_env_file(env_file, {"NAS_MOUNT_DIR": "/mnt/bad\nINJECT=1"})

    def test_inventory_protects_os_disk_and_rolls_up_raid_and_cache(self) -> None:
        def fake_run(cmd: list[str], env=None, timeout=None):
            if cmd[0] == "pvs":
                return _cp(0, SAMPLE_PVS_JSON)
            if cmd[0] == "vgs":
                return _cp(0, SAMPLE_VGS_JSON)
            if cmd[0] == "lvs":
                return _cp(0, SAMPLE_LVS_JSON)
            if cmd[0] == "lsblk":
                return _cp(0, SAMPLE_LSBLK_JSON)
            return _cp(0, "")

        env_file = self.tmp_path / ".env"
        env_file.write_text("STEAM_DOWNLOAD_STAGING=/mnt/steam-staging\n", encoding="utf-8")

        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"),
            patch.object(nc, "run_capture", side_effect=fake_run),
        ):
            inv = sm.collect_storage_inventory(
                env_file=env_file,
                fstab_path=self.tmp_path / "fstab",
            )

        disks_by_name = {d["name"]: d for d in inv["disks"]}
        self.assertTrue(disks_by_name["/dev/sda"]["protected"])
        self.assertFalse(disks_by_name["/dev/sda"]["can_partition"])
        self.assertFalse(disks_by_name["/dev/sdb"]["protected"])
        self.assertTrue(disks_by_name["/dev/sdb"]["can_partition"])
        self.assertEqual(disks_by_name["/dev/sdb"]["media"], "hdd")
        self.assertEqual(disks_by_name["/dev/nvme0n1"]["media"], "nvme")

        lvs_by_name = {l["lv_name"]: l for l in inv["lvs"]}
        self.assertNotIn("[thinpool_game_tdata]", lvs_by_name)
        pool = lvs_by_name["thinpool_game"]
        self.assertEqual(pool["role"], "thin-pool")
        self.assertEqual(pool["raid_type"], "raid5")
        self.assertEqual(pool["stripes"], 3)
        self.assertTrue(pool["cached"])
        self.assertEqual(pool["cache"]["mode"], "writethrough")
        self.assertEqual(pool["cache"]["used_percent"], 64.0)
        self.assertEqual(pool["cache"]["read_hit_percent"], 90.0)
        self.assertEqual(pool["cache"]["cache_lv"], "cache_thinpool_game_cvol")
        # Enriched LV safety fields: thin-pool is open/busy, idle master LV is eligible
        self.assertFalse(lvs_by_name["lv_game_master"]["protected"])
        self.assertFalse(lvs_by_name["lv_game_master"]["in_use"])
        self.assertTrue(pool["in_use"])

        # OS disk must be hard-blocked against destructive operations
        with self.assertRaises(sm.StorageError) as ctx:
            sm.verify_device_safe_for_destructive_op(
                "/dev/sda", disks=inv["disks"], lvs=inv["lvs"]
            )
        self.assertEqual(ctx.exception.code, "PROTECTED_DEVICE")

    def test_gpt_ntfs_format_on_disk_and_lvm_thin_lv(self) -> None:
        disks = [
            {
                "name": "/dev/sdb",
                "protected": False,
                "in_use": False,
                "reasons": [],
                "partitions": [],
            }
        ]
        lvs = [
            {
                "vg_name": "vg_raid0",
                "lv_name": "lv_game_master",
                "dev_path": "/dev/vg_raid0/lv_game_master",
                "role": "thin",
                "is_open": False,
            }
        ]

        # 1. Dry-run on physical disk
        preview = sm.partition_and_format_device(
            "/dev/sdb",
            scheme="gpt-ntfs",
            label="Games",
            dry_run=True,
            disks=disks,
            lvs=lvs,
        )
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["formatted_device"], "/dev/sdb1")
        joined_cmds = "\n".join(preview["commands"])
        self.assertIn(sm.GPT_GUID_MS_BASIC_DATA, joined_cmds)
        self.assertIn("mkfs.ntfs -Q -F -L Games /dev/sdb1", joined_cmds)

        # 2. Execution on LVM thin LV (sfdisk + kpartx -avs + mkfs.ntfs -Q + kpartx -dvs)
        executed: list[list[str]] = []
        sfdisk_inputs: list[str] = []

        def fake_subprocess_run(cmd, input=None, **kwargs):
            executed.append(list(cmd))
            if input is not None:
                sfdisk_inputs.append(input)
            return _cp(0, "")

        def fake_run_capture(cmd, env=None, timeout=None):
            executed.append(list(cmd))
            if cmd[0] == "lsblk":
                return _cp(0, "")
            if cmd[0] == "kpartx" and "-avs" in cmd:
                return _cp(
                    0,
                    "add map vg_raid0-lv_game_masterp1 (253:9): 0 1000000 linear 253:2 2048\n",
                )
            return _cp(0, "")

        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"),
            patch.object(sm.subprocess, "run", side_effect=fake_subprocess_run),
            patch.object(nc, "run_capture", side_effect=fake_run_capture),
        ):
            res = sm.partition_and_format_device(
                "/dev/vg_raid0/lv_game_master",
                scheme="gpt-ntfs",
                label="GameMaster",
                dry_run=False,
                disks=disks,
                lvs=lvs,
            )

        self.assertFalse(res["dry_run"])
        self.assertEqual(res["formatted_device"], "/dev/mapper/vg_raid0-lv_game_masterp1")
        self.assertTrue(any("label: gpt" in s and sm.GPT_GUID_MS_BASIC_DATA in s for s in sfdisk_inputs))
        self.assertIn(["kpartx", "-avs", "/dev/vg_raid0/lv_game_master"], executed)
        self.assertIn(
            ["mkfs.ntfs", "-Q", "-F", "-L", "GameMaster", "/dev/mapper/vg_raid0-lv_game_masterp1"],
            executed,
        )
        self.assertIn(["kpartx", "-dvs", "/dev/vg_raid0/lv_game_master"], executed)

    def test_create_lvm_raid_thinpool_and_attach_detach_ssd_cache(self) -> None:
        vgs = [{"vg_name": "vg_raid0", "pv_count": 3, "vg_free_bytes": 9_000_000_000_000}]
        pvs = [
            {"pv_name": "/dev/sdc", "vg_name": "vg_raid0", "pv_free_bytes": 3 * 10**12},
            {"pv_name": "/dev/sdd", "vg_name": "vg_raid0", "pv_free_bytes": 3 * 10**12},
            {"pv_name": "/dev/sde", "vg_name": "vg_raid0", "pv_free_bytes": 3 * 10**12},
        ]

        # RAID5 requires >= 3 PVs; RAID6 with 3 PVs must fail cleanly
        with self.assertRaises(sm.StorageError):
            sm.create_lvm_volume(
                "vg_raid0",
                "pool_bad",
                kind="thinpool",
                size="2T",
                raid_type="raid6",
                dry_run=True,
                pvs=pvs,
                vgs=vgs,
                lvs=[],
            )

        raid5_pool = sm.create_lvm_volume(
            "vg_raid0",
            "thinpool_raid5",
            kind="thinpool",
            size="4T",
            meta_size="2G",
            raid_type="raid5",
            stripe_size_kb=64,
            pv_devices=["/dev/sdc", "/dev/sdd", "/dev/sde"],
            dry_run=True,
            pvs=pvs,
            vgs=vgs,
            lvs=[],
        )
        self.assertEqual(len(raid5_pool["commands"]), 3)
        self.assertIn("--type raid5 -i 2 -I 64k -L 4T -n thinpool_raid5", raid5_pool["commands"][0])
        self.assertIn("--type raid1 -m 1 -L 2G -n thinpool_raid5_meta", raid5_pool["commands"][1])
        self.assertIn(
            "lvconvert -y --type thin-pool --poolmetadata vg_raid0/thinpool_raid5_meta vg_raid0/thinpool_raid5",
            raid5_pool["commands"][2],
        )

        # Attaching cache directly to an individual thin LV redirects user to the thin pool
        lvs = [
            {
                "vg_name": "vg_raid0",
                "lv_name": "thinpool_raid5",
                "dev_path": "/dev/vg_raid0/thinpool_raid5",
                "role": "thin-pool",
                "cached": False,
                "is_active": True,
                "is_open": False,
            },
            {
                "vg_name": "vg_raid0",
                "lv_name": "lv_game_master",
                "dev_path": "/dev/vg_raid0/lv_game_master",
                "role": "thin",
                "pool_lv": "thinpool_raid5",
                "cached": False,
                "is_active": True,
                "is_open": False,
            },
        ]
        disks = [
            {
                "name": "/dev/nvme0n1",
                "protected": False,
                "in_use": False,
                "reasons": [],
                "partitions": [
                    {
                        "name": "/dev/nvme0n1p2",
                        "protected": False,
                        "in_use": False,
                        "reasons": [],
                    }
                ],
            }
        ]

        with self.assertRaises(sm.StorageError) as thin_err:
            sm.attach_lvm_cache(
                "vg_raid0",
                "lv_game_master",
                "/dev/nvme0n1p2",
                dry_run=True,
                disks=disks,
                pvs=pvs,
                lvs=lvs,
            )
        self.assertIn("thinpool_raid5", thin_err.exception.detail)

        cache_plan = sm.attach_lvm_cache(
            "vg_raid0",
            "thinpool_raid5",
            "/dev/nvme0n1p2",
            cache_size="100G",
            cache_mode="writethrough",
            dry_run=True,
            disks=disks,
            pvs=pvs,
            lvs=lvs,
        )
        self.assertEqual(
            cache_plan["commands"],
            [
                "pvcreate -y /dev/nvme0n1p2",
                "vgextend -y vg_raid0 /dev/nvme0n1p2",
                "lvcreate -y -L 100G -n cache_thinpool_raid5 vg_raid0 /dev/nvme0n1p2",
                "lvconvert -y --type cache --cachevol vg_raid0/cache_thinpool_raid5 --cachemode writethrough --chunksize 128k vg_raid0/thinpool_raid5",
            ],
        )
        self.assertEqual(cache_plan["chunk_size"], "128k")

        # Detach cache falls back cleanly to `_tdata` if older lvm2 rejects pool name
        cached_lvs = [{**lvs[0], "cached": True}]
        calls: list[list[str]] = []

        def fake_uncache_capture(cmd, env=None, timeout=None):
            calls.append(list(cmd))
            if cmd[-1] == "vg_raid0/thinpool_raid5":
                return _cp(5, "", "Command on thin-pool requires _tdata")
            return _cp(0, "")

        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/lvconvert"),
            patch.object(nc, "run_capture", side_effect=fake_uncache_capture),
        ):
            det = sm.detach_lvm_cache("vg_raid0", "thinpool_raid5", lvs=cached_lvs)
        self.assertFalse(det["dry_run"])
        self.assertIn(["lvconvert", "-y", "--uncache", "vg_raid0/thinpool_raid5_tdata"], calls)

    def test_mount_host_filesystem_fstab_and_save_paths_validation(self) -> None:
        fstab = self.tmp_path / "fstab"
        fstab.write_text("UUID=root-uuid\t/\text4\tdefaults\t0\t1\n", encoding="utf-8")
        mnt_dir = self.tmp_path / "steam-staging"

        def fake_run(cmd, env=None, timeout=None):
            if cmd[0] == "blkid" and "TYPE" in cmd:
                return _cp(0, "ext4\n")
            if cmd[0] == "blkid" and "UUID" in cmd:
                return _cp(0, "1111-2222-3333\n")
            if cmd[0] == "mountpoint":
                return _cp(1, "")
            if cmd[0] == "mount":
                return _cp(0, "")
            return _cp(0, "")

        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/blkid"),
            patch.object(nc, "run_capture", side_effect=fake_run),
        ):
            res = sm.mount_host_filesystem(
                "/dev/vg_raid0/lv_steam_staging",
                str(mnt_dir),
                persist_fstab=True,
                fstab_path=fstab,
            )

        self.assertEqual(res["fstype"], "ext4")
        fstab_txt = fstab.read_text(encoding="utf-8")
        self.assertIn(f"UUID=1111-2222-3333\t{mnt_dir}\text4\tdefaults,nofail,noatime\t0\t2", fstab_txt)

        env_file = self.tmp_path / ".env"
        # Reject STEAM_DOWNLOAD_STAGING inside NAS_MOUNT_DIR
        with self.assertRaises(sm.StorageError):
            sm.save_storage_paths_config(
                env_file,
                mount_dir="/mnt/game_master",
                steam_download_staging="/mnt/game_master/staging",
            )
        # Reject root or system paths
        with self.assertRaises(sm.StorageError):
            sm.save_storage_paths_config(env_file, mount_dir="/etc")

    def test_remove_volume_group_and_os_protection(self) -> None:
        os_disks = [
            {
                "name": "/dev/sda",
                "protected": True,
                "in_use": True,
                "reasons": ["OS/system mount (/)"],
                "partitions": [{"name": "/dev/sda1", "protected": True, "mounts": ["/"]}],
            }
        ]
        os_pvs = [{"pv_name": "/dev/sda1", "vg_name": "ubuntu-vg", "pv_used_bytes": 100}]
        os_vgs = [{"vg_name": "ubuntu-vg", "pv_count": 1, "lv_count": 1, "snap_count": 0}]
        os_lvs = [{"vg_name": "ubuntu-vg", "lv_name": "root", "dev_path": "/dev/ubuntu-vg/root", "role": "thick", "is_open": True}]

        # 1. OS VG MUST remain hard-blocked even with all override flags enabled
        with patch.object(nc, "find_mounted_children", return_value=[("/dev/ubuntu-vg/root", "/")]):
            with self.assertRaises(sm.StorageError) as os_err:
                sm.remove_volume_group(
                    "ubuntu-vg",
                    force_remove_lvs=True,
                    unmount_non_system=True,
                    wipe_pvs=True,
                    dry_run=True,
                    disks=os_disks,
                    pvs=os_pvs,
                    vgs=os_vgs,
                    lvs=os_lvs,
                )
        self.assertEqual(os_err.exception.code, "PROTECTED_DEVICE")

        # 2. Data VG teardown ordering: snaps -> thin LVs -> uncache -> thin pool -> thick -> vgchange -an -> vgremove -> pvremove -> wipefs
        data_disks = [
            {"name": "/dev/sdc", "protected": False, "in_use": True, "partitions": []},
            {"name": "/dev/sdd", "protected": False, "in_use": True, "partitions": []},
            {"name": "/dev/sde", "protected": False, "in_use": True, "partitions": []},
        ]
        data_pvs = [
            {"pv_name": "/dev/sdc", "vg_name": "vg_raid0", "pv_used_bytes": 1000},
            {"pv_name": "/dev/sdd", "vg_name": "vg_raid0", "pv_used_bytes": 1000},
            {"pv_name": "/dev/sde", "vg_name": "vg_raid0", "pv_used_bytes": 1000},
        ]
        data_vgs = [{"vg_name": "vg_raid0", "pv_count": 3, "lv_count": 4, "snap_count": 1}]
        data_lvs = [
            {"vg_name": "vg_raid0", "lv_name": "thinpool_game", "dev_path": "/dev/vg_raid0/thinpool_game", "role": "thin-pool", "cached": True, "is_open": True},
            {"vg_name": "vg_raid0", "lv_name": "lv_game_master", "dev_path": "/dev/vg_raid0/lv_game_master", "role": "thin", "pool_lv": "thinpool_game", "origin": "", "is_open": False},
            {"vg_name": "vg_raid0", "lv_name": "lv_game_pc1", "dev_path": "/dev/vg_raid0/lv_game_pc1", "role": "thin", "pool_lv": "thinpool_game", "origin": "lv_game_master", "is_open": False},
            {"vg_name": "vg_raid0", "lv_name": "lv_steam_staging", "dev_path": "/dev/vg_raid0/lv_steam_staging", "role": "thick", "cached": False, "is_open": False},
        ]

        with (
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(sm, "parse_proc_mounts", return_value=[]),
        ):
            with self.assertRaises(sm.StorageError) as ne_err:
                sm.remove_volume_group(
                    "vg_raid0",
                    force_remove_lvs=False,
                    dry_run=True,
                    disks=data_disks,
                    pvs=data_pvs,
                    vgs=data_vgs,
                    lvs=data_lvs,
                )
            self.assertEqual(ne_err.exception.code, "VG_NOT_EMPTY")

            preview = sm.remove_volume_group(
                "vg_raid0",
                force_remove_lvs=True,
                wipe_pvs=True,
                dry_run=True,
                disks=data_disks,
                pvs=data_pvs,
                vgs=data_vgs,
                lvs=data_lvs,
            )

        cmds = preview["commands"]
        self.assertLess(
            cmds.index("lvremove -y vg_raid0/lv_game_pc1"),
            cmds.index("lvremove -y vg_raid0/lv_game_master"),
        )
        self.assertLess(
            cmds.index("lvremove -y vg_raid0/lv_game_master"),
            cmds.index("lvconvert -y --uncache vg_raid0/thinpool_game"),
        )
        self.assertLess(
            cmds.index("lvconvert -y --uncache vg_raid0/thinpool_game"),
            cmds.index("lvremove -y vg_raid0/thinpool_game"),
        )
        self.assertLess(
            cmds.index("lvremove -y vg_raid0/lv_steam_staging"),
            cmds.index("vgremove -y vg_raid0"),
        )
        self.assertIn("pvremove -y /dev/sdc", cmds)
        self.assertIn("wipefs -a /dev/sdc", cmds)

    def test_manage_pv_and_vg_wipe_and_configured_lv_remove(self) -> None:
        disks = [
            {
                "name": "/dev/sdb",
                "protected": False,
                "in_use": False,
                "reasons": [],
                "partitions": [{"name": "/dev/sdb1", "protected": False, "in_use": False, "reasons": []}],
            }
        ]
        # Reject disk with existing partition unless wipe_signatures=True
        with self.assertRaises(sm.StorageError) as part_err:
            sm.manage_volume_group(
                "vg_new", ["/dev/sdb"], wipe_signatures=False, dry_run=True, disks=disks, pvs=[], vgs=[]
            )
        self.assertEqual(part_err.exception.code, "DEVICE_HAS_PARTITIONS")

        vg_plan = sm.manage_volume_group(
            "vg_new", ["/dev/sdb"], wipe_signatures=True, dry_run=True, disks=disks, pvs=[], vgs=[]
        )
        self.assertIn("wipefs -a /dev/sdb1", vg_plan["commands"])
        self.assertIn("wipefs -a /dev/sdb", vg_plan["commands"])
        self.assertIn("pvcreate -y /dev/sdb", vg_plan["commands"])
        self.assertIn("vgcreate -y vg_new /dev/sdb", vg_plan["commands"])

        # PV removal: busy/last PV rejected, idle extra PV allowed
        pvs = [
            {"pv_name": "/dev/sdc", "vg_name": "vg_test", "pv_used_bytes": 500},
            {"pv_name": "/dev/sdd", "vg_name": "vg_test", "pv_used_bytes": 0},
        ]
        vgs = [{"vg_name": "vg_test", "pv_count": 2}]
        with self.assertRaises(sm.StorageError) as busy_pv:
            sm.manage_physical_volume("/dev/sdc", dry_run=True, disks=[], pvs=pvs, vgs=vgs, lvs=[])
        self.assertEqual(busy_pv.exception.code, "DEVICE_BUSY")

        pv_plan = sm.manage_physical_volume("/dev/sdd", dry_run=True, disks=[], pvs=pvs, vgs=vgs, lvs=[])
        self.assertEqual(
            pv_plan["commands"][:2],
            ["vgreduce vg_test /dev/sdd", "pvremove -y /dev/sdd"],
        )

        # remove_lvm_volume with allow_configured=True + cached detach
        lvs = [{"vg_name": "vg_test", "lv_name": "thinpool_game", "dev_path": "/dev/vg_test/thinpool_game", "role": "thin-pool", "cached": True, "is_open": False}]
        with patch.object(nc, "find_mounted_children", return_value=[]):
            with self.assertRaises(sm.StorageError) as prot_err:
                sm.remove_lvm_volume("vg_test", "thinpool_game", protected_lvs=("thinpool_game",), dry_run=True, lvs=lvs)
            self.assertEqual(prot_err.exception.code, "PROTECTED_LV")

            rm_plan = sm.remove_lvm_volume("vg_test", "thinpool_game", protected_lvs=("thinpool_game",), allow_configured=True, dry_run=True, lvs=lvs)
        self.assertEqual(
            rm_plan["commands"],
            ["lvconvert -y --uncache vg_test/thinpool_game", "lvremove -y vg_test/thinpool_game"],
        )

    def test_raid_percent_size_resolution_and_metadata_headroom(self) -> None:
        # Exact mulberry (192.168.1.200) topology: /dev/md0 (238,404 x 4 MiB) + three 1 TB HDDs (238,467 x 4 MiB)
        pe = 4 * 1024 * 1024
        md0_free = 238404 * pe
        hdd_free = 238467 * pe
        pvs = [
            {"pv_name": "/dev/md0", "vg_name": "vg_raid0", "pv_size_bytes": md0_free, "pv_free_bytes": md0_free},
            {"pv_name": "/dev/sdc", "vg_name": "vg_raid0", "pv_size_bytes": hdd_free, "pv_free_bytes": hdd_free},
            {"pv_name": "/dev/sde", "vg_name": "vg_raid0", "pv_size_bytes": hdd_free, "pv_free_bytes": hdd_free},
            {"pv_name": "/dev/sdf", "vg_name": "vg_raid0", "pv_size_bytes": hdd_free, "pv_free_bytes": hdd_free},
        ]
        vgs = [
            {
                "vg_name": "vg_raid0",
                "pv_count": 4,
                "vg_size_bytes": md0_free + 3 * hdd_free,
                "vg_free_bytes": md0_free + 3 * hdd_free,
                "extent_size_bytes": pe,
            }
        ]
        pv_devs = ["/dev/md0", "/dev/sdc", "/dev/sde", "/dev/sdf"]

        # 80%FREE must NOT pass raw '-l 80%FREE' to lvcreate; must resolve to 80% of usable RAID5 minus meta headroom
        # max_leg_extents = 238404 - 1 (rmeta) - 257 (1G + 4MiB rmeta) = 238146
        # 80% -> floor(238146 * 0.80) = 190516 per leg -> 571548 logical extents (~2.18 TiB)
        r80 = sm.create_lvm_volume(
            "vg_raid0",
            "thinpool_game",
            kind="thinpool",
            size="80%FREE",
            meta_size="1G",
            raid_type="raid5",
            pv_devices=pv_devs,
            dry_run=True,
            pvs=pvs,
            vgs=vgs,
            lvs=[],
        )
        self.assertIn("--type raid5 -i 3 -l 571548 -n thinpool_game vg_raid0 /dev/md0 /dev/sdc /dev/sde /dev/sdf", r80["commands"][0])
        self.assertIn("--type raid1 -m 1 -L 1G -n thinpool_game_meta vg_raid0", r80["commands"][1])

        # 90%FREE -> 214331 per leg -> 642993 logical extents (~2.45 TiB)
        r90 = sm.create_lvm_volume(
            "vg_raid0",
            "thinpool_game",
            kind="thinpool",
            size="90%FREE",
            meta_size="1G",
            raid_type="raid5",
            pv_devices=pv_devs,
            dry_run=True,
            pvs=pvs,
            vgs=vgs,
            lvs=[],
        )
        self.assertIn("-l 642993 ", r90["commands"][0])

        # 100%FREE safely reserves metadata headroom on every PV (238146 * 3 = 714438)
        r100 = sm.create_lvm_volume(
            "vg_raid0",
            "thinpool_game",
            kind="thinpool",
            size="100%FREE",
            meta_size="1G",
            raid_type="raid5",
            pv_devices=pv_devs,
            dry_run=True,
            pvs=pvs,
            vgs=vgs,
            lvs=[],
        )
        self.assertIn("-l 714438 ", r100["commands"][0])

        # Explicit 2.73T leaves insufficient free extents for mirrored 1G metadata on /dev/md0 + 1TB overhang
        with self.assertRaises(sm.StorageError) as too_big:
            sm.create_lvm_volume(
                "vg_raid0",
                "thinpool_game",
                kind="thinpool",
                size="2.73T",
                meta_size="1G",
                raid_type="raid5",
                pv_devices=pv_devs,
                dry_run=True,
                pvs=pvs,
                vgs=vgs,
                lvs=[],
            )
        self.assertEqual(too_big.exception.code, "VALIDATION_ERROR")
        self.assertIn("2.72 TiB", f"{too_big.exception.message} {too_big.exception.detail}")

        # Explicit 2.18T passes through untouched
        r_exp = sm.create_lvm_volume(
            "vg_raid0",
            "thinpool_game",
            kind="thinpool",
            size="2.18T",
            meta_size="1G",
            raid_type="raid5",
            pv_devices=pv_devs,
            dry_run=True,
            pvs=pvs,
            vgs=vgs,
            lvs=[],
        )
        self.assertIn("-L 2.18T ", r_exp["commands"][0])

        # Thick RAID5 LV also resolves 80%FREE against usable RAID capacity (no thin-pool meta reserve)
        # max_leg_extents = 238404 - 1 = 238403 -> floor(238403 * 0.80) = 190722 -> 572166 logical extents
        thick = sm.create_lvm_volume(
            "vg_raid0",
            "lv_media",
            kind="thick",
            size="80%FREE",
            raid_type="raid5",
            pv_devices=pv_devs,
            dry_run=True,
            pvs=pvs,
            vgs=vgs,
            lvs=[],
        )
        self.assertIn("--type raid5 -i 3 -l 572166 -n lv_media vg_raid0", thick["commands"][0])

        # %VG on a partially filled VG rejects when target exceeds currently free symmetric PV space
        used_pvs = [
            {"pv_name": "/dev/md0", "vg_name": "vg_raid0", "pv_size_bytes": md0_free, "pv_free_bytes": md0_free // 2},
            {"pv_name": "/dev/sdc", "vg_name": "vg_raid0", "pv_size_bytes": hdd_free, "pv_free_bytes": hdd_free // 2},
            {"pv_name": "/dev/sde", "vg_name": "vg_raid0", "pv_size_bytes": hdd_free, "pv_free_bytes": hdd_free // 2},
            {"pv_name": "/dev/sdf", "vg_name": "vg_raid0", "pv_size_bytes": hdd_free, "pv_free_bytes": hdd_free // 2},
        ]
        with self.assertRaises(sm.StorageError) as vg_over:
            sm.create_lvm_volume(
                "vg_raid0",
                "thinpool_game",
                kind="thinpool",
                size="80%VG",
                meta_size="1G",
                raid_type="raid5",
                pv_devices=pv_devs,
                dry_run=True,
                pvs=used_pvs,
                vgs=vgs,
                lvs=[],
            )
        self.assertEqual(vg_over.exception.code, "VALIDATION_ERROR")

        # RAID6 (5 PVs), RAID10 (4 PVs), RAID1 (2 PVs) all resolve percentages safely
        r10 = sm.create_lvm_volume(
            "vg_raid0",
            "thinpool_r10",
            kind="thinpool",
            size="80%FREE",
            meta_size="1G",
            raid_type="raid10",
            pv_devices=pv_devs,
            dry_run=True,
            pvs=pvs,
            vgs=vgs,
            lvs=[],
        )
        # 190516 * 2 stripes = 381032
        self.assertIn("--type raid10 -i 2 -m 1 -l 381032 ", r10["commands"][0])

        r1 = sm.create_lvm_volume(
            "vg_raid0",
            "thinpool_r1",
            kind="thinpool",
            size="90%FREE",
            meta_size="1G",
            raid_type="raid1",
            pv_devices=["/dev/sdc", "/dev/sde"],
            dry_run=True,
            pvs=pvs,
            vgs=vgs,
            lvs=[],
        )
        # (238467 - 1 - 257) * 90 // 100 = 214388
        self.assertIn("--type raid1 -m 1 -l 214388 ", r1["commands"][0])

        pvs5 = [*pvs, {"pv_name": "/dev/sdg", "vg_name": "vg_raid0", "pv_size_bytes": hdd_free, "pv_free_bytes": hdd_free}]
        vgs5 = [{**vgs[0], "pv_count": 5, "vg_free_bytes": md0_free + 4 * hdd_free}]
        r6 = sm.create_lvm_volume(
            "vg_raid0",
            "thinpool_r6",
            kind="thinpool",
            size="50%FREE",
            meta_size="1G",
            raid_type="raid6",
            pv_devices=[*pv_devs, "/dev/sdg"],
            dry_run=True,
            pvs=pvs5,
            vgs=vgs5,
            lvs=[],
        )
        # (238404 - 1 - 257) * 50 // 100 = 119073 * 3 data stripes = 357219
        self.assertIn("--type raid6 -i 3 -l 357219 ", r6["commands"][0])

    def test_mbr_ntfs_gpt_empty_and_raid_lvm_wizard(self) -> None:
        disks = [
            {"name": "/dev/sdb", "protected": False, "in_use": False, "reasons": [], "partitions": []},
            {"name": "/dev/sdc", "protected": False, "in_use": False, "reasons": [], "partitions": []},
            {"name": "/dev/sdd", "protected": False, "in_use": False, "reasons": [], "partitions": []},
        ]
        # mbr-ntfs on whole disk & gpt-empty on disk
        mbr_plan = sm.partition_and_format_device(
            "/dev/sdb", scheme="mbr-ntfs", label="WinMBR", dry_run=True, disks=disks, lvs=[]
        )
        self.assertIn("label: dos", "\n".join(mbr_plan["commands"]))
        self.assertIn("mkfs.ntfs -Q -F -L WinMBR /dev/sdb1", mbr_plan["commands"])

        gpt_empty = sm.partition_and_format_device(
            "/dev/sdb", scheme="gpt-empty", dry_run=True, disks=disks, lvs=[]
        )
        self.assertEqual(gpt_empty["formatted_device"], "/dev/sdb")
        self.assertFalse(any("mkfs." in c for c in gpt_empty["commands"]))

        # One-shot RAID5 setup wizard (3 physical disks -> vg_games -> thinpool_game + lv_game_master GPT+NTFS)
        wizard = sm.setup_raid_lvm_stack(
            "vg_games",
            devices=["/dev/sdb", "/dev/sdc", "/dev/sdd"],
            raid_type="raid5",
            layout="thinpool_master",
            pool_name="thinpool_game",
            pool_size="90%FREE",
            meta_size="1G",
            lv_name="lv_game_master",
            lv_size="2T",
            filesystem="gpt-ntfs",
            fs_label="Games",
            init_game_dirs=True,
            dry_run=True,
            disks=disks,
            pvs=[],
            vgs=[],
            lvs=[],
        )
        joined = "\n".join(wizard["commands"])
        self.assertIn("vgcreate -y vg_games /dev/sdb /dev/sdc /dev/sdd", joined)
        self.assertIn("--type raid5 -i 2 -l 428688 -n thinpool_game vg_games", joined)
        self.assertIn("lvcreate -y -V 2T -T vg_games/thinpool_game -n lv_game_master", joined)
        self.assertIn("kpartx -avs /dev/vg_games/lv_game_master", joined)
        self.assertIn("mkfs.ntfs -Q -F -L Games /dev/mapper/vg_games-lv_game_masterp1", joined)

    def test_os_ssd_unused_partition_and_free_space_isolation(self) -> None:
        nvme_lsblk = json.dumps(
            {
                "blockdevices": [
                    {
                        "name": "/dev/nvme0n1",
                        "kname": "nvme0n1",
                        "type": "disk",
                        "size": str(500 * 1024**3),
                        "model": "NVMe_OS_SSD",
                        "serial": "NVME-01",
                        "tran": "nvme",
                        "pttype": "gpt",
                        "rota": False,
                        "rm": False,
                        "ro": False,
                        "mountpoints": [],
                        "children": [
                            {
                                "name": "/dev/nvme0n1p1",
                                "kname": "nvme0n1p1",
                                "partn": "1",
                                "type": "part",
                                "size": str(512 * 1024**2),
                                "fstype": "vfat",
                                "parttype": "C12A7328-F81F-11D2-BA4B-00A0C93EC93B",
                                "mountpoints": ["/boot/efi"],
                            },
                            {
                                "name": "/dev/nvme0n1p2",
                                "kname": "nvme0n1p2",
                                "partn": "2",
                                "type": "part",
                                "size": str(200 * 1024**3),
                                "fstype": "ext4",
                                "parttype": "0FC63DAF-8483-4772-8E79-3D69D8477DE4",
                                "mountpoints": ["/"],
                            },
                            {
                                "name": "/dev/nvme0n1p3",
                                "kname": "nvme0n1p3",
                                "partn": "3",
                                "type": "part",
                                "size": str(100 * 1024**3),
                                "fstype": "ext4",
                                "parttype": "0FC63DAF-8483-4772-8E79-3D69D8477DE4",
                                "mountpoints": [],
                            },
                        ],
                    }
                ]
            }
        )
        sfdisk_nvme = json.dumps(
            {
                "partitiontable": {
                    "label": "gpt",
                    "device": "/dev/nvme0n1",
                    "unit": "sectors",
                    "firstlba": 34,
                    "lastlba": (500 * 1024**3) // 512 - 100,
                    "sectorsize": 512,
                    "partitions": [
                        {"node": "/dev/nvme0n1p1", "start": 2048, "size": 1048576},
                        {"node": "/dev/nvme0n1p2", "start": 1050624, "size": (200 * 1024**3) // 512},
                        {
                            "node": "/dev/nvme0n1p3",
                            "start": 1050624 + (200 * 1024**3) // 512,
                            "size": (100 * 1024**3) // 512,
                        },
                    ],
                }
            }
        )

        def fake_run(cmd, env=None, timeout=None):
            if cmd[0] == "lsblk":
                return _cp(0, nvme_lsblk)
            if cmd[0] == "sfdisk" and cmd[1] == "-J":
                return _cp(0, sfdisk_nvme)
            if cmd[0] in {"pvs", "vgs", "lvs"}:
                return _cp(0, json.dumps({"report": [{}]}))
            return _cp(0, "")

        with (
            patch.object(sm.shutil, "which", side_effect=lambda c: f"/usr/sbin/{c}"),
            patch.object(nc, "run_capture", side_effect=fake_run),
        ):
            disks = sm.query_block_devices(pvs=[])

        self.assertEqual(len(disks), 1)
        os_disk = disks[0]
        self.assertTrue(os_disk["protected"])
        self.assertFalse(os_disk["can_partition"])
        self.assertTrue(os_disk["can_add_partition"])
        self.assertGreater(os_disk["unallocated_bytes"], 150 * 1024**3)

        p1, p2, p3 = os_disk["partitions"]
        self.assertTrue(p1["protected"])
        self.assertTrue(p2["protected"])
        self.assertFalse(p3["protected"])
        self.assertTrue(p3["on_os_disk"])
        self.assertTrue(p3["can_format"])
        self.assertTrue(p3["can_pvcreate"])
        self.assertTrue(p3["can_delete"])

        with (
            patch.object(sm.shutil, "which", side_effect=lambda c: f"/usr/sbin/{c}"),
            patch.object(nc, "run_capture", side_effect=fake_run),
        ):
            # Adding a partition in unallocated free space on OS SSD succeeds
            add_plan = sm.add_disk_partition(
                "/dev/nvme0n1", role="lvm", size="80G", dry_run=True, disks=disks
            )
            self.assertEqual(add_plan["partition"], "/dev/nvme0n1p4")
            self.assertIn("sfdisk --append --no-reread /dev/nvme0n1", "\n".join(add_plan["commands"]))
            self.assertIn("pvcreate -y /dev/nvme0n1p4", add_plan["commands"])

            # Deleting EFI (p1) or root (p2) stays hard-blocked
            with self.assertRaises(sm.StorageError) as e1:
                sm.delete_disk_partition("/dev/nvme0n1p1", dry_run=True, disks=disks)
            self.assertEqual(e1.exception.code, "PROTECTED_DEVICE")
            with self.assertRaises(sm.StorageError) as e2:
                sm.delete_disk_partition("/dev/nvme0n1p2", dry_run=True, disks=disks)
            self.assertEqual(e2.exception.code, "PROTECTED_DEVICE")

            # Deleting unused partition (p3) on OS SSD is allowed
            del_plan = sm.delete_disk_partition("/dev/nvme0n1p3", dry_run=True, disks=disks)
            self.assertIn("sfdisk --no-reread --delete /dev/nvme0n1 3", del_plan["commands"])

            # Attaching LVM cache using unused OS SSD partition p3 + wipe_signatures succeeds
            lvs = [
                {
                    "vg_name": "vg_raid0",
                    "lv_name": "thinpool_game",
                    "dev_path": "/dev/vg_raid0/thinpool_game",
                    "role": "thin-pool",
                    "cached": False,
                    "is_open": False,
                    "is_active": True,
                }
            ]
            cache_plan = sm.attach_lvm_cache(
                "vg_raid0",
                "thinpool_game",
                "/dev/nvme0n1p3",
                cache_size="60%PVS",
                wipe_signatures=True,
                dry_run=True,
                disks=disks,
                pvs=[],
                lvs=lvs,
            )
            self.assertEqual(cache_plan["commands"][0], "wipefs -a /dev/nvme0n1p3")
            self.assertIn("pvcreate -y /dev/nvme0n1p3", cache_plan["commands"])
            self.assertIn("vgextend -y vg_raid0 /dev/nvme0n1p3", cache_plan["commands"])

    def test_disk_partition_plan_and_raid_space_wizard_extras_cache_staging(self) -> None:
        os_disk = {"name": "/dev/nvme0n1", "size_bytes": 500 * 1024**3, "protected": True, "in_use": True, "reasons": ["OS/system mount (/)"], "partitions": []}
        blank_disks = [
            {"name": "/dev/sdb", "size_bytes": 4 * 1024**4, "protected": False, "in_use": False, "reasons": [], "partitions": []},
            {"name": "/dev/sdc", "size_bytes": 4 * 1024**4, "protected": False, "in_use": False, "reasons": [], "partitions": []},
            {"name": "/dev/sdd", "size_bytes": 4 * 1024**4, "protected": False, "in_use": False, "reasons": [], "partitions": []},
            {"name": "/dev/sde", "size_bytes": 4 * 1024**4, "protected": False, "in_use": False, "reasons": [], "partitions": []},
            {"name": "/dev/nvme1n1", "size_bytes": 500 * 1024**3, "media": "nvme", "protected": False, "in_use": False, "reasons": [], "partitions": []},
        ]
        all_disks = [os_disk, *blank_disks]

        with patch.object(sm.shutil, "which", side_effect=lambda c: f"/usr/sbin/{c}"):
            with self.assertRaises(sm.StorageError) as prot:
                sm.apply_disk_partition_plan(
                    "/dev/nvme0n1",
                    partitions=[{"role": "lvm", "size": "remaining"}],
                    dry_run=True,
                    disks=all_disks,
                )
            self.assertEqual(prot.exception.code, "PROTECTED_DEVICE")

            with self.assertRaises(sm.StorageError) as ov:
                sm.apply_disk_partition_plan(
                    "/dev/nvme1n1",
                    partitions=[{"role": "lvm", "size": "600G"}, {"role": "ext4", "size": "remaining"}],
                    dry_run=True,
                    disks=all_disks,
                )
            self.assertEqual(ov.exception.code, "VALIDATION_ERROR")

            split_plan = sm.apply_disk_partition_plan(
                "/dev/nvme1n1",
                table_type="gpt",
                partitions=[
                    {"role": "lvm", "size": "200G"},
                    {"role": "ext4", "size": "remaining", "label": "SteamStage"},
                ],
                dry_run=True,
                disks=all_disks,
            )
            self.assertIn("pvcreate -y /dev/nvme1n1p1", split_plan["commands"])
            self.assertIn("mkfs.ext4 -F -L SteamStage /dev/nvme1n1p2", split_plan["commands"])

            # RAID6 minimum 5 PVs validation, and RAID1 3-way mirror (-m 2)
            with self.assertRaises(sm.StorageError) as r6_err:
                sm.setup_raid_lvm_stack(
                    "vg_test",
                    devices=["/dev/sdb", "/dev/sdc", "/dev/sdd", "/dev/sde"],
                    raid_type="raid6",
                    dry_run=True,
                    disks=all_disks,
                    pvs=[],
                    vgs=[],
                    lvs=[],
                )
            self.assertEqual(r6_err.exception.code, "VALIDATION_ERROR")

            r1_plan = sm.setup_raid_lvm_stack(
                "vg_mir",
                devices=["/dev/sdb", "/dev/sdc", "/dev/sdd"],
                raid_type="raid1",
                mirrors=2,
                layout="direct_lv",
                dry_run=True,
                disks=all_disks,
                pvs=[],
                vgs=[],
                lvs=[],
            )
            self.assertIn("--type raid1 -m 2", "\n".join(r1_plan["commands"]))

            # All-in-one RAID5 + spare LVs (Jellyfin, Torrents) + NVMe cache + ext4 staging on shared NVMe PV
            with tempfile.TemporaryDirectory() as td:
                env_p = Path(td) / ".env"
                env_p.write_text("NAS_MOUNT_DIR=/mnt/game_master\n", encoding="utf-8")
                wiz = sm.setup_raid_lvm_stack(
                    "vg_nas",
                    devices=["/dev/sdb", "/dev/sdc", "/dev/sdd"],
                    raid_type="raid5",
                    layout="thinpool_master",
                    pool_name="thinpool_game",
                    pool_size="60%FREE",
                    lv_name="lv_game_master",
                    lv_size="2T",
                    filesystem="gpt-ntfs",
                    cache_config={
                        "fast_device": "/dev/nvme1n1",
                        "cache_size": "70%PVS",
                        "cache_mode": "writethrough",
                        "wipe_signatures": True,
                    },
                    extra_volumes=[
                        {
                            "lv_name": "lv_jellyfin",
                            "size": "1T",
                            "raid_type": "raid5",
                            "filesystem": "ext4",
                            "mount_point": "/mnt/jellyfin",
                        },
                        {
                            "lv_name": "lv_torrents",
                            "size": "300G",
                            "raid_type": "linear",
                            "filesystem": "ext4",
                            "mount_point": "/mnt/torrents",
                        },
                    ],
                    staging_config={
                        "source_kind": "vg_lv",
                        "lv_name": "lv_steam_staging",
                        "lv_size": "80G",
                        "pv_devices": ["/dev/nvme1n1"],
                        "mount_point": "/mnt/steam-staging",
                    },
                    save_env_paths=True,
                    env_file=env_p,
                    dry_run=True,
                    disks=all_disks,
                    pvs=[],
                    vgs=[],
                    lvs=[],
                )
            joined = "\n".join(wiz["commands"])
            self.assertIn("vgcreate -y vg_nas /dev/sdb /dev/sdc /dev/sdd", joined)
            self.assertIn("-n lv_jellyfin vg_nas /dev/sdb /dev/sdc /dev/sdd", joined)
            self.assertIn("-n lv_torrents vg_nas /dev/sdb /dev/sdc /dev/sdd", joined)
            self.assertIn("vgextend -y vg_nas /dev/nvme1n1", joined)
            self.assertIn("--type cache --cachevol vg_nas/cache_thinpool_game", joined)
            self.assertIn("-n lv_steam_staging vg_nas /dev/nvme1n1", joined)
            self.assertIn("mount -t ext4 -o noatime /dev/vg_nas/lv_jellyfin /mnt/jellyfin", joined)
            self.assertIn("mount -t ext4 -o noatime /dev/vg_nas/lv_steam_staging /mnt/steam-staging", joined)

    def test_cache_thinpool_fallback_staging_unmount_and_pool_cached_rollup(self) -> None:
        # 1. query_lvs rolls up pool_cached onto thin LVs
        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/lvs"),
            patch.object(nc, "run_capture", return_value=_cp(0, SAMPLE_LVS_JSON)),
        ):
            lvs = sm.query_lvs()
        master = next(l for l in lvs if l["lv_name"] == "lv_game_master")
        self.assertTrue(master["pool_cached"])
        self.assertEqual(master["pool_cache"]["mode"], "writethrough")

        # 2. attach_lvm_cache falls back cleanly to <vg>/<pool>_tdata on older lvm2
        seen_cmds: list[list[str]] = []

        def fake_cache_run(cmd, env=None, timeout=None, stdin_text=None):
            seen_cmds.append(list(cmd))
            if cmd[0] == "lvconvert" and cmd[-1] == "vg_raid0/thinpool_game" and "--cachevol" in cmd:
                return _cp(5, "", "Command on LV vg_raid0/thinpool_game does not accept --cachevol")
            return _cp(0, "")

        with (
            patch.object(sm.shutil, "which", side_effect=lambda c: f"/usr/sbin/{c}"),
            patch.object(nc, "run_capture", side_effect=fake_cache_run),
            patch.object(nc, "udev_settle"),
        ):
            res = sm.attach_lvm_cache(
                "vg_raid0",
                "thinpool_game",
                "/dev/nvme0n1p3",
                cache_size="50G",
                dry_run=False,
                disks=[{"name": "/dev/nvme0n1", "protected": True, "partitions": [{"name": "/dev/nvme0n1p3", "protected": False, "in_use": False, "reasons": []}]}],
                pvs=[],
                lvs=[{"vg_name": "vg_raid0", "lv_name": "thinpool_game", "dev_path": "/dev/vg_raid0/thinpool_game", "role": "thin-pool", "cached": False, "is_active": True, "is_open": False}],
            )
        self.assertEqual(res["cache_lv"], "cache_thinpool_game")
        self.assertTrue(any(c[0] == "lvconvert" and c[-1] == "vg_raid0/thinpool_game_tdata" for c in seen_cmds))

        # 3. setup_steam_staging_volume blocks protected OS partition even when no-format is set
        os_disks = [
            {
                "name": "/dev/sda",
                "protected": True,
                "partitions": [{"name": "/dev/sda1", "protected": True, "in_use": True, "reasons": ["System mount (/)"]}],
            }
        ]
        with self.assertRaises(sm.StorageError) as st_prot:
            sm.setup_steam_staging_volume(
                source_kind="partition",
                device="/dev/sda1",
                format_ext4=False,
                mount_point="/mnt/steam-staging",
                dry_run=True,
                disks=os_disks,
            )
        self.assertEqual(st_prot.exception.code, "PROTECTED_DEVICE")

        # 4. unmount_host_filesystem blocks system mount '/' and removes entry from temp fstab
        with tempfile.TemporaryDirectory() as td:
            fstab = Path(td) / "fstab"
            fstab.write_text("UUID=abc\t/mnt/steam-staging\text4\tdefaults,nofail\t0\t2\n", encoding="utf-8")
            with patch.object(
                sm,
                "parse_proc_mounts",
                return_value=[
                    {"device": "/dev/sda1", "mountpoint": "/", "fstype": "ext4", "options": "rw"},
                    {"device": "/dev/loop0", "mountpoint": "/snap/core/current", "fstype": "squashfs", "options": "ro"},
                    {"device": "/dev/vg_raid0/lv_steam_staging", "mountpoint": "/mnt/steam-staging", "fstype": "ext4", "options": "rw"},
                ],
            ):
                with self.assertRaises(sm.StorageError) as um_root:
                    sm.unmount_host_filesystem("/", dry_run=True, fstab_path=fstab)
                self.assertIn(um_root.exception.code, {"VALIDATION_ERROR", "PROTECTED_DEVICE"})

                with self.assertRaises(sm.StorageError) as um_sys:
                    sm.unmount_host_filesystem("/snap/core/current", dry_run=True, fstab_path=fstab)
                self.assertEqual(um_sys.exception.code, "PROTECTED_DEVICE")

                with (
                    patch.object(sm.shutil, "which", return_value="/bin/umount"),
                    patch.object(nc, "run_capture", return_value=_cp(0, "")),
                    patch.object(nc, "udev_settle"),
                ):
                    um_res = sm.unmount_host_filesystem(
                        "/mnt/steam-staging",
                        remove_fstab=True,
                        dry_run=False,
                        fstab_path=fstab,
                    )
                self.assertFalse(um_res["dry_run"])
                self.assertNotIn("/mnt/steam-staging", fstab.read_text(encoding="utf-8"))

    def test_mulberry_md_member_no_false_free_space_and_incus_pool_mount(self) -> None:
        # Mirrors real host 192.168.1.200: sda (OS + sda4 cache PV + 25.8G free), sdb..sde (active md0 -> vg_raid0 -> lv_media mounted at /mnt/media/hdd and /var/lib/incus/storage-pools/hdd-pool)
        self.assertFalse(sm._is_protected_mount("/var/lib/incus/storage-pools/hdd-pool"))
        self.assertFalse(sm._is_protected_mount("/var/snap/lxd/common/lxd/storage-pools/default"))
        for os_mp in ("/", "/boot", "/boot/efi", "/var", "/var/log", "/var/lib/incus", "[SWAP]", "/snap/core/current"):
            self.assertTrue(sm._is_protected_mount(os_mp), os_mp)

        gib = 1024**3
        mulberry_lsblk = json.dumps(
            {
                "blockdevices": [
                    {
                        "name": "/dev/sda",
                        "kname": "sda",
                        "type": "disk",
                        "size": 233 * gib,
                        "pttype": "gpt",
                        "rota": False,
                        "tran": "sata",
                        "children": [
                            {"name": "/dev/sda1", "kname": "sda1", "type": "part", "partn": 1, "size": 1 * gib, "fstype": "vfat", "mountpoints": ["/boot/efi"]},
                            {"name": "/dev/sda2", "kname": "sda2", "type": "part", "partn": 2, "size": 70 * gib, "fstype": "ext4", "mountpoints": ["/"]},
                            {"name": "/dev/sda3", "kname": "sda3", "type": "part", "partn": 3, "size": 16 * gib, "fstype": "swap", "mountpoints": ["[SWAP]"]},
                            {
                                "name": "/dev/sda4",
                                "kname": "sda4",
                                "type": "part",
                                "partn": 4,
                                "size": 120 * gib,
                                "fstype": "LVM2_member",
                                "children": [{"name": "/dev/mapper/vg_raid0-lv_ssd_cache_cvol", "kname": "dm-0", "type": "lvm", "size": 120 * gib, "mountpoints": []}],
                            },
                        ],
                    },
                    {
                        "name": "/dev/sdb",
                        "kname": "sdb",
                        "type": "disk",
                        "size": 466 * gib,
                        "rota": True,
                        "tran": "sata",
                        "fstype": "linux_raid_member",
                        "children": [
                            {
                                "name": "/dev/md0",
                                "kname": "md0",
                                "type": "raid0",
                                "size": 2794 * gib,
                                "fstype": "LVM2_member",
                                "children": [
                                    {
                                        "name": "/dev/mapper/vg_raid0-lv_media",
                                        "kname": "dm-1",
                                        "type": "lvm",
                                        "size": 994 * gib,
                                        "fstype": "ext4",
                                        "mountpoints": ["/var/lib/incus/storage-pools/hdd-pool", "/mnt/media/hdd"],
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "name": "/dev/sdc",
                        "kname": "sdc",
                        "type": "disk",
                        "size": 931 * gib,
                        "rota": True,
                        "tran": "sata",
                        "fstype": "linux_raid_member",
                        "children": [{"name": "/dev/md0", "kname": "md0", "type": "raid0", "size": 2794 * gib, "fstype": "LVM2_member"}],
                    },
                ]
            }
        )
        pvs_json = json.dumps(
            {
                "report": [
                    {
                        "pv": [
                            {"pv_name": "/dev/md0", "vg_name": "vg_raid0", "pv_size": str(2794 * gib), "pv_free": "0", "pv_used": str(2794 * gib), "dev_size": str(2794 * gib), "pv_attr": "a--"},
                            {"pv_name": "/dev/sda4", "vg_name": "vg_raid0", "pv_size": str(120 * gib), "pv_free": "0", "pv_used": str(120 * gib), "dev_size": str(120 * gib), "pv_attr": "a--"},
                        ]
                    }
                ]
            }
        )
        vgs_json = json.dumps({"report": [{"vg": [{"vg_name": "vg_raid0", "vg_size": str(2914 * gib), "vg_free": "0", "pv_count": "2", "lv_count": "2", "snap_count": "0", "vg_attr": "wz--n-", "vg_extent_size": "4194304"}]}]})
        lvs_json = json.dumps(
            {
                "report": [
                    {
                        "lv": [
                            {"lv_name": "lv_media", "vg_name": "vg_raid0", "lv_size": str(994 * gib), "lv_attr": "-wi-ao----", "segtype": "linear"},
                        ]
                    }
                ]
            }
        )
        mdstat = self.tmp_path / "mdstat"
        mdstat.write_text("md0 : active raid0 sdc[1] sdb[0]\n      2929891328 blocks super 1.2 512k chunks\n", encoding="utf-8")
        proc_mounts = [
            {"device": "/dev/sda2", "mountpoint": "/", "fstype": "ext4", "options": "rw"},
            {"device": "/dev/mapper/vg_raid0-lv_media", "mountpoint": "/mnt/media/hdd", "fstype": "ext4", "options": "rw"},
            {"device": "/dev/mapper/vg_raid0-lv_media", "mountpoint": "/var/lib/incus/storage-pools/hdd-pool", "fstype": "ext4", "options": "rw"},
        ]

        def fake_run(cmd: list[str], env=None, timeout=None):
            if cmd[0] == "lsblk":
                return _cp(0, mulberry_lsblk)
            if cmd[0] == "pvs":
                return _cp(0, pvs_json)
            if cmd[0] == "vgs":
                return _cp(0, vgs_json)
            if cmd[0] == "lvs":
                return _cp(0, lvs_json)
            if cmd[0] == "sfdisk":
                return _cp(1, "")
            if cmd[0] == "mdadm":
                return _cp(0, "Version : 1.2\nRaid Level : raid0\nArray Size : 2929891328\nRaid Devices : 2\nTotal Devices : 2\nState : clean\nActive Devices : 2\nChunk Size : 512K\nUUID : abc:def\nNumber Major Minor RaidDevice State\n0 8 16 0 active sync /dev/sdb\n1 8 32 1 active sync /dev/sdc\n")
            return _cp(0, "")

        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"),
            patch.object(nc, "run_capture", side_effect=fake_run),
            patch.object(sm, "parse_proc_mounts", return_value=proc_mounts),
            patch.object(nc, "find_mounted_children", return_value=[]),
        ):
            inv = sm.collect_storage_inventory(fstab_path=self.tmp_path / "fstab", mdstat_path=mdstat)

        by_name = {d["name"]: d for d in inv["disks"]}
        self.assertTrue(by_name["/dev/sda"]["protected"])
        self.assertFalse(by_name["/dev/sda"]["can_add_partition"])
        self.assertFalse(by_name["/dev/sda"]["can_delete_ptable"])

        # sdb/sdc are raw mdraid members with NO partition table -> must NOT advertise can_add_partition
        # and Incus pool bind mount must NOT mark them OS Protected!
        for md_disk in ("/dev/sdb", "/dev/sdc"):
            d = by_name[md_disk]
            self.assertFalse(d["can_add_partition"], md_disk)
            self.assertEqual(d["unallocated_bytes"], 0, md_disk)
            self.assertFalse(d["protected"], md_disk)
            self.assertTrue(d["in_use"], md_disk)
            self.assertEqual(d["md_array"], "/dev/md0", md_disk)
            self.assertEqual(d["raid_member_kind"], "mdraid", md_disk)
            self.assertTrue(d["can_delete_ptable"], md_disk)

        self.assertFalse(inv["vgs"][0]["protected"])
        self.assertEqual(len(inv["md_arrays"]), 1)
        self.assertEqual(inv["md_arrays"][0]["name"], "/dev/md0")
        self.assertFalse(inv["md_arrays"][0]["protected"])
        incus_mounts = [m for m in inv["host_mounts"] if m["mountpoint"] == "/var/lib/incus/storage-pools/hdd-pool"]
        self.assertEqual(len(incus_mounts), 1)
        self.assertTrue(incus_mounts[0]["is_incus_pool"])

    def test_mdadm_discovery_nested_create_manage_and_delete(self) -> None:
        mdstat = self.tmp_path / "mdstat"
        mdstat.write_text(
            "Personalities : [raid0] [raid5] [raid6]\n"
            "md0 : active raid0 sdb[0] sdc[1]\n"
            "      1000000 blocks super 1.2 512k chunks\n"
            "md1 : active raid0 sdd[0] sde[1]\n"
            "      1000000 blocks super 1.2 512k chunks\n"
            "md2 : active raid1 md0[0] md1[1]\n"
            "      999000 blocks super 1.2 [2/2] [UU]\n"
            "      [=====>...............]  check = 25.0% (1000/4000)\n",
            encoding="utf-8",
        )
        parsed = sm.parse_proc_mdstat(mdstat)
        self.assertEqual(parsed["md0"]["chunk_kb"], 512)
        self.assertEqual([m["device"] for m in parsed["md2"]["members"]], ["/dev/md0", "/dev/md1"])
        self.assertEqual(parsed["md2"]["sync_action"], "check")
        self.assertEqual(parsed["md2"]["sync_percent"], 25.0)

        with (
            patch.object(sm.shutil, "which", return_value=None),
            patch.object(sm, "parse_proc_mounts", return_value=[]),
        ):
            mds = sm.query_md_arrays(pvs=[], disks=[], lsblk_nodes=[], mdstat_path=mdstat)
        md_by_name = {m["name"]: m for m in mds}
        self.assertTrue(md_by_name["/dev/md0"]["is_nested_member"])
        self.assertEqual(md_by_name["/dev/md0"]["parent_md_array"], "/dev/md2")
        self.assertFalse(md_by_name["/dev/md0"]["can_delete"])
        self.assertFalse(md_by_name["/dev/md0"]["can_use_as_raid_member"])
        self.assertTrue(md_by_name["/dev/md2"]["has_nested_members"])
        self.assertTrue(md_by_name["/dev/md2"]["can_use_as_raid_member"])

        # Reject deleting md0 while nested in md2
        with self.assertRaises(sm.StorageError) as nested_err:
            sm.delete_md_array("/dev/md0", dry_run=True, disks=[], pvs=[], vgs=[], lvs=[], md_arrays=mds)
        self.assertEqual(nested_err.exception.code, "DEVICE_BUSY")

        # Test creating nested RAID array from two idle arrays md10 + md11 -> md12, with upper LVM thinpool
        idle_mds = [
            {"name": "/dev/md10", "kname": "md10", "raid_level": "raid0", "members": [{"device": "/dev/sdb"}, {"device": "/dev/sdc"}], "protected": False, "in_use": False, "is_nested_member": False, "is_pv": False, "vg_name": "", "reasons": [], "mounts": [], "system_mounts": []},
            {"name": "/dev/md11", "kname": "md11", "raid_level": "raid0", "members": [{"device": "/dev/sdd"}, {"device": "/dev/sde"}], "protected": False, "in_use": False, "is_nested_member": False, "is_pv": False, "vg_name": "", "reasons": [], "mounts": [], "system_mounts": []},
        ]
        idle_disks = [
            {"name": f"/dev/{k}", "protected": False, "in_use": True, "reasons": [], "partitions": [], "size_bytes": 10**12}
            for k in ("sdb", "sdc", "sdd", "sde")
        ] + [
            {"name": "/dev/sdh", "protected": False, "in_use": False, "reasons": [], "partitions": [], "size_bytes": 10**12},
            {"name": "/dev/sdi", "protected": False, "in_use": False, "reasons": [], "partitions": [], "size_bytes": 10**12},
            {"name": "/dev/sdj", "protected": False, "in_use": False, "reasons": [], "partitions": [], "size_bytes": 10**12},
            {"name": "/dev/sdk", "protected": False, "in_use": False, "reasons": [], "partitions": [], "size_bytes": 10**12},
        ]

        # Reject overlapping md10 + its own member /dev/sdb
        idle_disks_overlap = [
            {**d, "in_use": False} if d["name"] == "/dev/sdb" else d for d in idle_disks
        ]
        with self.assertRaises(sm.StorageError) as ov_err:
            sm.create_md_array("md12", ["/dev/md10", "/dev/sdb"], raid_level="raid1", dry_run=True, disks=idle_disks_overlap, pvs=[], vgs=[], lvs=[], md_arrays=idle_mds)
        self.assertEqual(ov_err.exception.code, "VALIDATION_ERROR")

        # 4-disk mdadm RAID 6 dry-run preview
        with patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"):
            r6_plan = sm.create_md_array(
                "md5",
                ["/dev/sdh", "/dev/sdi", "/dev/sdj", "/dev/sdk"],
                raid_level="raid6",
                chunk_kb=256,
                dry_run=True,
                disks=idle_disks,
                pvs=[],
                vgs=[],
                lvs=[],
                md_arrays=idle_mds,
            )
        self.assertEqual(r6_plan["md_device"], "/dev/md5")
        self.assertTrue(any("--level=raid6" in c and "--raid-devices=4" in c for c in r6_plan["commands"]))

        # Nested md10 + md11 -> md12 + LVM thinpool_master dry-run
        with patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"):
            nest_plan = sm.create_md_array(
                "md12",
                ["/dev/md10", "/dev/md11"],
                raid_level="raid1",
                lvm_layout="thinpool_master",
                lvm_vg_name="vg_nested",
                pool_name="thinpool_game",
                pool_size="90%FREE",
                lv_name="lv_game_master",
                lv_size="2T",
                dry_run=True,
                disks=idle_disks,
                pvs=[],
                vgs=[],
                lvs=[],
                md_arrays=idle_mds,
            )
        self.assertTrue(nest_plan["nested"])
        joined_nest = "\n".join(nest_plan["commands"])
        self.assertIn("mdadm --create /dev/md12 --level=raid1 --raid-devices=2", joined_nest)
        self.assertIn("vgcreate -y vg_nested /dev/md12", joined_nest)
        self.assertIn("mkfs.ntfs -Q -F", joined_nest)

        # Nested md10 + md11 directly into LVM RAID0 VG
        with patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"):
            lvm_on_md = sm.setup_raid_lvm_stack(
                "vg_md_lvm",
                devices=["/dev/md10", "/dev/md11"],
                raid_type="raid0",
                dry_run=True,
                disks=idle_disks,
                pvs=[],
                vgs=[],
                lvs=[],
                md_arrays=idle_mds,
            )
        self.assertIn("vgcreate -y vg_md_lvm /dev/md10 /dev/md11", lvm_on_md["commands"])

        # Execution test of create_md_array + atomic mdadm.conf + delete_md_array
        conf_file = self.tmp_path / "mdadm.conf"
        conf_file.write_text("# header\n", encoding="utf-8")
        exec_cmds: list[list[str]] = []

        def fake_exec(cmd: list[str], env=None, timeout=None):
            exec_cmds.append(list(cmd))
            if cmd[:3] == ["mdadm", "--detail", "--brief"]:
                return _cp(0, "ARRAY /dev/md5 metadata=1.2 UUID=1111:2222:3333:4444\n")
            return _cp(0, "")

        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"),
            patch.object(nc, "run_capture", side_effect=fake_exec),
            patch.object(nc, "udev_settle"),
        ):
            res_c = sm.create_md_array(
                "md5",
                ["/dev/sdh", "/dev/sdi", "/dev/sdj", "/dev/sdk"],
                raid_level="raid5",
                mdadm_conf_path=conf_file,
                dry_run=False,
                disks=idle_disks,
                pvs=[],
                vgs=[],
                lvs=[],
                md_arrays=[],
            )
        self.assertFalse(res_c["dry_run"])
        self.assertIn("ARRAY /dev/md5 metadata=1.2 UUID=1111:2222:3333:4444", conf_file.read_text(encoding="utf-8"))

        # manage_md_array (add spare, fail, remove, grow, scrub; reject raid0 fail/scrub)
        md_r5 = [
            {
                "name": "/dev/md5",
                "kname": "md5",
                "raid_level": "raid5",
                "state": "clean",
                "raid_devices": 3,
                "active_devices": 3,
                "total_devices": 4,
                "uuid": "1111:2222:3333:4444",
                "members": [
                    {"device": "/dev/sdh", "is_spare": False, "is_faulty": False},
                    {"device": "/dev/sdi", "is_spare": False, "is_faulty": False},
                    {"device": "/dev/sdj", "is_spare": False, "is_faulty": False},
                    {"device": "/dev/sdk", "is_spare": True, "is_faulty": False},
                ],
                "protected": False,
            }
        ]
        add_disks = [
            *idle_disks,
            {"name": "/dev/sdl", "protected": False, "in_use": True, "partitions": [{"name": "/dev/sdl1", "protected": False, "in_use": False}]},
        ]
        # Adding a partition of an existing member (/dev/sdj2) is rejected; adding unused /dev/sdl1 succeeds
        with self.assertRaises(sm.StorageError):
            sm.manage_md_array(
                "/dev/md5",
                action="add_device",
                member_device="/dev/sdj2",
                dry_run=True,
                disks=[{"name": "/dev/sdj", "protected": False, "in_use": True, "partitions": [{"name": "/dev/sdj2", "protected": False, "in_use": False}]}],
                md_arrays=md_r5,
            )
        add_res = sm.manage_md_array("/dev/md5", action="add_device", member_device="/dev/sdl1", dry_run=True, disks=add_disks, md_arrays=md_r5)
        self.assertEqual(add_res["commands"][-1], "mdadm --manage /dev/md5 --add /dev/sdl1")
        rm_res = sm.manage_md_array("/dev/md5", action="remove_member", member_device="/dev/sdk", dry_run=True, disks=idle_disks, md_arrays=md_r5)
        self.assertEqual(rm_res["commands"][0], "mdadm --manage /dev/md5 --remove /dev/sdk")
        grow_res = sm.manage_md_array("/dev/md5", action="grow", raid_devices=4, dry_run=True, disks=idle_disks, md_arrays=md_r5)
        self.assertEqual(grow_res["commands"][0], "mdadm --grow /dev/md5 --raid-devices=4")
        scrub_res = sm.manage_md_array("/dev/md5", action="scrub", dry_run=True, disks=idle_disks, md_arrays=md_r5)
        self.assertIn("/sys/block/md5/md/sync_action", scrub_res["commands"][0])

        with self.assertRaises(sm.StorageError):
            sm.manage_md_array("/dev/md10", action="scrub", dry_run=True, disks=idle_disks, md_arrays=idle_mds)

        # delete_md_array removes ARRAY from conf and zeros member superblocks
        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"),
            patch.object(nc, "run_capture", return_value=_cp(0, "")),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch.object(sm, "parse_proc_mounts", return_value=[]),
            patch.object(nc, "udev_settle"),
        ):
            del_md = sm.delete_md_array("/dev/md5", mdadm_conf_path=conf_file, dry_run=False, disks=idle_disks, pvs=[], vgs=[], lvs=[], md_arrays=md_r5)
        self.assertEqual(del_md["zeroed_members"], ["/dev/sdh", "/dev/sdi", "/dev/sdj", "/dev/sdk"])
        self.assertNotIn("/dev/md5", conf_file.read_text(encoding="utf-8"))

    def test_delete_disk_partition_table_all_cases(self) -> None:
        disks = [
            {"name": "/dev/sda", "protected": True, "in_use": True, "reasons": ["OS/system mount (/)"], "partitions": [{"name": "/dev/sda1", "protected": True, "in_use": True}]},
            {"name": "/dev/sdx", "protected": False, "in_use": False, "pttype": "gpt", "reasons": [], "partitions": [{"name": "/dev/sdx1", "protected": False, "in_use": False}]},
            {"name": "/dev/sdb", "protected": False, "in_use": True, "fstype": "linux_raid_member", "reasons": [], "partitions": []},
            {"name": "/dev/sde", "protected": False, "in_use": True, "fstype": "linux_raid_member", "reasons": [], "partitions": []},
            {"name": "/dev/sdh", "protected": False, "in_use": True, "reasons": [], "partitions": [{"name": "/dev/sdh1", "protected": False, "in_use": True}]},
        ]
        md_arrays = [
            {"name": "/dev/md0", "kname": "md0", "raid_level": "raid0", "raid_devices": 2, "active_devices": 2, "members": [{"device": "/dev/sdb", "is_spare": False, "is_faulty": False}, {"device": "/dev/sdc", "is_spare": False, "is_faulty": False}], "protected": False, "vg_name": "", "is_pv": False, "is_nested_member": False, "mounts": [], "system_mounts": []},
            {"name": "/dev/md1", "kname": "md1", "raid_level": "raid5", "raid_devices": 3, "active_devices": 3, "members": [{"device": "/dev/sde", "is_spare": False, "is_faulty": False}, {"device": "/dev/sdf", "is_spare": False, "is_faulty": False}, {"device": "/dev/sdg", "is_spare": False, "is_faulty": False}], "protected": False, "vg_name": "", "is_pv": False, "is_nested_member": False, "mounts": [], "system_mounts": []},
        ]
        pvs = [
            {"pv_name": "/dev/sdh1", "vg_name": "vg_games", "pv_used_bytes": 500_000_000_000, "pv_size_bytes": 10**12, "pv_free_bytes": 500_000_000_000},
        ]
        vgs = [{"vg_name": "vg_games", "pv_count": 1, "lv_count": 1}]
        lvs = [{"vg_name": "vg_games", "lv_name": "lv_master", "dev_path": "/dev/vg_games/lv_master", "role": "thick", "is_open": False, "cached": False}]

        # 1. OS disk is always blocked
        with self.assertRaises(sm.StorageError) as os_dpt:
            sm.delete_disk_partition_table("/dev/sda", detach_raid_member=True, force_stop_array=True, dry_run=True, disks=disks, pvs=pvs, vgs=vgs, lvs=lvs, md_arrays=md_arrays)
        self.assertEqual(os_dpt.exception.code, "PROTECTED_DEVICE")

        # 2. Unused partitioned disk wipes partition + whole disk + sgdisk + partprobe
        with patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"):
            unused_plan = sm.delete_disk_partition_table("/dev/sdx", dry_run=True, disks=disks, pvs=pvs, vgs=vgs, lvs=lvs, md_arrays=md_arrays)
        self.assertIn("wipefs -a /dev/sdx1", unused_plan["commands"])
        self.assertIn("wipefs -a /dev/sdx", unused_plan["commands"])
        self.assertIn("sgdisk --zap-all /dev/sdx", unused_plan["commands"])

        # 3. Redundant RAID 5 member detaches cleanly with --fail + --remove + --zero-superblock without stopping array
        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"),
            patch.object(sm, "parse_proc_mounts", return_value=[]),
            patch.object(nc, "find_mounted_children", return_value=[]),
        ):
            r5_mem = sm.delete_disk_partition_table("/dev/sde", detach_raid_member=True, dry_run=True, disks=disks, pvs=pvs, vgs=vgs, lvs=lvs, md_arrays=md_arrays)
        self.assertIn("mdadm --manage /dev/md1 --fail /dev/sde", r5_mem["commands"])
        self.assertIn("mdadm --manage /dev/md1 --remove /dev/sde", r5_mem["commands"])
        self.assertEqual(r5_mem["stopped_md_arrays"], [])

        # 4. Non-redundant RAID 0 member requires force_stop_array=True, then tears down md0 + wipes sdb
        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"),
            patch.object(sm, "parse_proc_mounts", return_value=[]),
            patch.object(nc, "find_mounted_children", return_value=[]),
        ):
            with self.assertRaises(sm.StorageError) as r0_need_force:
                sm.delete_disk_partition_table("/dev/sdb", detach_raid_member=True, force_stop_array=False, dry_run=True, disks=disks, pvs=pvs, vgs=vgs, lvs=lvs, md_arrays=md_arrays)
            self.assertEqual(r0_need_force.exception.code, "RAID_ARRAY_DESTRUCTIVE")

            r0_stop = sm.delete_disk_partition_table("/dev/sdb", detach_raid_member=True, force_stop_array=True, dry_run=True, disks=disks, pvs=pvs, vgs=vgs, lvs=lvs, md_arrays=md_arrays)
        self.assertEqual(r0_stop["stopped_md_arrays"], ["/dev/md0"])
        self.assertIn("mdadm --stop /dev/md0", r0_stop["commands"])

        # 5. Allocated LVM VG/RAID member requires force_stop_array=True, then deletes VG + wipes partition & disk
        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"),
            patch.object(sm, "parse_proc_mounts", return_value=[]),
            patch.object(nc, "find_mounted_children", return_value=[]),
        ):
            with self.assertRaises(sm.StorageError) as lv_need_force:
                sm.delete_disk_partition_table("/dev/sdh", detach_raid_member=True, force_stop_array=False, dry_run=True, disks=disks, pvs=pvs, vgs=vgs, lvs=lvs, md_arrays=md_arrays)
            self.assertEqual(lv_need_force.exception.code, "LVM_VG_DESTRUCTIVE")

            lv_stop = sm.delete_disk_partition_table("/dev/sdh", detach_raid_member=True, force_stop_array=True, dry_run=True, disks=disks, pvs=pvs, vgs=vgs, lvs=lvs, md_arrays=md_arrays)
        self.assertEqual(lv_stop["removed_vgs"], ["vg_games"])
        self.assertIn("vgremove -y vg_games", lv_stop["commands"])
        self.assertIn("sgdisk --zap-all /dev/sdh", lv_stop["commands"])

    def test_create_raid5_lv_fragmented_pv_seed_and_extend_fallback(self) -> None:
        extent = 4 * 1024 * 1024
        pvs = [
            {"pv_name": "/dev/md0", "vg_name": "vg_raid0", "pv_size_bytes": 931 * 1024**3, "pv_free_bytes": 39682 * extent},
            {"pv_name": "/dev/sda4", "vg_name": "vg_raid0", "pv_size_bytes": 120 * 1024**3, "pv_free_bytes": 0},
            {"pv_name": "/dev/sdc", "vg_name": "vg_raid0", "pv_size_bytes": 931 * 1024**3, "pv_free_bytes": 40012 * extent},
            {"pv_name": "/dev/sde", "vg_name": "vg_raid0", "pv_size_bytes": 931 * 1024**3, "pv_free_bytes": 40268 * extent},
            {"pv_name": "/dev/sdf", "vg_name": "vg_raid0", "pv_size_bytes": 931 * 1024**3, "pv_free_bytes": 40268 * extent},
        ]
        vgs = [
            {
                "vg_name": "vg_raid0",
                "pv_count": 5,
                "lv_count": 3,
                "extent_size_bytes": extent,
                "vg_free_bytes": sum(p["pv_free_bytes"] for p in pvs),
            }
        ]
        selected = ["/dev/md0", "/dev/sdc", "/dev/sde", "/dev/sdf"]

        calls: list[list[str]] = []
        sync_polls = iter(["  50.00\n", " 100.00\n"])

        def fake_run_capture(cmd: list[str], timeout: int = 120):
            calls.append(list(cmd))
            if cmd[0] == "lvcreate" and "-l" in cmd and cmd[cmd.index("-l") + 1] == "107136":
                return _cp(
                    5,
                    "",
                    "  LV vg_raid0/lv_media_rimage_3 using PV /dev/md0 is not redundant.\n"
                    "  Insufficient suitable allocatable extents for logical volume vg_raid0/lv_media\n",
                )
            if cmd[0] == "lvs":
                return _cp(0, next(sync_polls, " 100.00\n"))
            return _cp(0, "")

        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"),
            patch.object(nc, "run_capture", side_effect=fake_run_capture),
            patch.object(nc, "udev_settle"),
            patch.object(sm.time, "sleep"),
        ):
            res = sm.create_lvm_volume(
                "vg_raid0",
                "lv_media",
                kind="thick",
                size="90%FREE",
                raid_type="raid5",
                pv_devices=selected,
                filesystem="none",
                dry_run=False,
                pvs=pvs,
                vgs=vgs,
                lvs=[],
            )

        self.assertEqual(
            calls[0],
            ["lvcreate", "-y", "--type", "raid5", "-i", "3", "-l", "107136", "-n", "lv_media", "vg_raid0", *selected],
        )
        self.assertEqual(
            calls[1],
            ["lvcreate", "-y", "--type", "raid5", "-i", "3", "-l", "3", "-n", "lv_media", "vg_raid0", *selected],
        )
        self.assertEqual(calls[2][0], "lvs")
        self.assertEqual(calls[3][0], "lvs")
        self.assertEqual(
            calls[4],
            ["lvextend", "-y", "--alloc", "cling", "-l", "107136", "vg_raid0/lv_media", *selected],
        )
        self.assertEqual(
            res["commands"],
            [
                "lvcreate -y --type raid5 -i 3 -l 3 -n lv_media vg_raid0 /dev/md0 /dev/sdc /dev/sde /dev/sdf",
                "lvextend -y --alloc cling -l 107136 vg_raid0/lv_media /dev/md0 /dev/sdc /dev/sde /dev/sdf",
            ],
        )

        # If lvextend fails after seed creation, the partial seed LV must be removed
        cleanup_calls: list[list[str]] = []

        def fake_fail_extend(cmd: list[str], timeout: int = 120):
            cleanup_calls.append(list(cmd))
            if cmd[0] == "lvcreate" and "-l" in cmd and cmd[cmd.index("-l") + 1] == "107136":
                return _cp(5, "", "LV vg_raid0/lv_media_rimage_3 using PV /dev/md0 is not redundant.")
            if cmd[0] == "lvs":
                return _cp(0, " 100.00\n")
            if cmd[0] == "lvextend":
                return _cp(5, "", "simulated lvextend failure")
            return _cp(0, "")

        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"),
            patch.object(nc, "run_capture", side_effect=fake_fail_extend),
            patch.object(nc, "udev_settle"),
            patch.object(sm.time, "sleep"),
        ):
            with self.assertRaises(sm.StorageError):
                sm.create_lvm_volume(
                    "vg_raid0",
                    "lv_media",
                    kind="thick",
                    size="90%FREE",
                    raid_type="raid5",
                    pv_devices=selected,
                    filesystem="none",
                    dry_run=False,
                    pvs=pvs,
                    vgs=vgs,
                    lvs=[],
                )
        self.assertIn(["lvremove", "-y", "vg_raid0/lv_media"], cleanup_calls)


    def test_md_stale_child_nodes_do_not_hide_idle_array(self) -> None:
        gib = 1024**3
        mdstat = self.tmp_path / "mdstat_stale"
        mdstat.write_text(
            "Personalities : [raid0]\n"
            "md0 : active raid0 sdb[0] sdc[1]\n"
            "      976759808 blocks super 1.2 512k chunks\n",
            encoding="utf-8",
        )

        def make_nodes(child_specs):
            return [
                {
                    "name": "/dev/sdb",
                    "kname": "sdb",
                    "type": "disk",
                    "size": 500 * gib,
                    "fstype": "linux_raid_member",
                    "children": [
                        {
                            "name": "/dev/md0",
                            "kname": "md0",
                            "type": "raid0",
                            "size": 1000 * gib,
                            "fstype": "",
                            "children": child_specs,
                        }
                    ],
                }
            ]

        stale_children = [
            {"name": "/dev/md0p1", "kname": "md0p1", "type": "part", "size": 1 * gib, "fstype": None, "mountpoints": []},
            {"name": "/dev/md0p9", "kname": "md0p9", "type": "part", "size": 1 * gib, "fstype": None, "mountpoints": []},
        ]
        with patch.object(sm.shutil, "which", return_value=None):
            mds = sm.query_md_arrays(
                pvs=[],
                disks=[],
                lsblk_nodes=make_nodes(stale_children),
                proc_mounts=[],
                mdstat_path=mdstat,
            )
        self.assertEqual(len(mds), 1)
        md = mds[0]
        self.assertEqual(md["name"], "/dev/md0")
        self.assertEqual(md["holders"], ["/dev/md0p1", "/dev/md0p9"])
        self.assertEqual(md["active_holders"], [])
        self.assertEqual(md["stale_holders"], ["/dev/md0p1", "/dev/md0p9"])
        self.assertFalse(md["in_use"])
        self.assertFalse(md["protected"])
        self.assertTrue(md["can_use_as_raid_member"])
        self.assertTrue(md["can_pvcreate"])

        # Mounted stale child node must still be considered active/busy
        mounted_children = [
            {"name": "/dev/md0p1", "kname": "md0p1", "type": "part", "size": 1 * gib, "fstype": "ext4", "mountpoints": ["/mnt/old"]},
            {"name": "/dev/md0p9", "kname": "md0p9", "type": "part", "size": 1 * gib, "fstype": None, "mountpoints": []},
        ]
        with patch.object(sm.shutil, "which", return_value=None):
            mounted_mds = sm.query_md_arrays(
                pvs=[],
                disks=[],
                lsblk_nodes=make_nodes(mounted_children),
                proc_mounts=[],
                mdstat_path=mdstat,
            )
        self.assertTrue(mounted_mds[0]["in_use"])
        self.assertIn("/dev/md0p1", mounted_mds[0]["active_holders"])
        self.assertEqual(mounted_mds[0]["stale_holders"], ["/dev/md0p9"])

        # PV signature child node (even without live PV report) must remain busy
        pv_children = [
            {"name": "/dev/md0p1", "kname": "md0p1", "type": "part", "size": 1 * gib, "fstype": "LVM2_member", "mountpoints": []},
        ]
        with patch.object(sm.shutil, "which", return_value=None):
            pv_mds = sm.query_md_arrays(
                pvs=[],
                disks=[],
                lsblk_nodes=make_nodes(pv_children),
                proc_mounts=[],
                mdstat_path=mdstat,
            )
        self.assertTrue(pv_mds[0]["in_use"])
        self.assertEqual(pv_mds[0]["active_holders"], ["/dev/md0p1"])

    def test_lvm_lv_safety_for_zfs_creation(self) -> None:
        lvs = [
            {
                "vg_name": "vg_data",
                "lv_name": "lv_safe",
                "dev_path": "/dev/vg_data/lv_safe",
                "role": "thick",
                "is_active": True,
                "is_open": False,
                "mountpoints": [],
            },
            {
                "vg_name": "vg_data",
                "lv_name": "lv_inactive",
                "dev_path": "/dev/vg_data/lv_inactive",
                "role": "thick",
                "is_active": False,
                "is_open": False,
                "mountpoints": [],
            },
            {
                "vg_name": "vg_data",
                "lv_name": "lv_mounted",
                "dev_path": "/dev/vg_data/lv_mounted",
                "role": "thick",
                "is_active": True,
                "is_open": False,
                "mountpoints": ["/mnt/data"],
            },
            {
                "vg_name": "vg_data",
                "lv_name": "lv_open",
                "dev_path": "/dev/vg_data/lv_open",
                "role": "thick",
                "is_active": True,
                "is_open": True,
                "mountpoints": [],
            },
            {
                "vg_name": "vg_data",
                "lv_name": "tp_data",
                "dev_path": "/dev/vg_data/tp_data",
                "role": "thin-pool",
                "is_active": True,
                "is_open": False,
                "mountpoints": [],
            },
            {
                "vg_name": "vg_os",
                "lv_name": "lv_os",
                "dev_path": "/dev/vg_os/lv_os",
                "role": "thick",
                "is_active": True,
                "is_open": False,
                "mountpoints": [],
            },
        ]
        vgs = [
            {"vg_name": "vg_data", "protected": False, "system_mounts": []},
            {"vg_name": "vg_os", "protected": True, "system_mounts": ["/"]},
        ]
        with patch.object(nc, "find_mounted_children", return_value=[]):
            safe = sm.verify_device_safe_for_destructive_op(
                "/dev/vg_data/lv_safe",
                allow_lvm_lv=True,
                disks=[],
                lvs=lvs,
                vgs=vgs,
            )
            self.assertEqual(safe["kind"], "lv")
            self.assertEqual(safe["device"], "/dev/vg_data/lv_safe")

            expected = {
                "/dev/vg_data/lv_inactive": "DEVICE_BUSY",
                "/dev/vg_data/lv_mounted": "DEVICE_BUSY",
                "/dev/vg_data/lv_open": "DEVICE_BUSY",
                "/dev/vg_data/tp_data": "VALIDATION_ERROR",
                "/dev/vg_os/lv_os": "PROTECTED_DEVICE",
            }
            for dev, code in expected.items():
                with self.assertRaises(sm.StorageError) as ctx:
                    sm.verify_device_safe_for_destructive_op(
                        dev,
                        allow_lvm_lv=True,
                        disks=[],
                        lvs=lvs,
                        vgs=vgs,
                    )
                self.assertEqual(ctx.exception.code, code, dev)

            # Backward compatibility: callers passing only lvs still honor pre-enriched protected flag
            protected_lvs = [
                {
                    "vg_name": "vg_os",
                    "lv_name": "lv_os",
                    "dev_path": "/dev/vg_os/lv_os",
                    "role": "thick",
                    "is_active": True,
                    "protected": True,
                }
            ]
            with self.assertRaises(sm.StorageError) as prot_ctx:
                sm.verify_device_safe_for_destructive_op(
                    "/dev/vg_os/lv_os",
                    allow_lvm_lv=True,
                    disks=[],
                    lvs=protected_lvs,
                )
            self.assertEqual(prot_ctx.exception.code, "PROTECTED_DEVICE")


class TestDiskActivityAndHealth(unittest.TestCase):
    def test_parse_diskstats_and_compute_io_rates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "diskstats"
            p.write_text(
                "   8       0 sda 100 0 2000 50 40 0 800 20 2 100 120\n"
                " 259       0 nvme0n1 500 0 10000 100 200 0 4000 80 0 200 250\n",
                encoding="utf-8",
            )
            s1 = sm.parse_proc_diskstats(p)
            p.write_text(
                "   8       0 sda 200 0 4048 150 90 0 1824 60 3 600 700\n"
                " 259       0 nvme0n1 500 0 10000 100 200 0 4000 80 0 200 250\n",
                encoding="utf-8",
            )
            s2 = sm.parse_proc_diskstats(p)

        rates = sm.compute_disk_io_rates(s1, s2, elapsed_sec=2.0)
        self.assertIn("sda", rates)
        # delta sectors read = 2048 -> 2048 * 512 / 2s = 524288 B/s
        self.assertAlmostEqual(rates["sda"]["read_bytes_per_sec"], 524288.0)
        # delta sectors written = 1024 -> 1024 * 512 / 2s = 262144 B/s
        self.assertAlmostEqual(rates["sda"]["write_bytes_per_sec"], 262144.0)
        self.assertAlmostEqual(rates["sda"]["read_iops"], 50.0)
        self.assertAlmostEqual(rates["sda"]["write_iops"], 25.0)
        self.assertAlmostEqual(rates["sda"]["total_iops"], 75.0)
        self.assertAlmostEqual(rates["sda"]["util_percent"], 25.0)
        self.assertEqual(rates["sda"]["queue_depth"], 3)
        self.assertEqual(rates["nvme0n1"]["total_iops"], 0.0)

    def test_resolve_vg_backing_disks_handles_partitions_and_nested_md(self) -> None:
        vgs = [{"vg_name": "vg_games"}, {"vg_name": "vg_other"}]
        pvs = [
            {"pv_name": "/dev/md0", "vg_name": "vg_games"},
            {"pv_name": "/dev/nvme0n1p1", "vg_name": "vg_games"},
            {"pv_name": "/dev/sdd", "vg_name": "vg_other"},
        ]
        md_arrays = [
            {
                "name": "/dev/md0",
                "kname": "md0",
                "raid_level": "raid5",
                "members": [
                    {"device": "/dev/sda", "state": "active"},
                    {"device": "/dev/sdb", "state": "active"},
                    {"device": "/dev/sdc1", "state": "active"},
                ],
            }
        ]
        disks = [
            {"name": "/dev/sda", "kname": "sda", "media": "hdd", "model": "WD Red", "serial": "SN1", "size_bytes": 4_000_000_000_000, "partitions": []},
            {"name": "/dev/sdb", "kname": "sdb", "media": "hdd", "model": "WD Red", "serial": "SN2", "size_bytes": 4_000_000_000_000, "partitions": []},
            {"name": "/dev/sdc", "kname": "sdc", "media": "hdd", "model": "WD Red", "serial": "SN3", "size_bytes": 4_000_000_000_000, "partitions": [{"name": "/dev/sdc1"}]},
            {"name": "/dev/sdd", "kname": "sdd", "media": "hdd", "model": "Seagate", "serial": "SN4", "size_bytes": 2_000_000_000_000, "partitions": []},
            {"name": "/dev/nvme0n1", "kname": "nvme0n1", "media": "nvme", "model": "Samsung 990", "serial": "NV1", "size_bytes": 1_000_000_000_000, "partitions": [{"name": "/dev/nvme0n1p1"}]},
        ]

        vg_games_disks = sm.resolve_vg_backing_disks(vgs, pvs, md_arrays, disks, vg_filter="vg_games")
        stat_knames = [d["stat_kname"] for d in vg_games_disks]
        self.assertEqual(stat_knames, ["nvme0n1p1", "sda", "sdb", "sdc1"])
        sdc_row = next(d for d in vg_games_disks if d["stat_kname"] == "sdc1")
        self.assertEqual(sdc_row["disk_name"], "/dev/sdc")
        self.assertIn("md0 (RAID5)", sdc_row["role"])

        all_disks = sm.resolve_vg_backing_disks(vgs, pvs, md_arrays, disks)
        self.assertEqual(len(all_disks), 5)

    def test_classify_md_and_lvm_raid_health(self) -> None:
        healthy_md = sm.classify_md_raid_health(
            {"state": "clean", "raid_level": "raid5", "raid_devices": 3, "active_devices": 3, "failed_devices": 0, "members": []}
        )
        self.assertEqual(healthy_md["health_status"], "healthy")
        self.assertEqual(healthy_md["health_label"], "Healthy")

        degraded_md = sm.classify_md_raid_health(
            {
                "state": "clean, degraded",
                "raid_level": "raid5",
                "raid_devices": 3,
                "active_devices": 2,
                "failed_devices": 1,
                "members": [
                    {"device": "/dev/sda", "is_faulty": False, "errors": 0},
                    {"device": "/dev/sdb", "is_faulty": True, "errors": 5},
                ],
            }
        )
        self.assertEqual(degraded_md["health_status"], "degraded")
        self.assertEqual(degraded_md["health_label"], "Degraded")
        self.assertEqual(degraded_md["faulty_members"], ["/dev/sdb"])

        rebuilding_md = sm.classify_md_raid_health(
            {
                "state": "clean, degraded, recovering",
                "raid_level": "raid5",
                "raid_devices": 3,
                "active_devices": 2,
                "failed_devices": 0,
                "sync_action": "recovery",
                "sync_percent": 42.5,
                "members": [],
            }
        )
        self.assertEqual(rebuilding_md["health_status"], "rebuilding")

        degraded_lv = sm.classify_lvm_raid_health(
            {
                "vg_name": "vg_games",
                "raid_type": "raid1",
                "raid_health": "partial",
                "lv_attr": "rwi-a-r-p-",
                "raid_members": [
                    {"sub_lv": "lv_rimage_0", "devices": ["/dev/sda"], "is_faulty": False},
                    {"sub_lv": "lv_rimage_1", "devices": ["/dev/sdb"], "is_faulty": True},
                ],
            }
        )
        self.assertEqual(degraded_lv["health_status"], "degraded")
        self.assertEqual(degraded_lv["faulty_members"], ["/dev/sdb"])

    def test_parse_smartctl_json_sata_and_nvme(self) -> None:
        sata_failing = json.dumps(
            {
                "device": {"protocol": "ATA"},
                "model_name": "WDC WD40EFAX",
                "serial_number": "WD-12345",
                "smart_support": {"available": True, "enabled": True},
                "smart_status": {"passed": True},
                "temperature": {"current": 38},
                "power_on_time": {"hours": 12000},
                "ata_smart_attributes": {
                    "table": [
                        {"id": 5, "raw": {"value": 4}},
                        {"id": 197, "raw": {"value": 12}},
                        {"id": 198, "raw": {"value": 2}},
                        {"id": 199, "raw": {"value": 0}},
                    ]
                },
            }
        )
        parsed = sm.parse_smartctl_json(sata_failing, "/dev/sdb", returncode=16)
        self.assertEqual(parsed["health_status"], "failing")
        self.assertEqual(parsed["serial"], "WD-12345")
        self.assertEqual(parsed["temperature_c"], 38)
        self.assertEqual(parsed["indicators"]["current_pending_sectors"], 12)
        self.assertTrue(any("pending" in w.lower() for w in parsed["warnings"]))

        nvme_healthy = json.dumps(
            {
                "device": {"protocol": "NVMe"},
                "model_name": "Samsung SSD 990 PRO",
                "serial_number": "S7000",
                "smart_status": {"passed": True},
                "nvme_smart_health_information_log": {
                    "critical_warning": 0,
                    "temperature": 41,
                    "available_spare": 100,
                    "available_spare_threshold": 10,
                    "percentage_used": 3,
                    "media_errors": 0,
                    "power_on_hours": 800,
                },
            }
        )
        parsed_nvme = sm.parse_smartctl_json(nvme_healthy, "/dev/nvme0n1", returncode=0)
        self.assertEqual(parsed_nvme["health_status"], "healthy")
        self.assertEqual(parsed_nvme["temperature_c"], 41)
        self.assertEqual(parsed_nvme["indicators"]["percentage_used"], 3)

    def test_smart_cache_30_min_ttl_and_boot_invalidation(self) -> None:
        disks = [{"name": "/dev/sda"}, {"name": "/dev/sdb"}]
        calls: list[str] = []

        def fake_smart(dev: str) -> dict[str, Any]:
            calls.append(dev)
            return {
                "device": dev,
                "model": "TestDisk",
                "serial": f"SN-{dev[-1]}",
                "protocol": "ata",
                "smart_supported": True,
                "smart_passed": True,
                "temperature_c": 35,
                "power_on_hours": 100,
                "health_status": "healthy",
                "health_label": "Healthy",
                "warnings": [],
                "indicators": {"current_pending_sectors": 0},
                "error": "",
            }

        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / "smart_cache.json"

            # 1. First run after boot -> polls fresh
            r1 = sm.collect_smart_health_cached(
                disks, cache_file=cache_file, ttl_sec=1800, now=1000.0, boot_id="boot-1", smart_runner=fake_smart
            )
            self.assertFalse(r1["cached"])
            self.assertTrue(r1["boot_fresh"])
            self.assertEqual(len(calls), 2)

            # 2. 10 minutes later, same boot -> served from cache (no new smartctl calls!)
            r2 = sm.collect_smart_health_cached(
                disks, cache_file=cache_file, ttl_sec=1800, now=1600.0, boot_id="boot-1", smart_runner=fake_smart
            )
            self.assertTrue(r2["cached"])
            self.assertEqual(r2["age_sec"], 600)
            self.assertEqual(r2["next_check_in_sec"], 1200)
            self.assertEqual(len(calls), 2)

            # 3. 31 minutes later, same boot -> TTL expired, polls fresh
            r3 = sm.collect_smart_health_cached(
                disks, cache_file=cache_file, ttl_sec=1800, now=2860.0, boot_id="boot-1", smart_runner=fake_smart
            )
            self.assertFalse(r3["cached"])
            self.assertEqual(len(calls), 4)

            # 4. NAS rebooted (new boot_id) even 1 minute later -> polls fresh!
            r4 = sm.collect_smart_health_cached(
                disks, cache_file=cache_file, ttl_sec=1800, now=2920.0, boot_id="boot-2", smart_runner=fake_smart
            )
            self.assertFalse(r4["cached"])
            self.assertTrue(r4["boot_fresh"])
            self.assertEqual(len(calls), 6)

            # 5. Force refresh bypasses cache
            r5 = sm.collect_smart_health_cached(
                disks, cache_file=cache_file, ttl_sec=1800, force=True, now=2930.0, boot_id="boot-2", smart_runner=fake_smart
            )
            self.assertFalse(r5["cached"])
            self.assertEqual(len(calls), 8)

    def test_lvm_cache_auto_chunksize_hdd_metadata_detection_and_live_tuning(self) -> None:
        # 1. Auto chunk-size stays safely below LVM's 1,000,000 max-chunks default
        self.assertEqual(sm.recommend_lvm_cache_chunk_size(40 * 1024**3), "64k")
        self.assertEqual(sm.recommend_lvm_cache_chunk_size(100 * 1024**3), "128k")
        self.assertEqual(sm.recommend_lvm_cache_chunk_size(120 * 1024**3), "256k")
        self.assertEqual(sm.recommend_lvm_cache_chunk_size(300 * 1024**3), "512k")
        self.assertEqual(sm.recommend_lvm_cache_chunk_size(600 * 1024**3), "1m")
        self.assertEqual(sm.recommend_lvm_cache_chunk_size(1500 * 1024**3), "2m")
        self.assertEqual(sm.recommend_lvm_cache_chunk_size(None), "256k")

        # 2. attach_lvm_cache with 100%PVS on a 120 GiB SSD PV auto-selects 256k + optional migration_threshold
        pvs = [
            {
                "pv_name": "/dev/sda4",
                "vg_name": "vg_raid0",
                "pv_size_bytes": 120 * 1024**3,
                "pv_free_bytes": 120 * 1024**3,
            }
        ]
        lvs = [
            {
                "vg_name": "vg_raid0",
                "lv_name": "thinpool_game",
                "role": "thin-pool",
                "cached": False,
                "is_active": True,
                "is_open": True,
            }
        ]
        plan = sm.attach_lvm_cache(
            "vg_raid0",
            "thinpool_game",
            "/dev/sda4",
            cache_size="100%PVS",
            cache_mode="writethrough",
            chunk_size="auto",
            migration_threshold=512,
            dry_run=True,
            pvs=pvs,
            lvs=lvs,
        )
        self.assertEqual(plan["chunk_size"], "256k")
        self.assertEqual(plan["migration_threshold"], "512")
        self.assertEqual(
            plan["commands"],
            [
                "lvcreate -y -l 100%PVS -n cache_thinpool_game vg_raid0 /dev/sda4",
                "lvconvert -y --type cache --cachevol vg_raid0/cache_thinpool_game --cachemode writethrough --chunksize 256k vg_raid0/thinpool_game",
                "lvchange --cachesettings migration_threshold=512 vg_raid0/thinpool_game_tdata",
            ],
        )

        # 3. tune_lvm_cache targets `<pool>_tdata` for thin pools and supports passthrough/migration_threshold
        cached_pool = {
            "vg_name": "vg_raid0",
            "lv_name": "thinpool_game",
            "role": "thin-pool",
            "cached": True,
            "cache": {
                "type": "cache",
                "mode": "writethrough",
                "dirty_blocks": 0,
            },
        }
        tune_preview = sm.tune_lvm_cache(
            "vg_raid0",
            "thinpool_game",
            cache_mode="passthrough",
            migration_threshold="512",
            dry_run=True,
            lvs=[cached_pool],
        )
        self.assertEqual(tune_preview["lvchange_target"], "vg_raid0/thinpool_game_tdata")
        self.assertEqual(
            tune_preview["commands"],
            [
                "lvchange --cachemode passthrough vg_raid0/thinpool_game_tdata",
                "lvchange --cachesettings migration_threshold=512 vg_raid0/thinpool_game_tdata",
            ],
        )

        # Thick LV targets the LV directly (not _tdata) and supports 'default' reset
        cached_thick = {
            "vg_name": "vg_raid0",
            "lv_name": "lv_media",
            "role": "thick",
            "cached": True,
            "cache": {"type": "cache", "mode": "writethrough", "dirty_blocks": 0},
        }
        lvchange_calls: list[list[str]] = []

        def fake_lvchange(cmd, env=None, timeout=None):
            lvchange_calls.append(list(cmd))
            return _cp(0, "")

        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/lvchange"),
            patch.object(nc, "run_capture", side_effect=fake_lvchange),
        ):
            tune_exec = sm.tune_lvm_cache(
                "vg_raid0",
                "lv_media",
                migration_threshold="default",
                dry_run=False,
                lvs=[cached_thick],
            )
        self.assertFalse(tune_exec["dry_run"])
        self.assertEqual(lvchange_calls, [["lvchange", "--cachesettings", "migration_threshold=default", "vg_raid0/lv_media"]])

        # Dirty blocks guard prevents direct transition into passthrough
        dirty_pool = {
            **cached_pool,
            "cache": {"type": "cache", "mode": "writeback", "dirty_blocks": 42},
        }
        with self.assertRaises(sm.StorageError) as dirty_err:
            sm.tune_lvm_cache("vg_raid0", "thinpool_game", cache_mode="passthrough", lvs=[dirty_pool])
        self.assertEqual(dirty_err.exception.code, "CACHE_DIRTY")

        # dm-writecache rejects dm-cache tuning
        wc_lv = {
            **cached_thick,
            "cache": {"type": "writecache", "mode": "writeback", "dirty_blocks": 0},
        }
        with self.assertRaises(sm.StorageError) as wc_err:
            sm.tune_lvm_cache("vg_raid0", "lv_media", cache_mode="writethrough", lvs=[wc_lv])
        self.assertEqual(wc_err.exception.code, "VALIDATION_ERROR")

        # 4. collect_storage_inventory flags metadata_on_hdd when legacy cache-pool `_cmeta` spills onto HDD
        lvs_json = json.dumps(
            {
                "report": [
                    {
                        "lv": [
                            {
                                "lv_name": "thinpool_game",
                                "vg_name": "vg_raid0",
                                "lv_size": str(2 * 1024**4),
                                "lv_attr": "twi-aotz--",
                                "segtype": "thin-pool",
                                "pool_lv": "",
                                "origin": "",
                                "chunk_size": "262144",
                                "devices": "thinpool_game_tdata(0)",
                            },
                            {
                                "lv_name": "[thinpool_game_tdata]",
                                "vg_name": "vg_raid0",
                                "lv_size": str(2 * 1024**4),
                                "lv_attr": "Cwi-aoC---",
                                "segtype": "cache",
                                "pool_lv": "[cache_thinpool_game_cpool]",
                                "origin": "[thinpool_game_tdata_corig]",
                                "chunk_size": "131072",
                                "cache_mode": "writethrough",
                                "cache_policy": "smq",
                                "cache_settings": "migration_threshold=512",
                                "cache_total_blocks": "983008",
                                "cache_used_blocks": "982965",
                                "cache_dirty_blocks": "0",
                                "cache_read_hits": "6344649",
                                "cache_read_misses": "3811456",
                                "cache_write_hits": "2594778",
                                "cache_write_misses": "19526330",
                                "devices": "thinpool_game_tdata_corig(0)",
                            },
                            {
                                "lv_name": "[cache_thinpool_game_cpool_cdata]",
                                "vg_name": "vg_raid0",
                                "lv_size": str(120 * 1024**3),
                                "lv_attr": "Cwi-ao----",
                                "segtype": "linear",
                                "devices": "/dev/sda4(0)",
                            },
                            {
                                "lv_name": "[cache_thinpool_game_cpool_cmeta]",
                                "vg_name": "vg_raid0",
                                "lv_size": str(48 * 1024**2),
                                "lv_attr": "ewi-ao----",
                                "segtype": "linear",
                                "devices": "/dev/sdb(0)",
                            },
                        ]
                    }
                ]
            }
        )
        pvs_json = json.dumps(
            {
                "report": [
                    {
                        "pv": [
                            {"pv_name": "/dev/sda4", "vg_name": "vg_raid0", "pv_size": str(120 * 1024**3), "pv_free": "0", "pv_attr": "a--"},
                            {"pv_name": "/dev/sdb", "vg_name": "vg_raid0", "pv_size": str(1000 * 1024**3), "pv_free": "0", "pv_attr": "a--"},
                        ]
                    }
                ]
            }
        )
        vgs_json = json.dumps(
            {
                "report": [
                    {
                        "vg": [
                            {"vg_name": "vg_raid0", "vg_size": str(1120 * 1024**3), "vg_free": "0", "pv_count": "2", "lv_count": "1", "snap_count": "0", "vg_attr": "wz--n-", "vg_extent_size": "4194304"}
                        ]
                    }
                ]
            }
        )
        lsblk_nodes = [
            {
                "name": "/dev/sda",
                "type": "disk",
                "size": 250 * 1024**3,
                "rota": False,
                "tran": "sata",
                "model": "Samsung SSD 860",
                "children": [{"name": "/dev/sda4", "type": "part", "size": 120 * 1024**3, "fstype": "LVM2_member"}],
            },
            {
                "name": "/dev/sdb",
                "type": "disk",
                "size": 1000 * 1024**3,
                "rota": True,
                "tran": "sata",
                "model": "ST1000DM010",
                "children": [],
            },
        ]

        def fake_inv_capture(cmd, env=None, timeout=None):
            if cmd[0] == "lvs":
                return _cp(0, lvs_json)
            if cmd[0] == "pvs":
                return _cp(0, pvs_json)
            if cmd[0] == "vgs":
                return _cp(0, vgs_json)
            return _cp(0, "")

        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(sm.shutil, "which", return_value="/usr/sbin/lvs"),
            patch.object(nc, "run_capture", side_effect=fake_inv_capture),
            patch.object(sm, "_query_lsblk_raw", return_value=lsblk_nodes),
            patch.object(sm, "parse_proc_mounts", return_value=[]),
            patch.object(sm, "query_md_arrays", return_value=[]),
        ):
            inv = sm.collect_storage_inventory(mdstat_path=Path(td) / "missing_mdstat")

        pool_lv = next(lv for lv in inv["lvs"] if lv["lv_name"] == "thinpool_game")
        cinfo = pool_lv["cache"]
        self.assertEqual(cinfo["policy"], "smq")
        self.assertEqual(cinfo["chunk_size_bytes"], 131072)
        self.assertEqual(cinfo["migration_threshold"], 512)
        self.assertEqual(cinfo["data_devices"], ["/dev/sda4"])
        self.assertEqual(cinfo["meta_devices"], ["/dev/sdb"])
        self.assertFalse(cinfo["data_on_hdd"])
        self.assertTrue(cinfo["metadata_on_hdd"])
        self.assertEqual(cinfo["hdd_devices"], ["/dev/sdb"])

    def test_remove_lvm_volume_refuses_protected_vg(self) -> None:
        lvs = [{"vg_name": "vg_sys", "lv_name": "lv_data", "dev_path": "/dev/vg_sys/lv_data", "role": "thick", "is_open": False}]
        vgs = [{"vg_name": "vg_sys", "protected": True, "system_mounts": ["/"]}]
        with self.assertRaises(sm.StorageError) as ctx:
            sm.remove_lvm_volume(
                "vg_sys", "lv_data", dry_run=True, lvs=lvs, vgs=vgs, pvs=[], disks=[], proc_mounts=[]
            )
        self.assertEqual(ctx.exception.code, "PROTECTED_DEVICE")

    def test_parse_proc_mounts_fails_closed_when_unreadable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "missing_mounts"
            with self.assertRaises(sm.StorageError) as ctx:
                sm.parse_proc_mounts(missing)
            self.assertEqual(ctx.exception.code, "MOUNT_TABLE_UNAVAILABLE")

    def test_zfs_pool_member_disks_partitions_and_md_arrays_are_protected(self) -> None:
        lsblk_nodes = [
            {"name": "/dev/sdb", "type": "disk", "size": 10**12, "rota": True, "fstype": "zfs_member", "children": []},
            {
                "name": "/dev/sdc",
                "type": "disk",
                "size": 10**12,
                "rota": True,
                "fstype": None,
                "children": [
                    {"name": "/dev/sdc1", "type": "part", "size": 10**12, "fstype": "zfs_member", "children": []},
                ],
            },
        ]
        disks = sm.query_block_devices(pvs=[], lsblk_nodes=lsblk_nodes)
        by_name = {d["name"]: d for d in disks}
        self.assertTrue(by_name["/dev/sdb"]["in_use"])
        self.assertFalse(by_name["/dev/sdb"]["can_partition"])
        self.assertTrue(any("ZFS" in r for r in by_name["/dev/sdb"]["reasons"]))
        self.assertTrue(by_name["/dev/sdc"]["in_use"])
        sdc1 = by_name["/dev/sdc"]["partitions"][0]
        self.assertTrue(sdc1["in_use"])
        self.assertFalse(sdc1["can_format"])
        self.assertTrue(any("ZFS" in r for r in sdc1["reasons"]))

        with self.assertRaises(sm.StorageError) as ctx_disk:
            sm.verify_device_safe_for_destructive_op(
                "/dev/sdb", allow_lvm_lv=False, disks=disks, vgs=[], lvs=[], md_arrays=[]
            )
        self.assertEqual(ctx_disk.exception.code, "DEVICE_BUSY")
        with self.assertRaises(sm.StorageError) as ctx_dpt:
            sm.delete_disk_partition_table(
                "/dev/sdb", detach_raid_member=True, force_stop_array=True, dry_run=True,
                disks=disks, pvs=[], vgs=[], lvs=[], md_arrays=[],
            )
        self.assertEqual(ctx_dpt.exception.code, "PROTECTED_DEVICE")

        md_nodes = [
            {"name": "/dev/md0", "kname": "md0", "type": "raid5", "size": 3 * 10**12, "fstype": "zfs_member", "children": []},
        ]
        with tempfile.TemporaryDirectory() as td:
            with (
                patch.object(sm.shutil, "which", return_value="/usr/sbin/mdadm"),
                patch.object(nc, "run_capture", return_value=_cp(1, "", "")),
            ):
                mds = sm.query_md_arrays(
                    pvs=[], disks=[], lsblk_nodes=md_nodes, proc_mounts=[],
                    mdstat_path=Path(td) / "missing_mdstat",
                )
        self.assertEqual(len(mds), 1)
        self.assertTrue(mds[0]["in_use"])
        self.assertTrue(any("ZFS" in r for r in mds[0]["reasons"]))
        with self.assertRaises(sm.StorageError) as ctx_md:
            sm.verify_device_safe_for_destructive_op(
                "/dev/md0", allow_lvm_lv=False, allow_md_array=True, disks=[], vgs=[], lvs=[], md_arrays=mds
            )
        self.assertEqual(ctx_md.exception.code, "DEVICE_BUSY")
        with self.assertRaises(sm.StorageError) as ctx_del_md:
            sm.delete_md_array(
                "/dev/md0", dry_run=True, disks=[], pvs=[], vgs=[], lvs=[], md_arrays=mds
            )
        self.assertEqual(ctx_del_md.exception.code, "PROTECTED_DEVICE")

    def test_delete_partition_table_force_stop_array_preserves_other_vg_pvs(self) -> None:
        disks = [
            {
                "name": "/dev/sdb",
                "size_bytes": 10**11,
                "protected": False,
                "mounts": [],
                "partitions": [
                    {"name": "/dev/sdb1", "size_bytes": 10**11, "mounts": []},
                ],
            },
            {
                "name": "/dev/sdc",
                "size_bytes": 10**11,
                "protected": False,
                "mounts": [],
                "partitions": [
                    {"name": "/dev/sdc1", "size_bytes": 10**11, "mounts": []},
                ],
            },
        ]
        pvs = [
            {"pv_name": "/dev/sdb1", "vg_name": "vg_duo", "pv_used_bytes": 0, "pv_size_bytes": 10**11},
            {"pv_name": "/dev/sdc1", "vg_name": "vg_duo", "pv_used_bytes": 10**11, "pv_size_bytes": 10**11},
        ]
        vgs = [{"vg_name": "vg_duo", "pv_count": 2}]
        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"),
            patch.object(sm, "parse_proc_mounts", return_value=[]),
            patch.object(nc, "find_mounted_children", return_value=[]),
        ):
            plan = sm.delete_disk_partition_table(
                "/dev/sdb",
                detach_raid_member=True,
                force_stop_array=True,
                dry_run=True,
                disks=disks,
                pvs=pvs,
                vgs=vgs,
                lvs=[],
                md_arrays=[],
            )
        self.assertIn("vgreduce vg_duo /dev/sdb1", plan["commands"])
        self.assertIn("pvremove -y /dev/sdb1", plan["commands"])
        self.assertNotIn("vgremove -y vg_duo", plan["commands"])
        self.assertNotIn("pvremove -y /dev/sdc1", plan["commands"])
        self.assertEqual(plan["removed_vgs"], [])

    def test_zvol_not_treated_as_physical_disk_and_sfdisk_omits_hardcoded_start_2048(self) -> None:
        # 1. query_block_devices skips /dev/zd0 kernel ZVOL nodes
        lsblk_nodes = [
            {"name": "/dev/sda", "type": "disk", "size": 500 * 1024**3, "rota": False, "children": []},
            {"name": "/dev/zd0", "type": "disk", "size": 2 * 1024**4, "rota": True, "children": []},
            {"name": "/dev/zd16", "type": "disk", "size": 2 * 1024**4, "rota": True, "children": []},
        ]
        disks = sm.query_block_devices(pvs=[], lsblk_nodes=lsblk_nodes)
        self.assertEqual([d["name"] for d in disks], ["/dev/sda"])

        # 2. verify_device_safe_for_destructive_op matches ZVOL before any stale /dev/zd0 disk entry,
        #    and partition_and_format_device omits hardcoded start=2048 so sfdisk aligns to OPT-IO.
        zvol_entry = {
            "name": "zpool_games/lv_game_master",
            "dev_path": "/dev/zvol/zpool_games/lv_game_master",
            "volmode": "full",
            "volsize_bytes": 2 * 1024**4,
        }
        stale_disks = [{"name": "/dev/zd0", "protected": False, "in_use": False, "partitions": []}]
        with (
            patch.object(
                nc,
                "canonical_dev_identities",
                side_effect=lambda p: (
                    {"/dev/zvol/zpool_games/lv_game_master", "/dev/zd0"}
                    if p in {"/dev/zvol/zpool_games/lv_game_master", "/dev/zd0"}
                    else {p}
                ),
            ),
            patch.object(nc, "find_mounted_children", return_value=[]),
            patch("zfs_backend.query_zfs_datasets", return_value={"zvols": [zvol_entry], "datasets": [], "snapshots": []}),
            patch("zfs_backend.is_zvol_open", return_value=False),
            patch.object(sm.shutil, "which", return_value="/usr/sbin/tool"),
        ):
            preview = sm.partition_and_format_device(
                "/dev/zvol/zpool_games/lv_game_master",
                scheme="gpt-ntfs",
                label="Games",
                ntfs_cluster_size=65536,
                dry_run=True,
                disks=stale_disks,
                lvs=[],
                md_arrays=[],
            )
        self.assertEqual(preview["kind"], "zvol")
        self.assertEqual(preview["device"], "/dev/zvol/zpool_games/lv_game_master")
        self.assertEqual(preview["formatted_device"], "/dev/zvol/zpool_games/lv_game_master-part1")
        joined = "\n".join(preview["commands"])
        self.assertIn("sfdisk --wipe always /dev/zvol/zpool_games/lv_game_master", joined)
        self.assertNotIn("start=2048", joined)
        self.assertIn(f"type={sm.GPT_GUID_MS_BASIC_DATA}", joined)

    def test_setup_steam_staging_existing_mount_rejects_nas_mount_dir_overlap_on_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_path = Path(td) / ".env"
            env_path.write_text("NAS_MOUNT_DIR=/media/nas_games\n", encoding="utf-8")
            with self.assertRaises(sm.StorageError) as ctx:
                sm.setup_steam_staging_volume(
                    source_kind="existing_mount",
                    existing_path="/media/nas_games/staging",
                    dry_run=True,
                    env_file=env_path,
                )
        self.assertEqual(ctx.exception.code, "VALIDATION_ERROR")

    def test_create_lvm_volume_rolls_back_lv_on_format_failure(self) -> None:
        vgs = [{"vg_name": "vg_test", "vg_free_bytes": 100 * 1024**3, "extent_size_bytes": 4 * 1024**2}]
        pvs = [{"pv_name": "/dev/sdb", "vg_name": "vg_test", "pv_free_bytes": 100 * 1024**3}]
        removed_cmds: list[list[str]] = []

        def fake_run_capture(cmd, env=None, timeout=None):
            if cmd[0] == "lvremove":
                removed_cmds.append(list(cmd))
            return _cp(0, "")

        def fake_format(*_a, **kw):
            if kw.get("dry_run"):
                return {"commands": ["mkfs.ext4 /dev/vg_test/lv_test"]}
            raise sm.StorageError("FORMAT_FAILED", "mkfs failed")

        with (
            patch.object(sm.shutil, "which", return_value="/usr/sbin/lvcreate"),
            patch.object(sm, "_run_checked", return_value=_cp(0, "")),
            patch.object(nc, "udev_settle"),
            patch.object(nc, "run_capture", side_effect=fake_run_capture),
            patch.object(sm, "partition_and_format_device", side_effect=fake_format),
        ):
            with self.assertRaises(sm.StorageError) as ctx:
                sm.create_lvm_volume(
                    "vg_test",
                    "lv_test",
                    kind="thick",
                    size="10G",
                    raid_type="linear",
                    filesystem="ext4",
                    dry_run=False,
                    pvs=pvs,
                    vgs=vgs,
                    lvs=[],
                )
        self.assertEqual(ctx.exception.code, "FORMAT_FAILED")
        self.assertEqual(removed_cmds, [["lvremove", "-y", "vg_test/lv_test"]])

    def test_setup_raid_lvm_stack_rollback_removes_fstab_when_persist_fstab_true(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fstab = Path(td) / "fstab"
            fstab.write_text("# header\n", encoding="utf-8")
            disks = [{"name": "/dev/sdb", "size_bytes": 500 * 1024**3, "protected": False, "in_use": False, "partitions": []}]
            pvs = [{"pv_name": "/dev/sdb", "vg_name": "vg_test", "pv_size_bytes": 500 * 1024**3, "pv_free_bytes": 500 * 1024**3}]
            vgs = [{"vg_name": "vg_test", "pv_count": 1, "vg_size_bytes": 500 * 1024**3, "vg_free_bytes": 500 * 1024**3, "extent_size_bytes": 4 * 1024**2}]
            umount_calls: list[str] = []
            remove_fstab_calls: list[str] = []

            def fake_lv_create(vg, lv, **kwargs):
                return {"dev_path": f"/dev/{vg}/{lv}", "commands": [f"lvcreate {vg}/{lv}"]}

            def fake_mount(dev, mp, **kwargs):
                return {"commands": [f"mount {dev} {mp}"]}

            def fake_run_capture(cmd, env=None, timeout=None):
                if cmd[0] == "umount":
                    umount_calls.append(cmd[1])
                return _cp(0, "")

            with (
                patch.object(sm, "query_block_devices", return_value=disks),
                patch.object(sm, "query_md_arrays", return_value=[]),
                patch.object(sm, "query_pvs", return_value=pvs),
                patch.object(sm, "query_vgs", return_value=vgs),
                patch.object(sm, "query_lvs", return_value=[]),
                patch.object(sm, "create_lvm_volume", side_effect=fake_lv_create),
                patch.object(sm, "mount_host_filesystem", side_effect=fake_mount),
                patch.object(
                    sm,
                    "attach_lvm_cache",
                    side_effect=sm.StorageError("CACHE_FAILED", "cache attach failed"),
                ),
                patch.object(nc, "run_capture", side_effect=fake_run_capture),
                patch.object(sm, "_remove_fstab_entry", side_effect=lambda _p, mp: remove_fstab_calls.append(mp) or True),
            ):
                with self.assertRaises(sm.StorageError):
                    sm.setup_raid_lvm_stack(
                        "vg_test",
                        use_existing_vg=True,
                        devices=["/dev/sdb"],
                        layout="direct_lv",
                        raid_type="linear",
                        lv_name="lv_game_master",
                        lv_size="100G",
                        extra_volumes=[
                            {
                                "lv_name": "lv_media",
                                "size": "50G",
                                "raid_type": "linear",
                                "filesystem": "ext4",
                                "mount_point": "/mnt/media",
                                "persist_fstab": True,
                            }
                        ],
                        cache_config={"fast_device": "/dev/nvme0n1", "cache_size": "20G"},
                        dry_run=False,
                        fstab_path=fstab,
                    )
            self.assertEqual(umount_calls, ["/mnt/media"])
            self.assertEqual(remove_fstab_calls, ["/mnt/media"])


if __name__ == "__main__":
    unittest.main()
