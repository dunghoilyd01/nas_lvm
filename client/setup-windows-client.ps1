#Requires -Version 5.1
<#
  NAS Game Client — Dynamic Local C:\GameData Redirect & Junction Sync (Windows)
  Runs automatically on every logon once installed with -InstallTask.
  Reads <GameDrive>\.nas_client_local_paths.txt (plain-text list updated by NAS / AI Mode)
  and ensures every listed config & shader-cache folder redirects to local storage
  on this PC's thin clone without ever editing this script again.

  Usage:
    .\setup-windows-client.ps1 -InstallTask                               # Interactive prompts
    .\setup-windows-client.ps1 -GameDrive E: -InstallTask                 # Explicit game drive
    .\setup-windows-client.ps1 -GameDrive D: -InstallDir D:\GameData -InstallTask
#>
param(
    [string]$GameDrive = '',
    [string]$InstallDir = '',
    [int]$WaitDriveSeconds = 20,
    [switch]$InstallTask
)
$ErrorActionPreference = 'Stop'
$DefaultGameDrive = 'E:'
$DefaultInstallDir = 'C:\GameData'

function Test-NasVolumeMounted([string]$RootPath) {
    if (-not (Test-Path -LiteralPath $RootPath -PathType Container)) { return $false }
    if ((Test-Path -LiteralPath (Join-Path $RootPath '.nas_client_local_paths.txt')) -or
        (Test-Path -LiteralPath (Join-Path $RootPath '.nas_redirects.json')) -or
        (Test-Path -LiteralPath (Join-Path $RootPath 'SteamLibrary')) -or
        (Test-Path -LiteralPath (Join-Path $RootPath 'hoyo'))) {
        return $true
    }
    return $false
}

