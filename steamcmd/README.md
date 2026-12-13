# SteamLibrary NAS Auto-Updater (`steamcmd/update_steam_library.py`)

Checks every installed Steam game (`appmanifest_*.acf`) inside a mounted `SteamLibrary` folder against Valve's latest `buildid` and updates outdated or incomplete games **in place** using `steamcmd` on a Linux NAS for Windows client PCs.

## Prerequisites on the Linux NAS

1. **Python 3.10+** (uses Python standard library only — no `pip` packages needed).
2. **SteamCMD** installed on the Linux NAS (e.g., `/opt/steamcmd/steamcmd.sh` or `apt install steamcmd`).
3. **One-time Steam Account Login Cache**:
   Most PC Steam games require an account that owns them (unlike dedicated servers). Log in interactively **once** as the Linux user that will run the script so SteamCMD caches your Steam Guard session token:
   ```bash
   steamcmd +login <your_steam_username> +quit
   ```
4. **Exclusive Mount Warning (LVM / iSCSI)**:
   Ensure `game_master` is **not** mounted read-write by any Windows PC at the same time it is mounted on the Linux NAS. After updating `game_master` and unmounting it on the NAS, recreate/refresh the LVM thin snapshots for idle client PCs so they pick up the new blocks.

## Usage

Make executable:
```bash
chmod +x steamcmd/update_steam_library.py
```

### 1. Check-Only / Dry Run (no files modified)
```bash
./steamcmd/update_steam_library.py /mnt/game_master/SteamLibrary --steam-user <your_steam_username> --check-only
```

Fast HTTP check via `api.steamcmd.net` (no SteamCMD login needed for public store games):
```bash
./steamcmd/update_steam_library.py /mnt/game_master/SteamLibrary --check-method webapi --check-only
```

Exit with code `10` when updates are available (useful for wrapper scripts deciding whether to mount RW / recreate LVM thin clones):
```bash
./steamcmd/update_steam_library.py /mnt/game_master/SteamLibrary --check-method webapi --check-only --fail-on-outdated
```

### 2. Check & Update All Outdated Games
```bash
./steamcmd/update_steam_library.py /mnt/game_master/SteamLibrary --steam-user <your_steam_username>
```

### Key Options

| Flag | Description |
| :--- | :--- |
| `--steam-user <user>` | Steam username, or `auto` to auto-detect your cached SteamCMD login from `config/config.vdf` (or `STEAM_USER` env var; default: `auto`, falls back to `anonymous`). |
| `--platform windows` | Forces `@sSteamCmdForcePlatformType windows` (default: `windows`). |
| `--check-method auto` | `auto` (SteamCMD + `api.steamcmd.net` fallback), `steamcmd`, or `webapi`. |
| `--check-only` | Report status table without downloading or modifying files. |
| `--fail-on-outdated` | With `--check-only`, return exit code `10` if any game needs updating. |
| `--validate` | Run full file hash verification (`validate`) during `app_update`. |
| `--install <appids>` | Install or switch branch for comma-separated Steam game or DLC AppIDs. |
| `--branch <name>` | Branch name for `--install` (switches installed games too, including back to `public`; default: `public`). |
| `--beta-password <pw>` | Optional beta password for password-protected branches (or `STEAM_BETA_PASSWORD`). |
| `--list-branches <appid>` | Print available branches and build IDs for `<appid>` (`--json` for JSON output). |
| `--language <code>` | Depot language for `--install`/updates (e.g. `english`, `japanese`, `tchinese`). Omit (or use `auto`) to prefer English and fall back to a licensed depot only when no explicit language is set. |
| `--appids 730,570` | Only check/update specific comma-separated AppIDs. |
| `--exclude-appids 228980` | Skip specific comma-separated AppIDs. |
| `--steamcmd /path/to/steamcmd.sh` | Explicit path to `steamcmd` binary/script. |
| `--steamcmd-root /path/to/dir` | Explicit SteamCMD runtime directory whose `steamapps` symlink is managed. |
| `--download-staging <dir>` | Put SteamCMD's `downloading`/`temp` folders on a fast case-sensitive filesystem (e.g. ext4) while committing finished files to the NTFS library. Also read from `STEAM_DOWNLOAD_STAGING`. |
| `--no-download-staging` | Disable `STEAM_DOWNLOAD_STAGING` for this run. |

## Language Depots and Free-to-Play Licenses

Some games (for example AppID **4125930**, *Punishing: Gray Raven*) publish **one depot per language** and a region-specific Steam package only grants the depot for that region. Asking SteamCMD for an unlicensed language can silently report success while installing **0 depots**.

The updater therefore:

1. Passes `licenses_print` before and after the per-app commands and parses which depots the account owns. The second dump catches a free-to-play license claimed earlier in the same run.
2. If the requested/default language depot is not licensed, switches to a licensed language and retries automatically **only when no language was explicitly selected** (for example Auto: `english` → `japanese`). An explicit selection is never replaced silently.
3. Fails with a clear "selected depot language is not licensed" message instead of leaving an empty `SizeOnDisk=0` manifest or installing a different language.
4. Runs `app_license_request <appid>` before `app_update` for every non-anonymous install. This claims the **free-to-play app license** automatically for titles the account has not added yet; paid/restricted games still require an account that owns them.

**Limitation:** SteamCMD only exposes `app_license_request <appid>`, not a per-depot request. Steam licenses are package- and region-based, and a depot is downloadable only if the account's package includes it. For a region-split F2P game like AppID **4125930**, requesting the license cannot add another region's language depot (for example, a JP-region package that grants only depot `4125934` will never grant English depot `4125931`). Installing a different language then requires an account whose package includes that depot; `STEAM_USER` must point at that account.

The interactive manager (`manage_games.py` → SteamLibrary → Install) lists the app's real language depots (language, depot ID, size) and lets you pick one. Leaving the prompt blank selects English; enter `auto` to let the updater pick a licensed depot.

## How Windows Compatibility is Preserved

- **In-place layout via Linux symlink**: Instead of `+force_install_dir` (which flattens game files or nests duplicate `steamapps/` directories), the script links `<steamcmd_root>/steamapps -> <SteamLibrary>/steamapps` on the **Linux** filesystem. SteamCMD updates `<SteamLibrary>/steamapps/appmanifest_<appid>.acf` and `<SteamLibrary>/steamapps/common/<Game>` directly without writing Linux symlinks onto NTFS.
- **Metadata protection**: Snapshots and restores `libraryfolder.vdf` / `libraryfolders.vdf` and strips Linux-injected `platform_override_dest` / `platform_override_source` entries so Windows Steam clients immediately recognize the updated games as `Play` without re-verifying.
