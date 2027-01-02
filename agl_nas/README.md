# Anime Games Launcher (AGL) Headless Integration (`agl_nas/`)

This subsystem integrates the community [Anime Games Launcher](https://github.com/an-anime-team/anime-games-launcher)
game integrations into the NAS updater using the **Option A** architecture:
a small pinned headless runner built from upstream AGL crates, driven by a
Python-stdlib NAS wrapper.

Games are published in the community
[`game-integrations`](https://github.com/an-anime-team/game-integrations)
registry. The NAS does **not** reimplement each game protocol in Python; it
loads the published Luau integration, resolves its package/dependency hashes,
sets the sandbox data directory, and executes the integration's
`get_actions_pipeline()` headlessly.

HoYoPlay titles (Genshin Impact, Honkai: Star Rail, Zenless Zone Zero, Petit
Planet, Honkai Impact 3rd) remain owned by the existing `hoyo_sophon/` updater.
In the Cockpit **AGL** tab, clicking **Install** on a HoYo-managed row redirects
to the **HoYoPlay** tab instead of starting an AGL install.

## Build the headless runner

Run as your normal NAS user (`NAS_RUN_AS_USER`, not root):

```bash
./agl_nas/setup_backend.sh
```

The script pins upstream Anime Games Launcher `v2.4.0` (override with
`AGL_UPSTREAM_REF=...`), adds the `agl-nas-runner` crate from
`agl_nas/runner/`, builds it in release mode, and installs:

```text
agl_nas/bin/agl-nas-runner
```

Override the binary path with `AGL_NAS_RUNNER_BIN=/path/to/agl-nas-runner`.
It requires `git`, `cargo`, and `rustc` at build time; the compiled runner has
no Python package dependencies.

## Data layout

By default the AGL data root is `AnimeGames/` inside the master volume
(override with `NAS_AGL_SUBDIR`). Game files are installed directly under the
game's display name; AGL runtime support data is kept in the hidden `.agl/`
helper directory:

```text
AnimeGames/
├── Silver Palace/      # game data folder (manifest title, case preserved)
├── Arknights/
├── Factorio/
├── ...                 # one folder per installed AGL game
└── .agl/
    ├── packages/
    │   ├── resources/  # AGL content-addressed package resources
    │   ├── temporary/  # downloader / archive temp files
    │   ├── modules/    # AGL runtime module storage
    │   └── locks/      # reserved for package lock files
    ├── settings/       # AGL integrations settings SQLite DB
    ├── sophon-tools/   # HoYo-style helper binary cache
    ├── secrets.db      # AGL runtime secrets DB (reserved)
    ├── cache/          # AGL registry/manifest cache
    └── state.json      # NAS-side installed metadata
```

## CLI

```bash
# List the published AGL catalog (read-only, no mount required)
./agl_nas/agl_nas_updater.py --list

# Scan installed AGL games under a mounted master folder
./agl_nas/agl_nas_updater.py /mnt/game_master/AnimeGames --check-only

# Install / update a game (optional :edition suffix)
./agl_nas/agl_nas_updater.py /mnt/game_master/AnimeGames --install silver-palace
./agl_nas/agl_nas_updater.py /mnt/game_master/AnimeGames --install factorio:standard

# Update all installed non-HoYo AGL games
./agl_nas/agl_nas_updater.py /mnt/game_master/AnimeGames --cli

# Set an integration setting (for example Factorio credentials)
./agl_nas/agl_nas_updater.py /mnt/game_master/AnimeGames \
  --set-setting factorio credentials.username '"my-user"'
./agl_nas/agl_nas_updater.py /mnt/game_master/AnimeGames \
  --set-setting factorio credentials.token '"my-token"'

# Uninstall from the AGL data root
./agl_nas/agl_nas_updater.py /mnt/game_master/AnimeGames --uninstall silver-palace --yes
```

Through the main manager/orchestrator:

```bash
sudo ./manage_games.py --agl
sudo ./manage_games.py --install-agl silver-palace
sudo ./manage_games.py --uninstall-agl silver-palace
sudo ./update_all_games.py --only agl
```

## Current scope / notes

- AGL integrations are community code and may download external helper tools
  (`sophon-tools`, Proton/umu, game installers). The runner executes as the
  configured unprivileged NAS user; only the `AnimeGames/` data root is passed
  as the sandbox workspace.
- The headless runner runs a download-only build: it replaces `lua-proton` with
  a headless stub so integrations skip Proton/umu/prefix prerequisites and go
  straight to the base-game download pipeline. Launching games remains outside
  the NAS updater's scope.
- NIKKE downloads and runs a Windows installer through Proton/umu and should be
  treated as experimental on a headless NAS. Factorio requires account
  credentials stored through `--set-setting` (or the AGL settings SQLite DB).
- The registry is fetched from upstream `master` and cached under
  `AnimeGames/.cache/`; use `AGL_REGISTRY_URL` to point at a pinned mirror.