function Find-MountedNasGameDrive {
    $candidates = @()
    try {
        $drives = Get-PSDrive -PSProvider FileSystem | Where-Object {
            $_.Name -match '^[A-Za-z]$' -and $_.Name.ToUpperInvariant() -ne 'C'
        }
        foreach ($d in $drives) {
            $candidates += "$($d.Name.ToUpperInvariant()):\"
        }
    } catch {}
    # Also discover NTFS mounted folder volumes (e.g. C:\NasGames) that have no drive letter.
    try {
        $vols = Get-CimInstance -ClassName Win32_Volume -ErrorAction SilentlyContinue | Where-Object {
            (-not $_.DriveLetter) -and $_.Name -and ($_.Name -match '^[A-Za-z]:\\.+')
        }
        foreach ($v in $vols) {
            $candidates += [string]$v.Name
        }
    } catch {}
    foreach ($root in $candidates) {
        if ((Test-Path -LiteralPath (Join-Path $root '.nas_client_local_paths.txt')) -or
            (Test-Path -LiteralPath (Join-Path $root '.nas_redirects.json'))) {
            $clean = $root.TrimEnd('\')
            return $(if ($clean -match '^[A-Za-z]:$') { $clean } else { $clean })
        }
    }
    foreach ($root in $candidates) {
        if ((Test-Path -LiteralPath (Join-Path $root 'SteamLibrary')) -or
            (Test-Path -LiteralPath (Join-Path $root 'hoyo'))) {
            return $root.TrimEnd('\')
        }
    }
    return $null
}

function Test-PathsOverlap([string]$PathA, [string]$PathB) {
    $a = $PathA.TrimEnd('\').ToLowerInvariant()
    $b = $PathB.TrimEnd('\').ToLowerInvariant()
    return ($a -eq $b) -or $a.StartsWith("$b\") -or $b.StartsWith("$a\")
}

function Normalize-WindowsMountPath([string]$Raw, [string]$Label) {
    $val = [string]$Raw
    $val = $val.Trim().Replace('/', '\')
    if ($val -match '^[A-Za-z]$') { $val = "$($val.ToUpperInvariant()):" }
    while ($val.Length -gt 2 -and $val.EndsWith('\')) { $val = $val.Substring(0, $val.Length - 1) }
    if ($val -match '^[A-Za-z]:$') {
        return $val.ToUpperInvariant()
    }
    if ($val -notmatch '^[A-Za-z]:\\[^<>:"/|?*]+$') {
        throw "Invalid ${Label} '$Raw'. Expected a drive letter (e.g. E:) or absolute path (e.g. C:\GameData)."
    }
    if ($val -match '[`$;\&''"\r\n]') {
        throw "Invalid ${Label} '$Raw': contains forbidden characters."
    }
    foreach ($seg in $val.Substring(3).Split('\')) {
        if (-not $seg -or $seg -eq '.' -or $seg -eq '..') {
            throw "Invalid ${Label} '$Raw': path traversal is not allowed."
        }
    }
    return $val.Substring(0, 1).ToUpperInvariant() + $val.Substring(1)
}

# Prompt for mounted NAS game drive/path if caller did not pass -GameDrive.
$driveWasPassed = $PSBoundParameters.ContainsKey('GameDrive') -and (-not [string]::IsNullOrWhiteSpace($GameDrive))
if (-not $driveWasPassed) {
    $detectedDrive = Find-MountedNasGameDrive
    $suggestedDrive = if ($detectedDrive) { $detectedDrive } else { $DefaultGameDrive }
    if ([Environment]::UserInteractive) {
        $hint = if ($detectedDrive) { "auto-detected: $detectedDrive" } else { "default: $suggestedDrive" }
        $entered = Read-Host "Enter mounted NAS game drive or path [$hint] (press Enter to accept)"
        $GameDrive = if ([string]::IsNullOrWhiteSpace($entered)) { $suggestedDrive } else { $entered }
    } else {
        $GameDrive = $suggestedDrive
    }
}
$GameDrive = Normalize-WindowsMountPath $GameDrive 'GameDrive'
$GameDriveRoot = if ($GameDrive -match '^[A-Za-z]:$') { "$GameDrive\" } else { $GameDrive }

# Prompt for local install / GameData folder during -InstallTask if -InstallDir was not passed.
$installDirWasPassed = $PSBoundParameters.ContainsKey('InstallDir') -and (-not [string]::IsNullOrWhiteSpace($InstallDir))
if (-not $installDirWasPassed) {
    if ($InstallTask -and [Environment]::UserInteractive) {
        $enteredDir = Read-Host "Enter local install path for script & GameData [default: $DefaultInstallDir] (press Enter to accept)"
        $InstallDir = if ([string]::IsNullOrWhiteSpace($enteredDir)) { $DefaultInstallDir } else { $enteredDir }
    } else {
        $InstallDir = $DefaultInstallDir
    }
}
$InstallDir = Normalize-WindowsMountPath $InstallDir 'InstallDir'
if ($InstallDir -match '^[A-Za-z]:$') {
    throw "Invalid InstallDir '$InstallDir'. Expected a folder path like C:\GameData."
}
if (Test-PathsOverlap $GameDriveRoot $InstallDir) {
    throw "InstallDir ('$InstallDir') cannot be the same as or inside the mounted NAS game path ('$GameDrive'). Pick a separate local SSD folder (e.g. C:\LocalGameData) so local configs and the logon script are not wiped when the NAS thin clone refreshes."
}

if ($InstallTask) {
    $scriptPath = Join-Path $InstallDir 'sync-nas-gamedata.ps1'
    $vbsPath = Join-Path $InstallDir 'sync-nas-gamedata.vbs'
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    if ($PSCommandPath -and ([IO.Path]::GetFullPath($PSCommandPath) -ne [IO.Path]::GetFullPath($scriptPath))) {
        Copy-Item -LiteralPath $PSCommandPath -Destination $scriptPath -Force
    }
    $vbsContent = 'CreateObject("WScript.Shell").Run "powershell.exe -NoProfile -ExecutionPolicy Bypass -File ""' + $scriptPath + '"" -GameDrive ""' + $GameDrive + '"" -InstallDir ""' + $InstallDir + '""", 0, False'
    Set-Content -LiteralPath $vbsPath -Value $vbsContent -Encoding ASCII
    $action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "//B //Nologo `"$vbsPath`""
    $trigger = New-ScheduledTaskTrigger -AtLogOn
    Register-ScheduledTask -TaskName 'NAS-GameData-Bootstrap' -Action $action -Trigger $trigger -Force | Out-Null
    Write-Host "Installed silent logon Scheduled Task: NAS-GameData-Bootstrap (GameDrive=$GameDrive, InstallDir=$InstallDir)" -ForegroundColor Green
}

# Wait briefly for iSCSI volume to finish mounting after Windows logon.
# For NTFS folder mounts (e.g. C:\NasGames), the empty mountpoint folder already exists
# before iSCSI connects, so wait until NAS markers (SteamLibrary / hoyo / manifest) appear.
for ($w = 0; $w -lt $WaitDriveSeconds -and -not (Test-NasVolumeMounted $GameDriveRoot); $w++) {
    Start-Sleep -Seconds 1
}

$Fallback = @(
    @{ id = 'wuwa_config'; kind = 'config'; master_rel_path = 'SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/Config'; windows_target = 'C:\GameData\WuWa\Config'; seed_defaults = $true }
    @{ id = 'wuwa_pso'; kind = 'shader_cache'; master_rel_path = 'SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/PSO'; windows_target = 'C:\GameData\WuWa\PSO'; seed_defaults = $false }
    @{ id = 'wuwa_localstorage'; kind = 'config'; master_rel_path = 'SteamLibrary/steamapps/common/Wuthering Waves/Client/Saved/LocalStorage'; windows_target = 'C:\GameData\WuWa\LocalStorage'; seed_defaults = $false }
    @{ id = 'steam_shadercache'; kind = 'shader_cache'; master_rel_path = 'SteamLibrary/steamapps/shadercache'; windows_target = 'C:\GameData\Steam\shadercache'; seed_defaults = $false }
)

function Parse-ClientLocalPathsFile([string]$Path, [string]$BaseLocalDir) {
    $out = @()
    if (-not (Test-Path -LiteralPath $Path)) { return $out }
    foreach ($rawLine in (Get-Content -LiteralPath $Path -Encoding UTF8)) {
        $line = [string]$rawLine
        if (-not $line) { continue }
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith('#')) { continue }
        $cols = @($trimmed.Split('|') | ForEach-Object { $_.Trim() })
        if ($cols.Count -lt 2) { continue }
        $kind = $cols[0].ToLowerInvariant()
        if ($kind -notin @('config', 'shader_cache', 'client_only')) { continue }
        $rel = ($cols[1] -replace '\\', '/').Trim('/')
        if (-not $rel) { continue }
        $winTarget = if ($cols.Count -ge 3 -and $cols[2]) { $cols[2] } else { '' }
        $seedDef = if ($cols.Count -ge 4 -and $cols[3]) { $cols[3].ToLowerInvariant() -in @('true', '1', 'yes') } else { $kind -eq 'config' }
        $eid = if ($cols.Count -ge 5 -and $cols[4]) { $cols[4] } else { '' }
        if (-not $eid) {
            $slug = (($rel.ToLowerInvariant()) -replace '[^a-z0-9]+', '-').Trim('-')
            if ($slug.Length -gt 48) { $slug = $slug.Substring($slug.Length - 48).Trim('-') }
            $eid = if ($slug) { $slug } else { 'client-item' }
        }
        if (-not $winTarget) { $winTarget = Join-Path $BaseLocalDir $eid }
        $out += @{
            id = $eid
            kind = $kind
            master_rel_path = $rel
            windows_target = $winTarget
            seed_defaults = $seedDef
        }
    }
    return $out
}

$Items = @()
$txtListPath = Join-Path $GameDriveRoot '.nas_client_local_paths.txt'
if (Test-Path -LiteralPath $txtListPath) {
    try {
        $Items = @(Parse-ClientLocalPathsFile $txtListPath $InstallDir)
    } catch {
        Write-Warning "Could not parse ${txtListPath}: $_"
    }
}

$manifestPath = Join-Path $GameDriveRoot '.nas_redirects.json'
if ($Items.Count -eq 0 -and (Test-Path -LiteralPath $manifestPath)) {
    try {
        $parsed = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($parsed.redirects) { $Items = @($parsed.redirects) }
    } catch {
        Write-Warning "Could not parse $manifestPath; using embedded redirect list."
    }
}
if ($Items.Count -eq 0) { $Items = $Fallback }

$BlockedTop = @('windows', 'program files', 'program files (x86)', 'programdata', '$recycle.bin', 'system volume information', 'boot', 'efi', 'recovery', '.git', '.nas_winlinks', '.nas_winlinks_client', '.nas_defaults')
$AllowedTargets = @{}
foreach ($fb in $Fallback) { $AllowedTargets[$fb.windows_target.ToLowerInvariant()] = $true }
$InstallDirPrefix = ($InstallDir.TrimEnd('\') + '\').ToLowerInvariant()
$DriveReady = Test-NasVolumeMounted $GameDriveRoot

foreach ($r in $Items) {
    $entryId = [string]$r.id
    if ($entryId -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$') {
        Write-Warning "Skipping invalid redirect id '$entryId'."
        continue
    }
    $target = ([string]$r.windows_target).Trim().Replace('/', '\')
    if (-not $target) { continue }
    if ($InstallDir.ToLowerInvariant() -ne $DefaultInstallDir.ToLowerInvariant() -and $target.ToLowerInvariant().StartsWith('c:\gamedata\')) {
        $target = Join-Path $InstallDir $target.Substring(12)
    }
    $segments = $target.Substring([Math]::Min(3, $target.Length)).Split('\')
    $hasBadSeg = $false
    foreach ($seg in $segments) { if ($seg -eq '..' -or $seg -eq '.') { $hasBadSeg = $true; break } }
    $isAllowed = $AllowedTargets.ContainsKey($target.ToLowerInvariant()) -or ($target -match '^[A-Za-z]:\\GameData\\[^<>:"/|?*]+$') -or $target.ToLowerInvariant().StartsWith($InstallDirPrefix)
    if ($hasBadSeg -or -not $isAllowed -or (Test-PathsOverlap $GameDriveRoot $target)) {
        Write-Warning "Skipping untrusted or overlapping redirect target '$target' (must be on local SSD under $InstallDir, outside $GameDrive)."
        continue
    }

    $relPath = ([string]$r.master_rel_path).Trim().Replace('\', '/').Trim('/')
    $relOk = $false
    if ($relPath -and ($relPath -notmatch '[:<>"|?*]') -and ($relPath -notmatch '^/')) {
        $relParts = @($relPath.Split('/') | Where-Object { $_ -and $_ -ne '.' })
        if ($relParts.Count -gt 0 -and -not ($relParts -contains '..') -and ($BlockedTop -notcontains $relParts[0].ToLowerInvariant())) {
            $relOk = $true
            $relWin = ($relParts -join '\')
        }
    }

    if ($DriveReady -and $relOk) {
        $linkPath = Join-Path $GameDriveRoot $relWin
        $parentDir = Split-Path -Parent $linkPath
        if (Test-Path -LiteralPath $linkPath -PathType Leaf) {
            # Single-file client-local config: keep local copy under $InstallDir (avoid brittle file symlinks).
            if (Test-Path -LiteralPath $target -PathType Container) {
                Write-Warning "Skipping single-file redirect '$relPath': local target '$target' is an existing directory."
                continue
            }
            $targetParent = Split-Path -Parent $target
            if ($targetParent -and -not (Test-Path -LiteralPath $targetParent)) {
                New-Item -ItemType Directory -Force -Path $targetParent | Out-Null
            }
            if (Test-Path -LiteralPath $target -PathType Leaf) {
                Copy-Item -LiteralPath $target -Destination $linkPath -Force -ErrorAction SilentlyContinue
                Write-Host "[FILE]  $target -> $linkPath" -ForegroundColor Cyan
            } else {
                Copy-Item -LiteralPath $linkPath -Destination $target -Force -ErrorAction SilentlyContinue
                Write-Host "[SEED]  $linkPath -> $target" -ForegroundColor Green
            }
            continue
        }
    }

    if (-not $DriveReady) {
        continue
    }
    if (-not (Test-Path -LiteralPath $target)) {
        New-Item -ItemType Directory -Force -Path $target | Out-Null
        Write-Host "[MKDIR] $target" -ForegroundColor Cyan
    }
    if ($r.seed_defaults -and $DriveReady) {
        $defDir = Join-Path (Join-Path $GameDriveRoot '.nas_defaults') $entryId
        $hasFiles = Get-ChildItem -LiteralPath $target -Force -ErrorAction SilentlyContinue
        if ((-not $hasFiles) -and (Test-Path -LiteralPath $defDir)) {
            Copy-Item -Path (Join-Path $defDir '*') -Destination $target -Recurse -Force -ErrorAction SilentlyContinue
            Write-Host "[SEED]  $defDir -> $target" -ForegroundColor Green
        }
    }

    # Automatically wire NTFS directory junction on this PC's thin clone for any new entry.
    if ($DriveReady -and $relOk) {
        $linkPath = Join-Path $GameDriveRoot $relWin
        $parentDir = Split-Path -Parent $linkPath
        if (-not (Test-Path -LiteralPath $parentDir)) {
            continue
        }
        if (Test-Path -LiteralPath $linkPath) {
            $item = Get-Item -LiteralPath $linkPath -Force
            if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                continue
            }
            $hasLocal = Get-ChildItem -LiteralPath $target -Force -ErrorAction SilentlyContinue
            if ($r.seed_defaults -and (-not $hasLocal)) {
                Copy-Item -Path (Join-Path $linkPath '*') -Destination $target -Recurse -Force -ErrorAction SilentlyContinue
            }
            Remove-Item -LiteralPath $linkPath -Recurse -Force
        }
        try {
            New-Item -ItemType Junction -Path $linkPath -Target $target | Out-Null
            Write-Host "[LINK]  $linkPath -> $target" -ForegroundColor Cyan
        } catch {
            Write-Warning "Could not create junction $linkPath -> ${target}: $_"
        }
    }
}
Write-Host "$InstallDir & clone redirects are ready." -ForegroundColor Green
