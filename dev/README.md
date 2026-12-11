# Developing locally, testing on the NAS

Production runs on `nas-host` (`192.0.2.10`). Keep production untouched while
iterating: this repository is the source of truth on the PC, and `dev/nas` copies
the working tree to a **separate** checkout on the NAS.

```
PC (edit + fast unit tests)  --rsync-->  NAS ~/nas_updater-dev (NAS Python + SteamCMD)
                                              |
                                              +--> ~/steam-test-library (scratch install)
                                              +--> ~/steam-test-home (isolated SteamCMD cache)
```

## One-time setup

1. SSH access (already configured on this machine):

   ```bash
   ssh nas-test true
   ```

   The alias is defined in `~/.ssh/config`. If you prefer another name, add a
   second block with the same `HostName`/`User`.

2. Optional config overrides:

   ```bash
   cp dev/nas.env.example dev/nas.env
   ```

3. Isolated SteamCMD home on the NAS (only needed once, or after the cached
   login expires). It reuses the production login cache but writes only to its
   own tree:

   ```bash
   ssh nas-test 'mkdir -p ~/steam-test-home/.local/share/Steam && \
     cp -a ~/.local/share/Steam/config ~/steam-test-home/.local/share/Steam/ && \
     cp -a ~/.local/share/Steam/appcache ~/steam-test-home/.local/share/Steam/ && \
     cp -a ~/.local/share/Steam/depotcache ~/steam-test-home/.local/share/Steam/'
   ssh nas-test 'HOME=~/steam-test-home steamcmd +login steamuser +quit'
   ```

   Run the second command interactively if Steam asks for a password/Steam Guard.

## Daily loop

```bash
# Fast loop on the PC (about 2 seconds for the Steam updater tests)
python3 -m unittest steamcmd.test_update_steam_library

# Mirror the working tree to the NAS dev checkout
./dev/nas sync

# Run the same tests with the NAS Python/SteamCMD
./dev/nas test steamcmd.test_update_steam_library

# All Python tests on the NAS
./dev/nas test
```

`./dev/nas test` syncs first, so it is safe to run after every edit. The NAS
checkout is `~/nas_updater-dev`; production `~/nas_updater` is never modified.

## Reproducing Steam install bugs on the NAS

`repro` runs `steamcmd/update_steam_library.py --install <appid>` against a
throwaway library, using the isolated SteamCMD home. Nothing touches the
production manifest, the production `steamapps` symlink, or the LVM master.

```bash
# PGR, limited to 120 seconds (default)
./dev/nas repro

# Start clean, test a branch or language, allow more time
./dev/nas repro --reset --seconds 240 --language english
./dev/nas repro --appid 480 --seconds 60          # anonymous-friendly Spacewar
```

What to look for in the output:

- `manifest: .../appmanifest_4125930.acf`
- `"SizeOnDisk"` greater than `0`
- `"InstalledDepots"` containing depot `4125931` (PGR English)
- `files:` greater than `0`
- `du -sh` growing between runs

The scratch library is on `/home` (about 41 GiB free on the NAS). A **complete**
PGR install is ~68 GB, so the default timeout is deliberately short. If you need
a full install test, point `NAS_TEST_LIB` at the master volume or a larger disk
and run without a short timeout.

## Using the real master volume

Only do this when `tiny10` is stopped and the iSCSI clients are idle; it is the
same maintenance window the scheduled updater requires. The normal path is:

```bash
ssh nas-test
sudo ~/nas_updater/update_all_games.py --only steam --dry-run
sudo ~/nas_updater/update_all_games.py --only steam
```

To test uncommitted code through the full root/mount path, add a temporary
systemd drop-in that points the manual unit at the dev checkout:

```bash
ssh nas-test
sudo systemctl edit nas-game-manager-manual.service
# [Service]
# WorkingDirectory=/home/nasuser/nas_updater-dev
# ExecStart=
# ExecStart=/usr/bin/python3 /home/nasuser/nas_updater-dev/manage_games.py --install-steam <appid> ...
```

Remove the drop-in (`sudo systemctl revert ...`) afterwards. Prefer the
scratch-library repro first; only use the master when you need to verify the
real systemd/root/mount path.

## Promoting a fix

Production on the NAS is a git checkout of the same repository:

```bash
git commit -am "fix: ..."
git push origin main

ssh nas-test 'cd ~/nas_updater && git pull --ff-only'
```

The scheduled timers pick up the new code on their next run. No service restart
is needed for the Python scripts; the timers invoke them fresh each time.

## Notes

- `dev/nas` excludes `.git`, `.env`, and `dev/nas.env` from the sync. Create a
  `.env` in `~/nas_updater-dev` only if a test needs it.
- The NAS runs Python 3.14.8; this PC runs 3.14.11. Unit tests pass on both.
- `./dev/nas status` shows the dev copy, free space, and timer state.
