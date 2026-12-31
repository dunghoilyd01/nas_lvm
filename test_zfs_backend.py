#!/usr/bin/env python3
"""Comprehensive unit tests for OpenZFS backend, runtime integrations, storage manager, and Cockpit API."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent
COCKPIT_DIR = REPO_DIR / "cockpit"
for p in (REPO_DIR, COCKPIT_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import clone_serving as cs
import maintenance_mount as mm
import merge_clone_changes as mcc
import nas_cockpit_api as api
import nas_common as nc
import refresh_clones as rc_mod
import storage_manager as sm
import update_all_games as uag
import watch_clones as wc
import zfs_backend as zb


def _cp(stdout: str = "", stderr: str = "", rc: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


SAMPLE_ZPOOL_LIST = (
    "zpool_games\t3999688163328\t1200000000000\t2799688163328\t30\t12\t1.00\tONLINE\t12\ton\t-\t123456789\n"
)

SAMPLE_ZPOOL_STATUS = """\
  pool: zpool_games
 state: ONLINE
  scan: scrub repaired 0B in 01:12:00 with 0 errors on Sun Dec 27 04:00:00 2026
config:

\tNAME            STATE     READ WRITE CKSUM
\tzpool_games     ONLINE       0     0     0
\t  raidz1-0      ONLINE       0     0     0
\t    /dev/md0    ONLINE       0     0     0
\t    /dev/sdc    ONLINE       0     0     0
\t    /dev/sdd    ONLINE       0     0     0
\t    /dev/sde    ONLINE       0     0     0
\tcache
\t  /dev/nvme0n1  ONLINE       0     0     0

errors: No known data errors
"""

SAMPLE_ZFS_LIST = "\n".join([
    "zpool_games\tfilesystem\t1200000000000\t2799688163328\t98304\t-\t98304\t-\t100\t1\t/zpool_games\tyes\tlz4\t1.15x\t-\t-\tstandard\toff\tall\tall\t131072\tsensitive\t0\t0\tlatency\t1",
    "zpool_games/lv_game_master\tvolume\t1000000000000\t2799688163328\t950000000000\t2199023255552\t0\t-\t200\t10\t-\t-\tlz4\t1.18x\t65536\tfull\tstandard\t-\tall\tall\t-\t-\t-\t0\tlatency\t1",
    "zpool_games/lv_game_master@gen_0\tsnapshot\t0\t-\t950000000000\t-\t0\t-\t201\t11\t-\t-\t-\t1.18x\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-",
    "zpool_games/lv_game_master@gen_1\tsnapshot\t1048576\t-\t950000000000\t-\t1048576\t-\t202\t15\t-\t-\t-\t1.18x\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-",
    "zpool_games/lv_game_pc1\tvolume\t0\t2799688163328\t950000000000\t2199023255552\t0\tzpool_games/lv_game_master@gen_1\t301\t16\t-\t-\tlz4\t1.18x\t65536\tdev\tdisabled\t-\tall\tall\t-\t-\t-\t0\tlatency\t1",
    "zpool_games/steam_staging\tfilesystem\t5368709120\t2799688163328\t5368709120\t-\t5368709120\t-\t401\t20\t/mnt/steam-staging\tyes\tlz4\t1.04x\t-\t-\tdisabled\toff\tall\tall\t131072\tsensitive\t0\t0\tlatency\t1",
]) + "\n"

SAMPLE_ARCSTATS = """\
12 1 0x01 100 100 100 100
name                            type data
hits                            4    950000
misses                          4    50000
demand_data_hits                4    800000
demand_data_misses              4    40000
size                            4    5368709120
c                               4    5905580032
c_min                           4    536870912
c_max                           4    5905580032
arc_meta_used                   4    419430400
compressed_size                 4    4500000000
uncompressed_size               4    5400000000
l2_hits                         4    120000
l2_misses                       4    30000
l2_size                         4    96636764160
l2_asize                        4    80530636800
l2_hdr_size                     4    268435456
l2_read_bytes                   4    10737418240
l2_write_bytes                  4    5368709120
"""

SAMPLE_MEMINFO = """\
MemTotal:        8388608 kB
MemFree:         1048576 kB
MemAvailable:    6291456 kB
"""


class TestZfsBackendParsingAndValidation(unittest.TestCase):
    def test_validators(self) -> None:
        self.assertEqual(zb.validate_pool_name("zpool_games"), "zpool_games")
        with self.assertRaises(zb.ZfsError):
            zb.validate_pool_name("mirror")
        with self.assertRaises(zb.ZfsError):
            zb.validate_pool_name("123pool")

        self.assertEqual(zb.validate_dataset_name("zpool_games/lv_game_master"), "zpool_games/lv_game_master")
        with self.assertRaises(zb.ZfsError):
            zb.validate_dataset_name("zpool_games/bad@snap")

        self.assertEqual(zb.validate_zfs_compression("lz4"), "lz4")
        self.assertEqual(zb.validate_zfs_compression("zstd-fast-1"), "zstd-fast-1")
        self.assertEqual(zb.validate_zfs_compression("zstd-3"), "zstd-3")
        with self.assertRaises(zb.ZfsError):
            zb.validate_zfs_compression("brotli")

        self.assertEqual(zb.validate_volblocksize("64K"), "64k")
        with self.assertRaises(zb.ZfsError):
            zb.validate_volblocksize("4k")

        self.assertEqual(zb.validate_ashift(12), 12)
        with self.assertRaises(zb.ZfsError):
            zb.validate_ashift(7)

    def test_parse_zpool_list_status_and_zfs_list(self) -> None:
        pools = zb.parse_zpool_list(SAMPLE_ZPOOL_LIST)
        self.assertEqual(len(pools), 1)
        self.assertEqual(pools[0]["name"], "zpool_games")
        self.assertEqual(pools[0]["cap_percent"], 30.0)
        self.assertEqual(pools[0]["ashift"], 12)
        self.assertEqual(pools[0]["autotrim"], "on")

        st_map = zb.parse_zpool_status(SAMPLE_ZPOOL_STATUS)
        self.assertIn("zpool_games", st_map)
        st = st_map["zpool_games"]
        self.assertEqual(st["state"], "ONLINE")
        self.assertTrue(st["uses_md_member"])
        self.assertEqual(len(st["data_devices"]), 4)
        self.assertEqual(len(st["cache_devices"]), 1)
        self.assertEqual(zb._describe_pool_topology(st["vdevs"]), "raidz1(4)")

        ds_bundle = zb.parse_zfs_list(SAMPLE_ZFS_LIST)
        self.assertEqual(len(ds_bundle["zvols"]), 2)
        self.assertEqual(len(ds_bundle["datasets"]), 2)
        self.assertEqual(len(ds_bundle["snapshots"]), 2)
        snap1 = next(s for s in ds_bundle["snapshots"] if s["snapshot"] == "gen_1")
        self.assertEqual(snap1["clones"], ["zpool_games/lv_game_pc1"])
        pc1 = next(z for z in ds_bundle["zvols"] if z["leaf"] == "lv_game_pc1")
        self.assertEqual(pc1["written_bytes"], 0)
        self.assertEqual(pc1["volmode"], "dev")
        self.assertEqual(pc1["sync"], "disabled")
        self.assertTrue(pc1["is_clone"])

    def test_vdev_args_striped_mirrors_and_custom_mixed(self) -> None:
        args_sm = zb._build_vdev_args("mirror", ["/dev/sda", "/dev/sdb", "/dev/sdc", "/dev/sdd"])
        self.assertEqual(args_sm, ["mirror", "/dev/sda", "/dev/sdb", "mirror", "/dev/sdc", "/dev/sdd"])

        args_custom = zb._build_vdev_args(
            "raidz1",
            (),
            custom_vdevs=[
                {"type": "raidz1", "devices": ["/dev/sdc", "/dev/sdd", "/dev/sde"]},
                {"type": "mirror", "devices": ["/dev/sda", "/dev/sdb"]},
            ],
        )
        self.assertEqual(
            args_custom,
            ["raidz1", "/dev/sdc", "/dev/sdd", "/dev/sde", "mirror", "/dev/sda", "/dev/sdb"],
        )

    def test_arc_stats_tuning_and_dynamic_vm_shrink_restore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            arc_file = root / "arcstats"
            mem_file = root / "meminfo"
            params_dir = root / "params"
            params_dir.mkdir()
            modprobe_file = root / "zfs-nas-updater.conf"
            state_file = root / "dyn_arc.json"

            arc_file.write_text(SAMPLE_ARCSTATS, encoding="utf-8")
            mem_file.write_text(SAMPLE_MEMINFO, encoding="utf-8")
            (params_dir / "zfs_arc_max").write_text(str(5632 * 1024 * 1024) + "\n", encoding="utf-8")
            (params_dir / "l2arc_noprefetch").write_text("1\n", encoding="utf-8")
            (params_dir / "l2arc_write_max").write_text(str(8 * 1024 * 1024) + "\n", encoding="utf-8")

            stats = zb.read_zfs_arc_stats(arcstats_path=arc_file, meminfo_path=mem_file)
            self.assertTrue(stats["available"])
            self.assertEqual(stats["hit_ratio_percent"], 95.0)
            self.assertEqual(stats["compression_ratio"], 1.2)
            self.assertTrue(stats["l2_present"])
            self.assertEqual(stats["l2_hit_ratio_percent"], 80.0)
            self.assertEqual(stats["l2_hdr_size_bytes"], 268435456)

            presets = zb.get_zfs_tuning_presets(stats["host_ram_total_bytes"])
            rec = [p for p in presets if p["recommended"]]
            self.assertEqual(len(rec), 1)
            self.assertEqual(rec[0]["id"], "ram8_vm_dynamic")

            res = zb.apply_zfs_tuning(
                {"l2arc_noprefetch": 0, "l2arc_write_max": 64 * 1024 * 1024},
                persist_modprobe=True,
                modprobe_path=modprobe_file,
                params_dir=params_dir,
                meminfo_path=mem_file,
                dry_run=False,
            )
            self.assertEqual(res["applied_live"]["l2arc_noprefetch"], 0)
            self.assertEqual((params_dir / "l2arc_noprefetch").read_text().strip(), "0")
            self.assertIn("options zfs l2arc_noprefetch=0", modprobe_file.read_text())

            # Test dynamic pre-VM shrink & post-VM restore
            shrink_res = zb.shrink_arc_before_vm_start(
                target_mb=1280,
                daytime_mb=5632,
                wait_sec=0.0,
                drop_caches=False,
                params_dir=params_dir,
                arcstats_path=arc_file,
                state_file=state_file,
            )
            self.assertTrue(shrink_res["shrunk"])
            self.assertEqual(int((params_dir / "zfs_arc_max").read_text().strip()), 1280 * 1024 * 1024)

            restore_res = zb.restore_arc_after_vm_stop(
                daytime_mb=5632,
                params_dir=params_dir,
                state_file=state_file,
            )
            self.assertTrue(restore_res["restored"])
            self.assertEqual(int((params_dir / "zfs_arc_max").read_text().strip()), 5632 * 1024 * 1024)
            self.assertFalse(state_file.exists())


class TestZfsRuntimeIntegration(unittest.TestCase):
    def test_parse_zpool_status_dedup_bucket_and_member_error_totals(self) -> None:
        status = """\
  pool: testpool
 state: DEGRADED
