# PGR update is CPU-bound on a 1M-file NTFS directory

**Date:** 2026-12-12
**Job:** `nas-game-manager-manual.service` (`--install-steam 4125930`, Punishing: Gray Raven)
**Symptom:** 8h+ to reach ~70% of a 63.67 GiB install; CPU pegged at ~80% of a 2-core/4-thread NAS; UI shows only ~2.3 MiB/s.

## Conclusion

The bottleneck is **not the network and not Steam's servers**. SteamCMD is spending
almost all of its time walking a single NTFS directory that contains **1,065,302 files**.
On the NAS's kernel `ntfs3` driver each directory enumeration is expensive (~22.5 s
for the whole directory), and SteamCMD's case-insensitive path fallback re-enumerates
that directory from many async threads. The CPU is saturated in kernel `readdir`,
so the download itself is starved.

## Evidence collected

- Game staging path:
  `/mnt/game_master/SteamLibrary/steamapps/downloading/4125930/PGR_Data/StreamingAssets/resource/matrix`
  - entries: **1,065,302**
  - NTFS directory index size: **11,481,088 bytes**
  - `os.listdir()` of it: **~22.5 s**
- SteamCMD process had ~20 `CGenericAsyncFile` threads:
  - `wchan` = `ntfs_readdir`
  - ~**3 of 4** CPU threads consumed (`%Cpu(s): 74.1 sy`, ~308% process CPU)
  - disk was nearly idle (`Disk R 3.0 MiB/s`, `W 5.8 MiB/s`)
  - many open directory fds on `matrix`, with `fdinfo pos` repeatedly cycling
    from the start of the 11 MB index to the end and back
- SteamCMD binary contains the string
  `MatchCaseInsensitivePathIfAvailable: in slow path`; NTFS is case-insensitive,
  so missing/case-mismatched lookups fall into a scanning slow path.
- Network was fine:
  - direct NAS test to OVH: **~14 MB/s**
  - Steam content log: bursts of 8–24 Mbps, but average progress over 30 min
    (68.09% → 70.06%) was only **~0.73 MB/s**
- The runscript was:
  `app_update 4125930 -language japanese validate`
  - The account only licenses the `japanese` depot; it first tried `english`
    (0 depots) and retried.
  - `validate` is added because the partial install looks like an empty/repair
    manifest, and because of the language retry.
- The job was restarted at 05:48, forcing a rescan of the partially downloaded tree.

## Options for later (in rough order of impact)

1. **Stage on a case-sensitive filesystem, then publish to NTFS (recommended).**
   - `/mnt/media/hdd` is ext4 with ~960 GB free.
   - Run SteamCMD against a staging `SteamLibrary` there, then `rsync`/`cp -a`
     the finished `steamapps/common/<game>` and `appmanifest_<appid>.acf` to
     `/mnt/game_master/SteamLibrary/steamapps`.
   - Avoids the case-insensitive directory scans; file operations are much
     cheaper. Expect download at line rate plus one copy pass.
   - Needs care for updates: the existing game must be copied to staging first,
     which can cost as much as the update itself. Best for fresh installs or
     large deltas.
   - Implementation sketch: `--staging-library <path>` in
     `steamcmd/update_steam_library.py`, plus a switch in `manage_games.py` /
     Cockpit. Auto-enable when the target directory has a huge entry count.
2. **Use the `tiny10` Windows VM with native Steam for this title.**
   - Windows NTFS handles the 1M-file directory far better.
   - Mount/pass the game LV to the VM, update there, then refresh clones.
3. **Safe tweaks (smaller gains).**
   - Choose the `japanese` depot explicitly instead of letting the updater
     fall back after the English attempt.
   - Skip `validate` on genuinely fresh installs; reserve it for repairs.
     Saves a full post-download hash pass.
   - Do not restart the updater mid-download.
   - After the job, test remounting the NTFS master with `noacl` (keep
     `noatime`) to reduce per-entry ACL work.
   - CPU governor is currently `powersave`; `performance` may help slightly.
   - A faster CPU / more RAM helps the scan but does not remove the root cause.

## Why not just wait

At the observed effective rate, the remaining ~20.5 GB took roughly ~8 h, plus
the final `validate` pass. The current run was left running on 2026-12-12 to
avoid losing the 47 GB already staged.

## Implemented: ext4 download staging (2026-12-12)

The updater now supports redirecting **only** SteamCMD's transient
`steamapps/downloading` and `steamapps/temp` folders to a fast filesystem while
the game library itself stays on NTFS. Configure it in `.env`:

```bash
STEAM_DOWNLOAD_STAGING=/mnt/steam-staging
```

`/mnt/steam-staging` must be on ext4 (or another case-sensitive filesystem),
outside the SteamLibrary, writable by the account that runs SteamCMD, and large
enough for the app's `BytesToStage` (PGR: ~68 GB).

### How it works

- Before SteamCMD starts, the updater creates `<staging>/downloading` and
  `<staging>/temp`, then replaces the library's empty real
  `steamapps/downloading` / `steamapps/temp` directories with symlinks to them.
- If those directories already contain a partial download, it is moved into the
  staging tree first so the download can resume instead of restarting.
- SteamCMD writes chunks and commits the finished app into
  `steamapps/common/<installdir>` on NTFS. Cross-filesystem commit was verified
  with a real SteamCMD install (Spacewar and a second app, both committed
  successfully).
- After a fully successful run, the updater removes the symlinks and staging
  data and recreates empty real `downloading`/`temp` directories, leaving the
  NTFS library clean for Windows VMs/clones.
- After a failure or interrupt, the **staged data is kept** on the fast
  filesystem so the next run resumes, but the symlinks are still removed and
  real empty directories are restored. The next run re-links the same staging
  root and continues. Use `--no-download-staging` for a one-off run without
  staging, or uninstall the app to clean its per-AppID staging folder.

### Why this avoids the bottleneck

NTFS enumeration of the 1,065,302-entry `matrix` directory costs ~22.5 s per
scan, and SteamCMD's case-insensitive path fallback triggers many scans. On
ext4 the same lookups use an htree. The final commit still writes 68 GB to NTFS,
but a measured 20,000-file commit took only ~3.8 s (~5,300 files/s), so the
commit is not the bottleneck.

### Notes / limits

- Staging is shared by all apps in the run. If a run updates several apps and
  only some succeed, the staging tree is retained; clean it with a later
  successful run or uninstall the failed app.
- Do not point `STEAM_DOWNLOAD_STAGING` at the NTFS library or at `/home` if it
  does not have enough free space (the boot filesystem only had 37 GB free).
- The symlinks are temporary Linux metadata on NTFS. They are removed and real
  directories are restored at the end of every run (success, failure, or
  handled interrupt). Only an unhandled crash/kill can leave a link behind; the
  next run repairs it, or you can remove `steamapps/downloading` /
  `steamapps/temp` manually.
