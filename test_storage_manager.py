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


if __name__ == "__main__":
    unittest.main()
