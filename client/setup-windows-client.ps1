#Requires -Version 5.1
<#
  NAS Game Client — Local C:\GameData Bootstrap (Windows PC2 / PC3 / tiny10)
  Ensures every local config & shader-cache folder targeted by master junctions
  exists on C: and seeds empty config folders from E:\.nas_defaults\<id>.
  Optional: pass -InstallTask once (Admin) to run automatically on every logon.
#>
param(
    [string]$GameDrive = 'E:',
    [switch]$InstallTask
)
$ErrorActionPreference = 'Stop'
$GameDrive = $GameDrive.TrimEnd('\')

if ($InstallTask) {
    $scriptPath = 'C:\GameData\sync-nas-gamedata.ps1'
    New-Item -ItemType Directory -Force -Path 'C:\GameData' | Out-Null
    if ($PSCommandPath -and ([IO.Path]::GetFullPath($PSCommandPath) -ne [IO.Path]::GetFullPath($scriptPath))) {
        Copy-Item -LiteralPath $PSCommandPath -Destination $scriptPath -Force
    }
    $action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$scriptPath`" -GameDrive $GameDrive"
    $trigger = New-ScheduledTaskTrigger -AtLogOn
    Register-ScheduledTask -TaskName 'NAS-GameData-Bootstrap' -Action $action -Trigger $trigger -Force | Out-Null
    Write-Host 'Installed logon Scheduled Task: NAS-GameData-Bootstrap' -ForegroundColor Green
}

$Fallback = @(
    @{ id = 'wuwa_config'; windows_target = 'C:\GameData\WuWa\Config'; seed_defaults = $true }
    @{ id = 'wuwa_pso'; windows_target = 'C:\GameData\WuWa\PSO'; seed_defaults = $false }
    @{ id = 'wuwa_localstorage'; windows_target = 'C:\GameData\WuWa\LocalStorage'; seed_defaults = $false }
    @{ id = 'steam_shadercache'; windows_target = 'C:\GameData\Steam\shadercache'; seed_defaults = $false }
)

$Items = $Fallback
$manifestPath = Join-Path $GameDrive '.nas_redirects.json'
if (Test-Path -LiteralPath $manifestPath) {
    try {
        $parsed = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($parsed.redirects) { $Items = @($parsed.redirects) }
    } catch {
        Write-Warning "Could not parse $manifestPath; using embedded redirect list."
    }
}

foreach ($r in $Items) {
    $target = [string]$r.windows_target
    if (-not $target) { continue }
    if (-not (Test-Path -LiteralPath $target)) {
        New-Item -ItemType Directory -Force -Path $target | Out-Null
        Write-Host "[MKDIR] $target" -ForegroundColor Cyan
    }
    if ($r.seed_defaults) {
        $defDir = Join-Path (Join-Path $GameDrive '.nas_defaults') ([string]$r.id)
        $hasFiles = Get-ChildItem -LiteralPath $target -Force -ErrorAction SilentlyContinue
        if ((-not $hasFiles) -and (Test-Path -LiteralPath $defDir)) {
            Copy-Item -Path (Join-Path $defDir '*') -Destination $target -Recurse -Force -ErrorAction SilentlyContinue
            Write-Host "[SEED]  $defDir -> $target" -ForegroundColor Green
        }
    }
}
Write-Host 'C:\GameData is ready.' -ForegroundColor Green
