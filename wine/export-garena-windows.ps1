#Requires -Version 5.1
<#
  Export Garena Metadata & Registry to NAS Master Drive (`export-garena-windows.ps1`)

  Run ONCE on a Windows gaming PC (or tiny10) with the NAS master drive
  mounted as E:\ via iSCSI after installing Garena and locating FC Online on E:\.
  The NAS Wine updater can then import E:\_garena_pdata without needing Garena
  login on the NAS.

  Usage:
    .\wine\export-garena-windows.ps1                      # Export ProgramData\Garena + registry to E:\_garena_pdata
    .\wine\export-garena-windows.ps1 -IncludeGarenaApp    # Also copy Garena launcher binaries for offline NAS seed
    .\wine\export-garena-windows.ps1 -GameDrive D:        # Specify custom drive letter
#>
param(
    [string]$GameDrive = 'E:',
    [switch]$IncludeGarenaApp
)

$ErrorActionPreference = 'Stop'
$GameDrive = $GameDrive.Trim().TrimEnd('\')
if ($GameDrive -notmatch '^[A-Za-z]:$') {
    throw "Invalid GameDrive '$GameDrive'. Expected a drive letter like E:."
}
$GameDriveRoot = "$GameDrive\"
if ($GameDrive.ToUpperInvariant() -ne 'E:') {
    Write-Warning "GameDrive is '$GameDrive' (NAS Wine maps the master volume as E: by default)."
}
if (-not (Test-Path -LiteralPath $GameDriveRoot -PathType Container)) {
    throw "Game drive '$GameDriveRoot' is not mounted. Connect the NAS master drive first."
}

$pdataSrc = Join-Path $env:ProgramData 'Garena'
if (-not (Test-Path -LiteralPath $pdataSrc -PathType Container)) {
    throw "Garena metadata folder not found at '$pdataSrc'. Install Garena and locate FC Online on this PC first."
}

$pdataDst = Join-Path $GameDriveRoot '_garena_pdata'
New-Item -ItemType Directory -Force -Path $pdataDst | Out-Null
Write-Host "[*] Syncing Garena metadata '$pdataSrc' -> '$pdataDst'..." -ForegroundColor Cyan
& robocopy $pdataSrc $pdataDst /MIR /R:2 /W:2 /XF _garena_reg.reg /XD _garena_app | Out-Null
if ($LASTEXITCODE -ge 8) {
    throw "Robocopy metadata export failed with exit code $LASTEXITCODE."
}

$regDst = Join-Path $pdataDst '_garena_reg.reg'
$regChunks = New-Object System.Collections.Generic.List[string]
$regChunks.Add('Windows Registry Editor Version 5.00')
$exportedAny = $false

foreach ($rk in @('HKLM\SOFTWARE\WOW6432Node\Garena', 'HKLM\SOFTWARE\Garena', 'HKCU\Software\Garena')) {
    $tmpReg = Join-Path $env:TEMP ("garena_exp_" + [Guid]::NewGuid().ToString('N') + '.reg')
    try {
        & reg.exe export $rk $tmpReg /y 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $tmpReg)) {
            $sr = New-Object System.IO.StreamReader($tmpReg, [System.Text.Encoding]::Unicode, $true)
            try {
                $rawText = $sr.ReadToEnd()
            } finally {
                $sr.Dispose()
            }
            $rawLines = $rawText -split "\r?\n"
            $body = @($rawLines | Where-Object { $_ -notmatch '^Windows Registry Editor' })
            if ($body.Count -gt 0) {
                $regChunks.Add('')
                foreach ($ln in $body) { $regChunks.Add($ln) }
                $exportedAny = $true
            }
        }
    } finally {
        Remove-Item -LiteralPath $tmpReg -Force -ErrorAction SilentlyContinue
    }
}

if ($exportedAny) {
    [System.IO.File]::WriteAllText($regDst, ($regChunks -join "`r`n") + "`r`n", [System.Text.Encoding]::Unicode)
    Write-Host "[+] Exported Garena registry keys -> $regDst" -ForegroundColor Green
} else {
    Write-Warning "No Garena registry keys were found to export."
}

if ($IncludeGarenaApp) {
    $appSrcCandidates = @(
        'C:\Program Files (x86)\Garena\Garena',
        'C:\Program Files\Garena\Garena'
    )
    $appSrc = $appSrcCandidates | Where-Object { Test-Path -LiteralPath (Join-Path $_ 'Garena.exe') } | Select-Object -First 1
    if ($appSrc) {
        $appDst = Join-Path $pdataDst '_garena_app'
        New-Item -ItemType Directory -Force -Path $appDst | Out-Null
        Write-Host "[*] Copying Garena launcher binaries '$appSrc' -> '$appDst'..." -ForegroundColor Cyan
        & robocopy $appSrc $appDst /MIR /R:2 /W:2 /XD Logs logs cache | Out-Null
        if ($LASTEXITCODE -ge 8) {
            throw "Robocopy Garena app copy failed with exit code $LASTEXITCODE."
        }
    } else {
        Write-Warning "Garena.exe not found under Program Files; skipped -IncludeGarenaApp."
    }
}

Write-Host "[+] Garena export complete! Disconnect this PC iSCSI session and run on the NAS:" -ForegroundColor Green
Write-Host "    sudo ./wine/update-wine.sh --import" -ForegroundColor Cyan
