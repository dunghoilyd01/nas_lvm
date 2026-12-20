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
        vgs = [{"vg_name": "vg_raid0", "pv_count": 3, "vg_free_bytes": 3_000_000_000_000}]
        pvs = [
            {"pv_name": "/dev/sdc", "vg_name": "vg_raid0", "pv_free_bytes": 10**12},
            {"pv_name": "/dev/sdd", "vg_name": "vg_raid0", "pv_free_bytes": 10**12},
            {"pv_name": "/dev/sde", "vg_name": "vg_raid0", "pv_free_bytes": 10**12},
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
                "lvconvert -y --type cache --cachevol vg_raid0/cache_thinpool_raid5 --cachemode writethrough vg_raid0/thinpool_raid5",
            ],
        )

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
        self.assertIn("--type raid5 -i 2 -l 90%FREE -n thinpool_game vg_games", joined)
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

        with patch.object(sm.shutil, "which", side_effect=lambda c: f"/usr/sbin/{c}"):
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


if __name__ == "__main__":
    unittest.main()