config:

\tNAME                      STATE     READ WRITE CKSUM
\ttestpool                  DEGRADED     0     0     0
\t  raidz1-0                DEGRADED     5     1     2
\t    /dev/sda              ONLINE       5     1     2
\t    /dev/sdb              DEGRADED     0     0     0
\tdedup
\t  /dev/nvme0n1            ONLINE       0     0     0
"""
        parsed = zb.parse_zpool_status(status)["testpool"]
        self.assertEqual(parsed["total_read_errors"], 5)
        self.assertEqual(parsed["total_write_errors"], 1)
        self.assertEqual(parsed["total_cksum_errors"], 2)
        self.assertEqual(parsed["dedup_devices"], ["/dev/nvme0n1"])
        self.assertNotIn("/dev/nvme0n1", parsed["data_devices"])
        self.assertIn("/dev/nvme0n1", parsed["all_devices"])

    def test_destroy_dataset_fails_closed_when_zfs_list_fails(self) -> None:
        with (
            mock.patch.object(zb, "validate_dataset_name", side_effect=lambda x, **kw: x),
            mock.patch.object(zb, "validate_pool_name", side_effect=lambda x: x),
            mock.patch.object(zb.shutil, "which", return_value="/usr/sbin/zfs"),
            mock.patch.object(nc, "run_capture", return_value=_cp("", "permission denied", 1)),
            mock.patch.object(zb, "_run_zfs_cmd") as run_zfs,
        ):
            with self.assertRaises(zb.ZfsError) as ctx:
                zb.destroy_zfs_dataset("zpool_games/lv_game_pc1")
        self.assertEqual(ctx.exception.code, "ZFS_LIST_FAILED")
        run_zfs.assert_not_called()

    def test_ensure_master_generation_snapshot_uses_delta_written_property(self) -> None:
        snaps = [{"dataset": "zpool_games/lv_game_master", "snapshot": "gen_3", "name": "zpool_games/lv_game_master@gen_3"}]
        seen_cmds: list[list[str]] = []

        def fake_capture(cmd: list[str], timeout: int = 0) -> subprocess.CompletedProcess[str]:
            seen_cmds.append(cmd)
            if cmd[:2] == ["zfs", "get"]:
                prop = cmd[5]
                if prop == "written":
                    return _cp("999999999\n")
                if prop == "written@gen_3":
                    return _cp("0\n")
            return _cp("", "unexpected command", 1)

        with (
            mock.patch.object(zb, "validate_dataset_name", return_value="zpool_games/lv_game_master"),
            mock.patch.object(zb, "list_zfs_snapshots", return_value=snaps),
            mock.patch.object(nc, "run_capture", side_effect=fake_capture),
            mock.patch.object(zb, "create_zfs_snapshot") as create_snap,
        ):
            full = zb.ensure_master_generation_snapshot("zpool_games/lv_game_master", generation=3)
        self.assertEqual(full, "zpool_games/lv_game_master@gen_3")
        create_snap.assert_not_called()
        self.assertTrue(any("written@gen_3" in c for c in seen_cmds), seen_cmds)
    def test_nas_common_zfs_backend_headroom_and_dev_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env_f = Path(td) / ".env"
            env_f.write_text(
                "NAS_STORAGE_BACKEND=zfs\nNAS_ZFS_POOL=zpool_games\nNAS_ZFS_PARENT_DATASET=nas\n"
                "NAS_ZFS_MAX_POOL_PCT=80\nNAS_ZFS_SNAP_KEEP=4\n",
                encoding="utf-8",
            )
            self.assertEqual(nc.resolve_default_storage_backend(env_file=env_f), "zfs")
            self.assertEqual(nc.resolve_default_vg(env_file=env_f), "zpool_games/nas")
            self.assertEqual(nc.resolve_default_zfs_max_pool_pct(env_file=env_f), 80.0)
            self.assertEqual(nc.resolve_default_zfs_snap_keep(env_file=env_f), 4)
            self.assertEqual(
                nc.volume_dev_path("zpool_games/nas", "lv_game_master", backend="zfs"),
                "/dev/zvol/zpool_games/nas/lv_game_master",
            )
            self.assertEqual(
                cs.normalize_clone_backing_dev("/dev/zd16", "zpool_games", "lv_game_pc1", backend="zfs"),
                "/dev/zvol/zpool_games/lv_game_pc1",
            )

            # Check ZFS headroom abort at >= 85%
            cfg = rc_mod.RefreshConfig(vg="zpool_games", storage_backend="zfs")
            logger = mock.MagicMock()
            with mock.patch.object(
                zb,
                "query_pool_headroom",
                return_value={
                    "name": "zpool_games",
                    "size_bytes": 1000,
                    "alloc_bytes": 880,
                    "free_bytes": 120,
                    "cap_percent": 88.0,
                    "frag_percent": 20.0,
                    "health": "ONLINE",
                },
            ):
                with self.assertRaises(nc.SafetyAbortError):
                    nc.check_thinpool_headroom(cfg, logger)

    def test_snapshot_gc_preserves_cloned_and_recent_snapshots(self) -> None:
        snaps = [
            {"name": "zpool_games/m@gen_0", "dataset": "zpool_games/m", "snapshot": "gen_0", "clones": [], "createtxg": 1},
            {"name": "zpool_games/m@gen_1", "dataset": "zpool_games/m", "snapshot": "gen_1", "clones": ["zpool_games/pc2"], "createtxg": 2},
            {"name": "zpool_games/m@gen_2", "dataset": "zpool_games/m", "snapshot": "gen_2", "clones": [], "createtxg": 3},
            {"name": "zpool_games/m@gen_3", "dataset": "zpool_games/m", "snapshot": "gen_3", "clones": [], "createtxg": 4},
            {"name": "zpool_games/m@gen_4", "dataset": "zpool_games/m", "snapshot": "gen_4", "clones": [], "createtxg": 5},
        ]
        destroyed_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            destroyed_cmds.append(list(cmd))
            return _cp()

        with mock.patch("shutil.which", return_value="/usr/sbin/zfs"), \
             mock.patch.object(zb, "list_zfs_snapshots", return_value=snaps), \
             mock.patch.object(nc, "run_capture", side_effect=fake_run):
            res = zb.gc_master_snapshots("zpool_games/m", keep_recent=2, dry_run=False)
            self.assertEqual(res["destroyed"], ["zpool_games/m@gen_0", "zpool_games/m@gen_2"])
            self.assertEqual(res["skipped_clones"], ["zpool_games/m@gen_1"])
            self.assertEqual(res["kept"], ["zpool_games/m@gen_3", "zpool_games/m@gen_4"])

    def test_o1_zfs_written_zero_clean_clone_even_when_master_gen_advanced(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            mcc.bump_master_generation(base, updated_by="updater:steam", global_mutation=True)
            with mock.patch.dict(os.environ, {"NAS_STORAGE_BACKEND": "zfs"}), \
                 mock.patch.object(zb, "query_zvol_written_bytes", return_value=0):
                self.assertTrue(
                    mcc.is_clone_clean_since_refresh(
                        "lv_game_pc1", vg="zpool_games", master_lv="lv_game_master", base=base
                    )
                )
            with mock.patch.dict(os.environ, {"NAS_STORAGE_BACKEND": "zfs"}), \
                 mock.patch.object(zb, "query_zvol_written_bytes", return_value=4096):
                self.assertFalse(
                    mcc.is_clone_clean_since_refresh(
                        "lv_game_pc1", vg="zpool_games", master_lv="lv_game_master", base=base
                    )
                )

    def test_native_zvol_partition_mount_skips_kpartx(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dev_dir = Path(td)
            zvol = dev_dir / "lv_game_master"
            zvol_p1 = dev_dir / "lv_game_master-part1"
            zvol.write_text("")
            zvol_p1.write_text("")
            cfg = uag.OrchestratorConfig(
                vg="zpool_games",
                master_lv="lv_game_master",
                storage_backend="zfs",
                mount_dir=dev_dir / "mnt",
            )
            mgr = uag.MasterVolumeMount(cfg, mock.MagicMock(), read_only=True)
            with mock.patch.object(uag, "probe_blkid_type", side_effect=["", "ntfs"]), \
                 mock.patch.object(uag, "get_blockdev_size", return_value=2 * 1024**4):
                chosen = mgr._expose_ntfs_device(str(zvol))
            self.assertEqual(chosen, str(zvol_p1))
            self.assertEqual(mgr.mapper_mode, "native")

    def test_format_zvol_dry_run_with_64k_ntfs_cluster(self) -> None:
        fake_zvol = {
            "name": "zpool_games/lv_game_master",
            "dev_path": "/dev/zvol/zpool_games/lv_game_master",
            "volmode": "full",
            "volsize_bytes": 2 * 1024**4,
        }
        with mock.patch.object(sm, "query_block_devices", return_value=[]), \
             mock.patch.object(sm, "query_lvs", return_value=[]), \
             mock.patch.object(sm, "query_md_arrays", return_value=[]), \
             mock.patch.object(zb, "query_zfs_datasets", return_value={"datasets": [], "zvols": [fake_zvol], "snapshots": []}), \
             mock.patch.object(zb, "is_zvol_open", return_value=False), \
             mock.patch.object(nc, "find_mounted_children", return_value=[]):
            res = sm.partition_and_format_device(
                "/dev/zvol/zpool_games/lv_game_master",
                scheme="gpt-ntfs",
                label="Games",
                ntfs_cluster_size="64k",
                init_game_dirs=True,
                dry_run=True,
            )
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["kind"], "zvol")
            self.assertEqual(res["ntfs_cluster_size"], 65536)
            joined = "\n".join(res["commands"])
            self.assertIn("mkfs.ntfs -Q -F -c 65536 -L Games /dev/zvol/zpool_games/lv_game_master-part1", joined)

    def test_cockpit_api_zfs_endpoints_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = api.ApiPaths(
                repo_dir=REPO_DIR,
                schedule_config=root / "sched",
                watcher_config=root / "watch",
                systemd_dir=root / "systemd",
                lock_file=root / "updater.lock",
                log_dir=root / "logs",
                vg="zpool_games",
                master_lv="lv_game_master",
                thinpool_lv="thinpool_game",
                vm_name="tiny10",
                mount_dir=root / "mnt",
                run_as_user="nasuser",
                python_bin=sys.executable,
                env_file=root / ".env",
                storage_backend="zfs",
                zfs_pool="zpool_games",
            )
            parser = api.build_arg_parser()

            # 1. ZVOL create dry-run
            with mock.patch("shutil.which", return_value="/usr/sbin/zfs"):
                args = parser.parse_args([
                    "storage-zfs-zvol-create",
                    "--dataset", "zpool_games/lv_game_master",
                    "--size", "2T",
                    "--volblocksize", "64k",
                    "--compression", "lz4",
                    "--filesystem", "gpt-ntfs",
                    "--ntfs-cluster-size", "65536",
                    "--init-game-dirs",
                    "--dry-run",
                ])
                res = api.dispatch(args, paths)
                self.assertTrue(res["ok"])
                self.assertTrue(res["dry_run"])
                self.assertIn("-b 64k", res["commands"][0])
                self.assertIn("compression=lz4", res["commands"][0])

            # 2. Set ZFS properties dry-run
            with mock.patch("shutil.which", return_value="/usr/sbin/zfs"):
                args = parser.parse_args([
                    "storage-zfs-set-props",
                    "--dataset", "zpool_games/lv_game_master",
                    "--props-json", json.dumps({"compression": "zstd-fast-1", "sync": "standard", "primarycache": "all"}),
                    "--dry-run",
                ])
                res = api.dispatch(args, paths)
                self.assertTrue(res["ok"])
                self.assertEqual(len(res["commands"]), 3)

            # 3. Clone ZVOL dry-run
            with mock.patch("shutil.which", return_value="/usr/sbin/zfs"):
                args = parser.parse_args([
                    "storage-zfs-clone-create",
                    "--master-dataset", "zpool_games/lv_game_master",
                    "--clone-dataset", "zpool_games/lv_game_pc1",
                    "--snapshot", "gen_0",
                    "--volmode", "dev",
                    "--sync", "disabled",
                    "--dry-run",
                ])
                res = api.dispatch(args, paths)
                self.assertTrue(res["ok"])
                self.assertIn("volmode=dev", res["commands"][0])
                self.assertIn("sync=disabled", res["commands"][0])

            # 4. ZFS tuning dry-run
            args = parser.parse_args([
                "storage-zfs-tuning",
                "--action", "apply",
                "--params-json", json.dumps({"l2arc_noprefetch": 0, "l2arc_write_max": 67108864}),
                "--persist-modprobe",
                "--daytime-mb", "5632",
                "--vm-mb", "1280",
                "--dry-run",
            ])
            res = api.dispatch(args, paths)
            self.assertTrue(res["ok"])
            self.assertTrue(any("l2arc_noprefetch" in c for c in res["commands"]))
            self.assertTrue(any("NAS_ZFS_ARC_VM_MB=1280" in c for c in res["commands"]))

            # 5. Guided ZFS stack wizard dry-run (using existing pool)
            with mock.patch("shutil.which", return_value="/usr/sbin/zfs"), \
                 mock.patch.object(zb, "query_zpools", return_value=[{"name": "zpool_games"}]):
                plan = {
                    "pool_name": "zpool_games",
                    "use_existing_pool": True,
                    "master_name": "lv_game_master",
                    "master_size": "2T",
                    "volblocksize": "64k",
                    "master_compression": "lz4",
                    "filesystem": "gpt-ntfs",
                    "create_staging_dataset": True,
                    "initial_clones": ["lv_game_pc1", "lv_game_pc2"],
                    "save_env_paths": True,
                }
                args = parser.parse_args([
                    "storage-zfs-setup-stack",
                    "--plan-json", json.dumps(plan),
                    "--dry-run",
                ])
                res = api.dispatch(args, paths)
                self.assertTrue(res["ok"])
                self.assertEqual(len(res["created_clones"]), 2)
                self.assertEqual(res["baseline_snapshot"], "zpool_games/lv_game_master@gen_0")

    def test_storage_manager_zfs_health_and_backing_disks(self) -> None:
        disks = [
            {"name": "/dev/sda", "kname": "sda", "media": "hdd", "size_bytes": 500e9, "model": "WD500", "serial": "1", "partitions": []},
            {"name": "/dev/sdb", "kname": "sdb", "media": "hdd", "size_bytes": 500e9, "model": "WD500", "serial": "2", "partitions": []},
            {"name": "/dev/sdc", "kname": "sdc", "media": "hdd", "size_bytes": 1000e9, "model": "WD1T", "serial": "3", "partitions": []},
            {"name": "/dev/nvme0n1", "kname": "nvme0n1", "media": "nvme", "size_bytes": 120e9, "model": "SSD120", "serial": "4", "partitions": []},
        ]
        md_arrays = [
            {
                "name": "/dev/md0",
                "kname": "md0",
                "raid_level": "raid0",
                "state": "clean",
                "members": [{"device": "/dev/sda", "state": "active"}, {"device": "/dev/sdb", "state": "active"}],
                "active_devices": 2,
                "raid_devices": 2,
                "failed_devices": 0,
                "spare_devices": 0,
                "alias_paths": [],
            }
        ]
        st_map = zb.parse_zpool_status(SAMPLE_ZPOOL_STATUS)
        zp = {
            "name": "zpool_games",
            "health": "ONLINE",
            "cap_percent": 30.0,
            "topology": "raidz1(4)",
            **st_map["zpool_games"],
        }
        zp.update(zb.classify_zpool_health(zp))

        backing = sm.resolve_vg_backing_disks([], [], md_arrays, disks, zfs_pools=[zp])
        stat_knames = {b["stat_kname"] for b in backing}
        # Both 500GB disks inside /dev/md0 + /dev/sdc + /dev/nvme0n1 L2ARC should be tracked!
        self.assertTrue({"sda", "sdb", "sdc", "nvme0n1"}.issubset(stat_knames))
        self.assertTrue(all(b["vg_name"] == "zfs:zpool_games" for b in backing))

        with tempfile.TemporaryDirectory() as td:
            health = sm.collect_storage_health(
                {"disks": disks, "pvs": [], "vgs": [], "lvs": [], "md_arrays": [], "zfs": {"pools": [zp]}},
                cache_file=Path(td) / "smart.json",
                smart_runner=lambda dev: {"health_status": "healthy", "health_label": "Healthy", "smart_supported": True, "smart_passed": True},
            )
            self.assertEqual(health["overall_raid_status"], "healthy")
            self.assertEqual(len(health["raid_arrays"]), 1)
            self.assertEqual(health["raid_arrays"][0]["kind"], "zfs")
            self.assertEqual(health["raid_arrays"][0]["name"], "zpool:zpool_games")


    def test_create_and_manage_zpool_allow_lv_and_idle_stale_md(self) -> None:
        gib = 1024**3
        disks = [
            {
                "name": f"/dev/sd{c}",
                "kname": f"sd{c}",
                "protected": False,
                "in_use": False,
                "reasons": [],
                "partitions": [],
            }
            for c in ("c", "d", "e")
        ]
        lvs = [
            {
                "vg_name": "vg_data",
                "lv_name": "lv_a",
                "dev_path": "/dev/vg_data/lv_a",
                "role": "thick",
                "is_active": True,
                "is_open": False,
                "mountpoints": [],
                "protected": False,
                "in_use": False,
            },
            {
                "vg_name": "vg_data",
                "lv_name": "lv_b",
                "dev_path": "/dev/vg_data/lv_b",
                "role": "thick",
                "is_active": True,
                "is_open": False,
                "mountpoints": [],
                "protected": False,
                "in_use": False,
            },
        ]
        vgs = [{"vg_name": "vg_data", "protected": False, "system_mounts": []}]
        md = {
            "name": "/dev/md0",
            "kname": "md0",
            "alias_paths": [],
            "array_name": "md0",
            "protected": False,
            "in_use": False,
            "reasons": [],
            "holders": ["/dev/md0p1"],
            "active_holders": [],
            "stale_holders": ["/dev/md0p1"],
            "members": [{"device": "/dev/sdf", "state": "active"}],
        }
        inv_patches = (
            mock.patch.object(sm, "query_pvs", return_value=[]),
            mock.patch.object(sm, "query_vgs", return_value=vgs),
            mock.patch.object(sm, "query_lvs", return_value=lvs),
            mock.patch.object(sm, "query_block_devices", return_value=disks),
            mock.patch.object(sm, "query_md_arrays", return_value=[md]),
            mock.patch.object(nc, "find_mounted_children", return_value=[]),
        )
        for p in inv_patches:
            p.start()
        try:
            with mock.patch.object(zb, "query_zpools", return_value=[]), \
                 mock.patch.object(zb.shutil, "which", side_effect=lambda c: f"/usr/sbin/{c}"):
                custom = [
                    {"type": "raidz1", "devices": ["/dev/sdc", "/dev/sdd", "/dev/sde"]},
                    {"type": "mirror", "devices": ["/dev/vg_data/lv_a", "/dev/vg_data/lv_b"]},
                ]
                res = zb.create_zpool(
                    "zpool_mixed",
                    custom_vdevs=custom,
                    wipe_signatures=True,
                    dry_run=True,
                )
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["raid_type"], "custom")
            self.assertIn("/dev/vg_data/lv_a", res["devices"])
            joined = "\n".join(res["commands"])
            self.assertIn("wipefs -a /dev/sdc", joined)
            self.assertIn("wipefs -a /dev/vg_data/lv_a", joined)
            self.assertRegex(joined, r"zpool create -f .*zpool_mixed raidz1 /dev/sdc /dev/sdd /dev/sde mirror /dev/vg_data/lv_a /dev/vg_data/lv_b")

            # Idle MD array with stale child partitions is usable as a ZFS vdev
            with mock.patch.object(zb, "query_zpools", return_value=[]), \
                 mock.patch.object(zb.shutil, "which", side_effect=lambda c: f"/usr/sbin/{c}"):
                md_res = zb.create_zpool("zpool_md", ["/dev/md0"], raid_type="stripe", dry_run=True)
            self.assertTrue(md_res["uses_md_member"])
            self.assertIn("zpool create", md_res["commands"][0])
            self.assertIn("/dev/md0", md_res["commands"][0])

            # Single custom RAIDZ1 group does not auto-force
            with mock.patch.object(zb, "query_zpools", return_value=[]), \
                 mock.patch.object(zb.shutil, "which", side_effect=lambda c: f"/usr/sbin/{c}"):
                rz_res = zb.create_zpool(
                    "zpool_rz",
                    custom_vdevs=[{"type": "raidz1", "devices": ["/dev/sdc", "/dev/sdd", "/dev/sde"]}],
                    dry_run=True,
                )
            self.assertNotIn("zpool create -f", rz_res["commands"][-1])

            # manage_zpool add_vdev supports safe LVs and runs wipefs before zpool add
            with mock.patch.object(zb, "query_zpools", return_value=[{"name": "zpool_games"}]), \
                 mock.patch.object(zb.shutil, "which", side_effect=lambda c: f"/usr/sbin/{c}"):
                add_res = zb.manage_zpool(
                    "zpool_games",
                    action="add_vdev",
                    vdev_role="data",
                    vdev_raid_type="mirror",
                    devices=["/dev/vg_data/lv_a", "/dev/vg_data/lv_b"],
                    wipe_signatures=True,
                    dry_run=True,
                )
            self.assertTrue(add_res["dry_run"])
            self.assertEqual(add_res["commands"][0], "wipefs -a /dev/vg_data/lv_a")
            self.assertEqual(add_res["commands"][1], "wipefs -a /dev/vg_data/lv_b")
            self.assertEqual(
                add_res["commands"][2],
                "zpool add zpool_games mirror /dev/vg_data/lv_a /dev/vg_data/lv_b",
            )

            # Missing wipefs fails loudly instead of silently skipping requested wipe
            def only_zpool(cmd: str):
                return f"/usr/sbin/{cmd}" if cmd == "zpool" else None

            with mock.patch.object(zb, "query_zpools", return_value=[{"name": "zpool_games"}]), \
                 mock.patch.object(zb.shutil, "which", side_effect=only_zpool):
                with self.assertRaises(zb.ZfsError) as wipe_ctx:
                    zb.manage_zpool(
                        "zpool_games",
                        action="add_vdev",
                        vdev_role="data",
                        devices=["/dev/vg_data/lv_a"],
                        wipe_signatures=True,
                        dry_run=False,
                    )
            self.assertEqual(wipe_ctx.exception.code, "TOOL_MISSING")
        finally:
            for p in reversed(inv_patches):
                p.stop()

    def test_manage_zpool_add_vdev_validates_special_and_log_topologies(self) -> None:
        disks = [
            {"name": f"/dev/sd{c}", "kname": f"sd{c}", "protected": False, "in_use": False,
             "reasons": [], "partitions": [], "size_bytes": 10**12}
            for c in ("b", "c", "d", "e", "f")
        ]
        pools = [{"name": "zpool_games", "all_devices": ["/dev/sda"]}]
        with (
            mock.patch.object(sm, "query_pvs", return_value=[]),
            mock.patch.object(sm, "query_vgs", return_value=[]),
            mock.patch.object(sm, "query_lvs", return_value=[]),
            mock.patch.object(sm, "query_block_devices", return_value=disks),
            mock.patch.object(sm, "query_md_arrays", return_value=[]),
            mock.patch.object(nc, "find_mounted_children", return_value=[]),
            mock.patch.object(zb, "query_zpools", return_value=pools),
            mock.patch.object(zb.shutil, "which", side_effect=lambda c: f"/usr/sbin/{c}"),
        ):
            special = zb.manage_zpool(
                "zpool_games", action="add_vdev", vdev_role="special",
                vdev_raid_type="raidz2", devices=["/dev/sdb", "/dev/sdc", "/dev/sdd", "/dev/sde"],
                dry_run=True,
            )
            self.assertEqual(
                special["commands"][-1],
                "zpool add zpool_games special raidz2 /dev/sdb /dev/sdc /dev/sdd /dev/sde",
            )
            log_mirror = zb.manage_zpool(
                "zpool_games", action="add_vdev", vdev_role="log",
                vdev_raid_type="mirror", devices=["/dev/sdb", "/dev/sdc"], dry_run=True,
            )
            self.assertEqual(log_mirror["commands"][-1], "zpool add zpool_games log mirror /dev/sdb /dev/sdc")
            with self.assertRaises(zb.ZfsError) as ctx:
                zb.manage_zpool(
                    "zpool_games", action="add_vdev", vdev_role="log",
                    vdev_raid_type="raidz1", devices=["/dev/sdb", "/dev/sdc", "/dev/sdd"],
                    dry_run=True,
                )
            self.assertEqual(ctx.exception.code, "VALIDATION_ERROR")

    def test_setup_zfs_nas_stack_normalizes_pool_qualified_parent_dataset(self) -> None:
        fake_vol = {"commands": ["zfs create zvol"]}
        fake_snap = {"commands": ["zfs snapshot"]}
        with (
            mock.patch.object(zb, "query_zpools", return_value=[{"name": "tank"}]),
            mock.patch.object(zb, "create_zfs_volume", return_value=fake_vol),
            mock.patch.object(zb, "create_zfs_snapshot", return_value=fake_snap),
        ):
            res_qualified = zb.setup_zfs_nas_stack(
                "tank", use_existing_pool=True, parent_dataset="tank/games",
                master_size="1G", init_game_dirs=False, dry_run=True,
            )
            res_relative = zb.setup_zfs_nas_stack(
                "tank", use_existing_pool=True, parent_dataset="games",
                master_size="1G", init_game_dirs=False, dry_run=True,
            )
        self.assertEqual(res_qualified["container"], "tank/games")
        self.assertEqual(res_qualified["parent_dataset"], "games")
        self.assertEqual(res_relative["container"], "tank/games")
        self.assertEqual(res_relative["parent_dataset"], "games")

        with (
            mock.patch.object(zb, "query_zpools", return_value=[{"name": "tank"}]),
            mock.patch.object(zb, "create_zfs_volume", return_value=fake_vol),
            mock.patch.object(zb, "create_zfs_snapshot", return_value=fake_snap),
        ):
            with self.assertRaises(zb.ZfsError) as ctx:
                zb.setup_zfs_nas_stack(
                    "tank", use_existing_pool=True, parent_dataset="other/games",
                    master_size="1G", init_game_dirs=False, dry_run=True,
                )
        self.assertEqual(ctx.exception.code, "VALIDATION_ERROR")

    def test_recreate_zfs_clone_validates_snapshot_before_destroy(self) -> None:
        existing = mock.Mock(is_open=False)
        with (
            mock.patch.object(zb, "validate_dataset_name", side_effect=lambda x, **kw: x),
            mock.patch.object(zb, "validate_pool_name", side_effect=lambda x: x),
            mock.patch.object(zb, "get_zvol_as_lv_info", return_value=existing),
            mock.patch.object(zb, "list_zfs_snapshots", return_value=[]),
            mock.patch.object(zb, "_run_zfs_cmd") as run_cmd,
            mock.patch.object(nc, "run_capture") as capture,
        ):
            with self.assertRaises(zb.ZfsError) as ctx:
                zb.recreate_zfs_clone(
                    "zpool_games", "lv_game_master", "lv_game_pc1",
                    snapshot_name="zpool_games/lv_game_master@does_not_exist",
                )
        self.assertEqual(ctx.exception.code, "SNAPSHOT_NOT_FOUND")
        run_cmd.assert_not_called()
        capture.assert_not_called()

        with (
            mock.patch.object(zb, "validate_dataset_name", side_effect=lambda x, **kw: x),
            mock.patch.object(zb, "validate_pool_name", side_effect=lambda x: x),
            mock.patch.object(zb, "get_zvol_as_lv_info", return_value=existing),
            mock.patch.object(zb, "_run_zfs_cmd") as run_cmd,
        ):
            with self.assertRaises(zb.ZfsError) as ctx2:
                zb.recreate_zfs_clone(
                    "zpool_games", "lv_game_master", "lv_game_pc1",
                    snapshot_name="other_pool/other_master@gen_1",
                )
        self.assertEqual(ctx2.exception.code, "VALIDATION_ERROR")
        run_cmd.assert_not_called()

    def test_create_and_manage_zpool_reject_existing_pool_member_devices(self) -> None:
        disks = [
            {"name": "/dev/sdb", "kname": "sdb", "protected": False, "in_use": False, "reasons": [], "partitions": [], "size_bytes": 10**12},
            {"name": "/dev/sdc", "kname": "sdc", "protected": False, "in_use": False, "reasons": [], "partitions": [], "size_bytes": 10**12},
        ]
        existing_pools = [
            {
                "name": "zpool_games",
                "all_devices": ["/dev/sdb"],
                "vdevs": [{"kind": "data", "members": [{"device": "/dev/sdb", "canonical_device": "/dev/sdb"}]}],
            }
        ]
        with (
            mock.patch.object(sm, "query_pvs", return_value=[]),
            mock.patch.object(sm, "query_vgs", return_value=[]),
            mock.patch.object(sm, "query_lvs", return_value=[]),
            mock.patch.object(sm, "query_block_devices", return_value=disks),
            mock.patch.object(sm, "query_md_arrays", return_value=[]),
            mock.patch.object(nc, "find_mounted_children", return_value=[]),
            mock.patch.object(zb, "query_zpools", return_value=existing_pools),
            mock.patch.object(zb.shutil, "which", side_effect=lambda c: f"/usr/sbin/{c}"),
        ):
            with self.assertRaises(zb.ZfsError) as ctx_create:
                zb.create_zpool("zpool_new", ["/dev/sdb", "/dev/sdc"], raid_type="mirror", dry_run=True)
            self.assertEqual(ctx_create.exception.code, "DEVICE_BUSY")
            self.assertIn("zpool_games", str(ctx_create.exception))

            with self.assertRaises(zb.ZfsError) as ctx_add:
                zb.manage_zpool(
                    "zpool_games",
                    action="add_vdev",
                    vdev_role="cache",
                    devices=["/dev/sdb"],
                    dry_run=True,
                )
            self.assertEqual(ctx_add.exception.code, "DEVICE_BUSY")

    def test_create_zpool_auto_forces_mixed_sizes_and_orders_stripe_vdevs_first(self) -> None:
        gib = 1024**3
        sizes = {"sdb": 10 * gib, "sdc": 5 * gib, "sdd": 10 * gib, "sde": 5 * gib, "sdf": 5 * gib}
        disks = [
            {
                "name": f"/dev/{name}",
                "kname": name,
                "protected": False,
                "in_use": False,
                "reasons": [],
                "partitions": [],
                "size_bytes": size,
            }
            for name, size in sizes.items()
        ]
        with (
            mock.patch.object(sm, "query_pvs", return_value=[]),
            mock.patch.object(sm, "query_vgs", return_value=[]),
            mock.patch.object(sm, "query_lvs", return_value=[]),
            mock.patch.object(sm, "query_block_devices", return_value=disks),
            mock.patch.object(sm, "query_md_arrays", return_value=[]),
            mock.patch.object(nc, "find_mounted_children", return_value=[]),
            mock.patch.object(zb, "query_zpools", return_value=[]),
            mock.patch.object(zb.shutil, "which", side_effect=lambda c: f"/usr/sbin/{c}"),
        ):
            # A single mixed-size RAIDZ1 group needs -f at real zpool-create time.
            std_res = zb.create_zpool(
                "zpool_std_mixed",
                ["/dev/sdb", "/dev/sdc", "/dev/sdd"],
                raid_type="raidz1",
                dry_run=True,
            )
            self.assertIn("zpool create -f", std_res["commands"][-1])

            # A stripe group placed after a RAIDZ1 group in the plan must still be
            # emitted before the keyword group, otherwise ZFS absorbs the bare
            # disks into the RAIDZ1 vdev and silently changes the topology.
            stripe_res = zb.create_zpool(
                "zpool_stripe_mix",
                custom_vdevs=[
                    {"type": "raidz1", "devices": ["/dev/sdb", "/dev/sdc", "/dev/sdd"]},
                    {"type": "stripe", "devices": ["/dev/sde", "/dev/sdf"]},
                ],
                dry_run=True,
            )
            self.assertRegex(
                stripe_res["commands"][-1],
                r"zpool create -f .*zpool_stripe_mix /dev/sde /dev/sdf "
                r"raidz1 /dev/sdb /dev/sdc /dev/sdd$",
            )

    def test_create_zpool_rejects_unsafe_lv_and_busy_md(self) -> None:
        lvs = [
            {
                "vg_name": "vg_data",
                "lv_name": "lv_inactive",
                "dev_path": "/dev/vg_data/lv_inactive",
                "role": "thick",
                "is_active": False,
                "is_open": False,
                "mountpoints": [],
                "protected": False,
                "in_use": False,
            },
            {
                "vg_name": "vg_os",
                "lv_name": "lv_os",
                "dev_path": "/dev/vg_os/lv_os",
                "role": "thick",
                "is_active": True,
                "is_open": False,
                "mountpoints": [],
                "protected": True,
                "in_use": True,
            },
            {
                "vg_name": "vg_data",
                "lv_name": "tp_data",
                "dev_path": "/dev/vg_data/tp_data",
                "role": "thin-pool",
                "is_active": False,
                "is_open": False,
                "mountpoints": [],
                "protected": False,
                "in_use": False,
            },
        ]
        vgs = [
            {"vg_name": "vg_data", "protected": False, "system_mounts": []},
            {"vg_name": "vg_os", "protected": True, "system_mounts": ["/"]},
        ]
        md = {
            "name": "/dev/md0",
            "kname": "md0",
            "alias_paths": [],
            "array_name": "md0",
            "protected": False,
            "in_use": True,
            "reasons": ["Mounted (/mnt/old)"],
            "mounts": ["/mnt/old"],
            "system_mounts": [],
            "holders": [],
            "members": [],
        }
        with (
            mock.patch.object(sm, "query_pvs", return_value=[]),
            mock.patch.object(sm, "query_vgs", return_value=vgs),
            mock.patch.object(sm, "query_lvs", return_value=lvs),
            mock.patch.object(sm, "query_block_devices", return_value=[]),
            mock.patch.object(sm, "query_md_arrays", return_value=[md]),
            mock.patch.object(nc, "find_mounted_children", return_value=[]),
            mock.patch.object(zb, "query_zpools", return_value=[]),
            mock.patch.object(zb.shutil, "which", side_effect=lambda c: f"/usr/sbin/{c}"),
        ):
            for dev, code in (
                ("/dev/vg_data/lv_inactive", "DEVICE_BUSY"),
                ("/dev/vg_os/lv_os", "PROTECTED_DEVICE"),
                ("/dev/vg_data/tp_data", "VALIDATION_ERROR"),
                ("/dev/md0", "DEVICE_BUSY"),
            ):
                with self.assertRaises(zb.ZfsError) as ctx:
                    zb.create_zpool("zpool_bad", [dev], raid_type="stripe", dry_run=True)
                self.assertEqual(ctx.exception.code, code, dev)

    def test_cockpit_api_pool_create_custom_vdevs_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = api.ApiPaths(
                repo_dir=REPO_DIR,
                schedule_config=root / "sched",
                watcher_config=root / "watch",
                systemd_dir=root / "systemd",
                lock_file=root / "updater.lock",
                log_dir=root / "logs",
                vg="zpool_games",
                master_lv="lv_game_master",
                thinpool_lv="thinpool_game",
                vm_name="tiny10",
                mount_dir=root / "mnt",
                run_as_user="nasuser",
                python_bin=sys.executable,
                env_file=root / ".env",
                storage_backend="zfs",
                zfs_pool="zpool_games",
            )
            parser = api.build_arg_parser()
            custom = [
                {"type": "raidz1", "devices": ["/dev/sdc", "/dev/sdd", "/dev/sde"]},
                {"type": "mirror", "devices": ["/dev/vg_data/lv_a", "/dev/vg_data/lv_b"]},
            ]
            lvs = [
                {
                    "vg_name": "vg_data",
                    "lv_name": name,
                    "dev_path": f"/dev/vg_data/{name}",
                    "role": "thick",
                    "is_active": True,
                    "is_open": False,
                    "mountpoints": [],
                    "protected": False,
                    "in_use": False,
                }
                for name in ("lv_a", "lv_b")
            ]
            disks = [
                {
                    "name": f"/dev/sd{c}",
                    "kname": f"sd{c}",
                    "protected": False,
                    "in_use": False,
                    "reasons": [],
                    "partitions": [],
                }
                for c in ("c", "d", "e")
            ]
            args = parser.parse_args([
                "storage-zfs-pool-create",
                "--pool", "zpool_mixed",
                "--custom-vdevs-json", json.dumps(custom),
                "--dry-run",
            ])
            with (
                mock.patch.object(sm, "query_pvs", return_value=[]),
                mock.patch.object(sm, "query_vgs", return_value=[{"vg_name": "vg_data", "protected": False}]),
                mock.patch.object(sm, "query_lvs", return_value=lvs),
                mock.patch.object(sm, "query_block_devices", return_value=disks),
                mock.patch.object(sm, "query_md_arrays", return_value=[]),
                mock.patch.object(nc, "find_mounted_children", return_value=[]),
                mock.patch.object(zb, "query_zpools", return_value=[]),
                mock.patch.object(zb.shutil, "which", side_effect=lambda c: f"/usr/sbin/{c}"),
            ):
                res = api.dispatch(args, paths)
            self.assertTrue(res["ok"])
            self.assertTrue(res["dry_run"])
            joined = "\n".join(res["commands"])
            self.assertIn("zpool create -f", joined)
            self.assertIn("raidz1 /dev/sdc /dev/sdd /dev/sde mirror /dev/vg_data/lv_a /dev/vg_data/lv_b", joined)

            # Non-object entries in custom_vdevs JSON are rejected before backend call
            bad_args = parser.parse_args([
                "storage-zfs-pool-create",
                "--pool", "zpool_bad",
                "--custom-vdevs-json", json.dumps(["not-an-object"]),
                "--dry-run",
            ])
            with self.assertRaises(api.ApiError) as bad_ctx:
                api.dispatch(bad_args, paths)
            self.assertEqual(bad_ctx.exception.code, "VALIDATION_ERROR")

            # Guided setup-stack wizard forwards custom_vdevs all the way to zpool create
            plan = {
                "pool_name": "zpool_mixed",
                "use_existing_pool": False,
                "devices": [],
                "custom_vdevs": custom,
                "raid_type": "raidz1",
                "ashift": 12,
                "autotrim": "on",
                "pool_compression": "lz4",
                "wipe_signatures": True,
                "master_name": "lv_game_master",
                "master_size": "2T",
                "filesystem": "gpt-ntfs",
                "save_env_paths": False,
            }
            stack_args = parser.parse_args([
                "storage-zfs-setup-stack",
                "--plan-json", json.dumps(plan),
                "--dry-run",
            ])
            with (
                mock.patch.object(sm, "query_pvs", return_value=[]),
                mock.patch.object(sm, "query_vgs", return_value=[{"vg_name": "vg_data", "protected": False}]),
                mock.patch.object(sm, "query_lvs", return_value=lvs),
                mock.patch.object(sm, "query_block_devices", return_value=disks),
                mock.patch.object(sm, "query_md_arrays", return_value=[]),
                mock.patch.object(nc, "find_mounted_children", return_value=[]),
                mock.patch.object(zb, "query_zpools", return_value=[]),
                mock.patch.object(zb, "query_zfs_datasets", return_value={"datasets": [], "zvols": [], "snapshots": []}),
                mock.patch.object(zb.shutil, "which", side_effect=lambda c: f"/usr/sbin/{c}"),
            ):
                stack_res = api.dispatch(stack_args, paths)
            self.assertTrue(stack_res["ok"])
            self.assertTrue(stack_res["dry_run"])
            pool_commands = "\n".join(stack_res["pool_result"]["commands"])
            self.assertIn("zpool create -f", pool_commands)
            self.assertIn(
                "raidz1 /dev/sdc /dev/sdd /dev/sde mirror /dev/vg_data/lv_a /dev/vg_data/lv_b",
                pool_commands,
            )

            # Non-object custom_vdevs in setup-stack plan are rejected too
            bad_plan = dict(plan, custom_vdevs=["bad"])
            bad_stack_args = parser.parse_args([
                "storage-zfs-setup-stack",
                "--plan-json", json.dumps(bad_plan),
                "--dry-run",
            ])
            with self.assertRaises(api.ApiError) as bad_stack_ctx:
                api.dispatch(bad_stack_args, paths)
            self.assertEqual(bad_stack_ctx.exception.code, "VALIDATION_ERROR")

    def test_cockpit_provision_master_iscsi_requires_zfs_pool_when_zfs_active(self) -> None:
        import sys
        cockpit_dir = str(Path(__file__).resolve().parent / "cockpit")
        if cockpit_dir not in sys.path:
            sys.path.insert(0, cockpit_dir)
        import nas_cockpit_api as api

        parser = api.build_arg_parser()
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            paths = api.ApiPaths(
                repo_dir=base,
                schedule_config=base / "sched",
                watcher_config=base / "watch",
                systemd_dir=base / "systemd",
                lock_file=base / "lock",
                log_dir=base / "logs",
                vg="vg_raid0_new",
                master_lv="lv_game_master",
                thinpool_lv="thinpool_game",
                vm_name="tiny10",
                mount_dir=base / "mnt",
                run_as_user="root",
                python_bin=sys.executable,
                storage_backend="zfs",
                zfs_pool="",
            )
            args = parser.parse_args([
                "provision-master-iscsi",
                "--iqn", "iqn.2026-01.lan.mulberry:game-master",
                "--backstore", "game_master",
            ])
            with (
                mock.patch.object(api, "require_privileged"),
                mock.patch.object(api, "query_systemd_units", return_value={}),
                mock.patch.object(api, "_check_busy_or_raise"),
                mock.patch.object(api, "_maintenance_guard"),
                mock.patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
            ):
                with self.assertRaises(api.ApiError) as exc_ctx:
                    api.dispatch(args, paths)
            self.assertEqual(exc_ctx.exception.code, "ZFS_POOL_NOT_CONFIGURED")
            self.assertIn("NAS_ZFS_POOL", exc_ctx.exception.message)

            # With zfs_pool configured but ZVOL missing, message refers to ZFS ZVOL
            paths_with_pool = api.ApiPaths(
                repo_dir=base,
                schedule_config=base / "sched",
                watcher_config=base / "watch",
                systemd_dir=base / "systemd",
                lock_file=base / "lock",
                log_dir=base / "logs",
                vg="zpool_games",
                master_lv="lv_game_master",
                thinpool_lv="thinpool_game",
                vm_name="tiny10",
                mount_dir=base / "mnt",
                run_as_user="root",
                python_bin=sys.executable,
                storage_backend="zfs",
                zfs_pool="zpool_games",
            )
            with (
                mock.patch.object(api, "require_privileged"),
                mock.patch.object(api, "query_systemd_units", return_value={}),
                mock.patch.object(api, "_check_busy_or_raise"),
                mock.patch.object(api, "_maintenance_guard"),
                mock.patch.object(nc, "get_incus_vm_state", return_value="STOPPED"),
                mock.patch.object(nc, "get_lv_info", return_value=None),
            ):
                with self.assertRaises(api.ApiError) as miss_ctx:
                    api.dispatch(args, paths_with_pool)
            self.assertEqual(miss_ctx.exception.code, "LV_NOT_FOUND")
            self.assertIn("Master ZFS ZVOL zpool_games/lv_game_master", miss_ctx.exception.message)

    def test_create_zfs_filesystem_chowns_mountpoint_via_lookup_user_info(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mp = Path(td) / "steam-staging"
            mp.mkdir()

            def fake_run(cmd, **_kwargs):
                if cmd[:3] == ["zfs", "get", "-Hp"]:
                    return _cp(str(mp) + "\n")
                return _cp("")

            with (
                mock.patch.object(zb.shutil, "which", return_value="/usr/sbin/zfs"),
                mock.patch.object(nc, "run_capture", side_effect=fake_run),
                mock.patch.object(nc, "lookup_user_info", return_value=(1000, 1000, "/home/huynguyen")) as mock_lookup,
                mock.patch.object(zb.os, "chown") as mock_chown,
            ):
                res = zb.create_zfs_filesystem(
                    "zpool_games/lv_steam_staging",
                    mountpoint=str(mp),
                    chown_user="huynguyen",
                    dry_run=False,
                )

            self.assertEqual(res["mountpoint"], str(mp))
            mock_lookup.assert_called_once_with("huynguyen")
            mock_chown.assert_called_once_with(str(mp), 1000, 1000)

    def test_manage_zpool_flush_l2arc_dry_run_and_live(self) -> None:
        pool_with_l2 = [
            {
                "name": "zpool_games",
                "cache_devices": ["/dev/nvme0n1p2"],
                "vdevs": [],
            }
        ]
        pool_without_l2 = [
            {
                "name": "zpool_games",
                "cache_devices": [],
                "vdevs": [],
            }
        ]

        # Error when no L2ARC is attached
        with (
            mock.patch.object(zb.shutil, "which", return_value="/usr/sbin/zpool"),
            mock.patch.object(zb, "query_zpools", return_value=pool_without_l2),
        ):
            with self.assertRaises(zb.ZfsError) as ctx:
                zb.manage_zpool("zpool_games", action="flush_l2arc", dry_run=True)
            self.assertEqual(ctx.exception.code, "VALIDATION_ERROR")
            self.assertIn("no L2ARC", ctx.exception.message)

        # Dry-run previews remove -> labelclear -> add cache
        with (
            mock.patch.object(zb.shutil, "which", return_value="/usr/sbin/zpool"),
            mock.patch.object(zb, "query_zpools", return_value=pool_with_l2),
        ):
            res_dry = zb.manage_zpool("zpool_games", action="flush_l2arc", dry_run=True)
        self.assertTrue(res_dry["dry_run"])
        self.assertEqual(res_dry["flushed_devices"], ["/dev/nvme0n1p2"])
        self.assertEqual(
            res_dry["commands"],
            [
                "zpool remove zpool_games /dev/nvme0n1p2",
                "zpool labelclear -f /dev/nvme0n1p2",
                "zpool add -f zpool_games cache /dev/nvme0n1p2",
            ],
        )

        # Live execution runs all commands in order
        executed: list[list[str]] = []
        with (
            mock.patch.object(zb.shutil, "which", return_value="/usr/sbin/zpool"),
            mock.patch.object(zb, "query_zpools", return_value=pool_with_l2),
            mock.patch.object(zb, "_run_zfs_cmd", side_effect=lambda cmd, **_kw: executed.append(cmd)),
            mock.patch.object(nc, "udev_settle"),
        ):
            res_live = zb.manage_zpool("zpool_games", action="flush_l2arc", dry_run=False)
        self.assertFalse(res_live["dry_run"])
        self.assertEqual(res_live["flushed_devices"], ["/dev/nvme0n1p2"])
        self.assertEqual(
            executed,
            [
                ["zpool", "remove", "zpool_games", "/dev/nvme0n1p2"],
                ["zpool", "labelclear", "-f", "/dev/nvme0n1p2"],
                ["zpool", "add", "-f", "zpool_games", "cache", "/dev/nvme0n1p2"],
            ],
        )

    def test_dataset_scoped_snapshot_clones_property_and_guards(self) -> None:
        # Simulate `zfs list -r zpool_games/lv_game_master` (no sibling clone ZVOL rows in output)
        scoped_zfs_list = "\n".join([
            "zpool_games/lv_game_master\tvolume\t1000\t2000\t950\t2000\t0\t-\t200\t10\t-\t-\tlz4\t1.18x\t65536\tfull\tstandard\t-\tall\tall\t-\t-\t-\t0\tlatency\t1\t-",
            "zpool_games/lv_game_master@gen_0\tsnapshot\t0\t-\t950\t-\t0\t-\t201\t11\t-\t-\t-\t1.18x\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-",
            "zpool_games/lv_game_master@gen_1\tsnapshot\t1024\t-\t950\t-\t1024\t-\t202\t15\t-\t-\t-\t1.18x\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-\tzpool_games/lv_game_pc1,zpool_games/lv_game_pc2",
            "zpool_games/lv_game_master@gen_2\tsnapshot\t2048\t-\t950\t-\t2048\t-\t203\t18\t-\t-\t-\t1.18x\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-\t-",
        ]) + "\n"

        parsed = zb.parse_zfs_list(scoped_zfs_list)
        snaps_by_name = {s["snapshot"]: s for s in parsed["snapshots"]}
        self.assertEqual(snaps_by_name["gen_0"]["clones"], [])
        self.assertEqual(
            snaps_by_name["gen_1"]["clones"],
            ["zpool_games/lv_game_pc1", "zpool_games/lv_game_pc2"],
        )
        self.assertEqual(snaps_by_name["gen_2"]["clones"], [])
        self.assertIn("clones", zb._ZFS_LIST_FIELDS.split(","))

        with (
            mock.patch.object(zb.shutil, "which", return_value="/usr/sbin/zfs"),
            mock.patch.object(nc, "run_capture", return_value=_cp(scoped_zfs_list)),
        ):
            with self.assertRaises(zb.ZfsError) as ctx_snap:
                zb.destroy_zfs_snapshot("zpool_games/lv_game_master@gen_1", dry_run=True)
            self.assertEqual(ctx_snap.exception.code, "SNAPSHOT_HAS_CLONES")

            with self.assertRaises(zb.ZfsError) as ctx_rb:
                zb.rollback_zfs_snapshot(
                    "zpool_games/lv_game_master", "gen_0", destroy_later_snaps=True, dry_run=True
                )
            self.assertEqual(ctx_rb.exception.code, "ROLLBACK_BLOCKED_BY_CLONES")

            with self.assertRaises(zb.ZfsError) as ctx_ds:
                zb.destroy_zfs_dataset("zpool_games/lv_game_master", dry_run=True)
            self.assertEqual(ctx_ds.exception.code, "DATASET_HAS_CLONES")

            gc_res = zb.gc_master_snapshots("zpool_games/lv_game_master", keep_recent=1, dry_run=True)
            self.assertEqual(gc_res["destroyed"], ["zpool_games/lv_game_master@gen_0"])
            self.assertEqual(gc_res["skipped_clones"], ["zpool_games/lv_game_master@gen_1"])
            self.assertEqual(gc_res["kept"], ["zpool_games/lv_game_master@gen_2"])

    def test_destroy_zfs_dataset_recursive_blocks_protected_descendants(self) -> None:
        empty_inv = {"datasets": [], "zvols": [], "snapshots": []}
        protected_desc_inv = {
            "datasets": [
                {
                    "name": "zpool_games/sys",
                    "protected": False,
                    "resolved_mountpoint": "/mnt/sys",
                },
                {
                    "name": "zpool_games/sys/var_data",
                    "protected": True,
                    "resolved_mountpoint": "/var",
                },
            ],
            "zvols": [],
            "snapshots": [],
        }

        with (
            mock.patch.object(zb.shutil, "which", return_value="/usr/sbin/zfs"),
            mock.patch.object(zb, "query_zfs_datasets", return_value=empty_inv),
        ):
            # Recursive destroy must block when a descendant is a configured protected dataset
            with self.assertRaises(zb.ZfsError) as ctx_lv:
                zb.destroy_zfs_dataset(
                    "zpool_games/nas",
                    recursive=True,
                    protected_datasets=["zpool_games/nas/lv_game_master"],
                    dry_run=True,
                )
            self.assertEqual(ctx_lv.exception.code, "PROTECTED_LV")
            self.assertIn("zpool_games/nas/lv_game_master", ctx_lv.exception.message)

            # Non-recursive destroy of parent does not trip on descendant protected dataset
            res_non_rec = zb.destroy_zfs_dataset(
                "zpool_games/nas",
                recursive=False,
                protected_datasets=["zpool_games/nas/lv_game_master"],
                dry_run=True,
            )
            self.assertTrue(res_non_rec["dry_run"])

        with (
            mock.patch.object(zb.shutil, "which", return_value="/usr/sbin/zfs"),
            mock.patch.object(zb, "query_zfs_datasets", return_value=protected_desc_inv),
        ):
            # Recursive destroy must block when a descendant filesystem is mounted on a protected system path
            with self.assertRaises(zb.ZfsError) as ctx_dev:
                zb.destroy_zfs_dataset("zpool_games/sys", recursive=True, dry_run=True)
            self.assertEqual(ctx_dev.exception.code, "PROTECTED_DEVICE")
            self.assertIn("zpool_games/sys/var_data", ctx_dev.exception.message)


if __name__ == "__main__":
    unittest.main()
