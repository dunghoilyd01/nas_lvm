#Requires -Version 5.1
<#
  NAS Game Master — One-Time Windows Junction Setup (mklink /J)
  Run ONCE on tiny10 (or an admin Windows PC with lv_game_master mounted)
  Target game drive: E:
#>
param(
    [string]$GameDrive = 'E:'
)
$ErrorActionPreference = 'Stop'
$GameDrive = $GameDrive.TrimEnd('\')
if ($GameDrive -notmatch '^[A-Za-z]:$') {
    throw "Invalid GameDrive '$GameDrive'. Expected a drive letter like E:."
}
if (-not (Test-Path "$GameDrive\")) {
    throw "Game drive $GameDrive not found. Pass -GameDrive D: (or mount master first)."
}

$Redirects = @(
    @{ Id = 'wuwa_config'; Kind = 'config'; RelPath = 'SteamLibrary\steamapps\common\Wuthering Waves\Client\Saved\Config'; Target = 'C:\GameData\WuWa\Config'; SeedDefaults = $true }
    @{ Id = 'wuwa_pso'; Kind = 'shader_cache'; RelPath = 'SteamLibrary\steamapps\common\Wuthering Waves\Client\Saved\PSO'; Target = 'C:\GameData\WuWa\PSO'; SeedDefaults = $false }
    @{ Id = 'wuwa_localstorage'; Kind = 'config'; RelPath = 'SteamLibrary\steamapps\common\Wuthering Waves\Client\Saved\LocalStorage'; Target = 'C:\GameData\WuWa\LocalStorage'; SeedDefaults = $false }
    @{ Id = 'steam_shadercache'; Kind = 'shader_cache'; RelPath = 'SteamLibrary\steamapps\shadercache'; Target = 'C:\GameData\Steam\shadercache'; SeedDefaults = $false }
)

foreach ($r in $Redirects) {
    $linkPath = Join-Path $GameDrive $r.RelPath
    $parentDir = Split-Path -Parent $linkPath
    $targetDir = $r.Target
    New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
    if (-not (Test-Path $parentDir)) {
        Write-Host "[SKIP] Parent missing (game not installed yet): $parentDir" -ForegroundColor Yellow
        continue
    }
    if (Test-Path -LiteralPath $linkPath) {
        if (Test-Path -LiteralPath $linkPath -PathType Leaf) {
            Write-Warning "[SKIP] Regular file (not a directory); client script handles single-file redirects: $linkPath"
            continue
        }
        $item = Get-Item -LiteralPath $linkPath -Force
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            Write-Host "[OK]   Already a Windows link: $linkPath" -ForegroundColor Green
            continue
        }
        if ($r.SeedDefaults) {
            $defDir = Join-Path $GameDrive '.nas_defaults'
            $defDir = Join-Path $defDir $r.Id
            New-Item -ItemType Directory -Force -Path $defDir | Out-Null
            Copy-Item -Path (Join-Path $linkPath '*') -Destination $defDir -Recurse -Force -ErrorAction SilentlyContinue
        }
        if (-not (Get-ChildItem -LiteralPath $targetDir -Force -ErrorAction SilentlyContinue)) {
            Copy-Item -Path (Join-Path $linkPath '*') -Destination $targetDir -Recurse -Force -ErrorAction SilentlyContinue
        }
        Remove-Item -LiteralPath $linkPath -Recurse -Force
    }
    Write-Host "[LINK] $linkPath -> $targetDir (NTFS Junction / mklink /J)" -ForegroundColor Cyan
    New-Item -ItemType Junction -Path $linkPath -Target $targetDir | Out-Null
}

# Write BOM-less UTF-8 .nas_redirects.json on the master drive for Windows & Linux clients.
$manifest = @{
    version = 1
    redirects = @($Redirects | ForEach-Object {
        @{
            id = $_.Id
            kind = $_.Kind
            master_rel_path = ($_.RelPath -replace '\\', '/')
            windows_target = $_.Target
            seed_defaults = $_.SeedDefaults
        }
    })
}
$manifestPath = Join-Path $GameDrive '.nas_redirects.json'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($manifestPath, ($manifest | ConvertTo-Json -Depth 5) + "`n", $utf8NoBom)
Write-Host "Done. Manifest written to $manifestPath" -ForegroundColor Green
