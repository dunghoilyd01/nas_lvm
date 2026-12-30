#Requires -Version 5.1
<#
  NAS Game Client — Dynamic Local C:\GameData Redirect & Junction Sync (Windows)
  Runs automatically on every logon once installed with -InstallTask.
  Reads <GameDrive>\.nas_client_local_paths.txt (plain-text list updated by NAS / AI Mode)
  and ensures every listed config & shader-cache folder redirects to local storage
  on this PC's thin clone without ever editing this script again.

  Usage:
    .\setup-windows-client.ps1 -InstallTask                               # Interactive File Explorer picker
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

function Show-ExplorerFolderPicker([string]$Title, [string]$InitialPath) {
    if (-not [Environment]::UserInteractive) { return @{ Supported = $false; Cancelled = $false; Path = $null } }
    if ($env:SSH_CONNECTION -or $env:SSH_TTY) { return @{ Supported = $false; Cancelled = $false; Path = $null } }

    # Primary: native Windows File Explorer folder picker (IFileOpenDialog + FOS_PICKFOLDERS).
    try {
        if (-not ('NasClientUi.ExplorerFolderPicker' -as [type])) {
            $pickerCs = @'
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Threading;

namespace NasClientUi
{
    [ComImport]
    [Guid("DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7")]
    internal class FileOpenDialogRCW { }

    [ComImport]
    [Guid("42f85136-db7e-439c-85f1-e4075d135fc8")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IFileDialog
    {
        [PreserveSig] int Show([In] IntPtr hwndOwner);
        void SetFileTypes([In] uint cFileTypes, [In] IntPtr rgFilterSpec);
        void SetFileTypeIndex([In] uint iFileType);
        void GetFileTypeIndex(out uint piFileType);
        void Advise([In] IntPtr pfde, out uint pdwCookie);
        void Unadvise([In] uint dwCookie);
        void SetOptions([In] uint fos);
        void GetOptions(out uint pfos);
        void SetDefaultFolder([In, MarshalAs(UnmanagedType.Interface)] IShellItem psi);
        void SetFolder([In, MarshalAs(UnmanagedType.Interface)] IShellItem psi);
        void GetFolder([MarshalAs(UnmanagedType.Interface)] out IShellItem ppsi);
        void GetCurrentSelection([MarshalAs(UnmanagedType.Interface)] out IShellItem ppsi);
        void SetFileName([In, MarshalAs(UnmanagedType.LPWStr)] string pszName);
        void GetFileName([MarshalAs(UnmanagedType.LPWStr)] out string pszName);
        void SetTitle([In, MarshalAs(UnmanagedType.LPWStr)] string pszTitle);
        void SetOkButtonLabel([In, MarshalAs(UnmanagedType.LPWStr)] string pszText);
        void SetFileNameLabel([In, MarshalAs(UnmanagedType.LPWStr)] string pszLabel);
        void GetResult([MarshalAs(UnmanagedType.Interface)] out IShellItem ppsi);
        void AddPlace([In, MarshalAs(UnmanagedType.Interface)] IShellItem psi, [In] int fdap);
        void SetDefaultExtension([In, MarshalAs(UnmanagedType.LPWStr)] string pszDefaultExtension);
        void Close([In] int hr);
        void SetClientGuid([In] ref Guid guid);
        void ClearClientData();
        void SetFilter([In] IntPtr pFilter);
    }

    [ComImport]
    [Guid("43826d1e-e718-42ee-bc55-a1e261c37bfe")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IShellItem
    {
        void BindToHandler([In] IntPtr pbc, [In] ref Guid bhid, [In] ref Guid riid, out IntPtr ppv);
        void GetParent([MarshalAs(UnmanagedType.Interface)] out IShellItem ppsi);
        void GetDisplayName([In] uint sigdnName, out IntPtr ppszName);
        void GetAttributes([In] uint sfgaoMask, out uint psfgaoAttribs);
        void Compare([In, MarshalAs(UnmanagedType.Interface)] IShellItem psi, [In] uint hint, out int piOrder);
    }

    public static class ExplorerFolderPicker
    {
        [DllImport("user32.dll")]
        private static extern IntPtr GetForegroundWindow();

        [DllImport("kernel32.dll")]
        private static extern IntPtr GetConsoleWindow();

        [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = true)]
        private static extern int SHCreateItemFromParsingName(
            [MarshalAs(UnmanagedType.LPWStr)] string pszPath,
            IntPtr pbc,
            [In] ref Guid riid,
            [MarshalAs(UnmanagedType.Interface)] out IShellItem ppv);

        private const uint FOS_NOCHANGEDIR = 0x00000008;
        private const uint FOS_PICKFOLDERS = 0x00000020;
        private const uint FOS_FORCEFILESYSTEM = 0x00000040;
        private const uint FOS_PATHMUSTEXIST = 0x00000800;
        private const uint SIGDN_FILESYSPATH = 0x80058000;
        private const int ERROR_CANCELLED = unchecked((int)0x800704C7);

        private static string ResolveExistingFolder(string initialPath)
        {
            if (string.IsNullOrWhiteSpace(initialPath)) return null;
            string p = initialPath.Trim();
            if (p.Length == 2 && p[1] == ':') p = p + "\\";
            try
            {
                while (!string.IsNullOrEmpty(p))
                {
                    if (Directory.Exists(p)) return p;
                    string parent = Path.GetDirectoryName(p);
                    if (string.IsNullOrEmpty(parent) || string.Equals(parent, p, StringComparison.OrdinalIgnoreCase)) break;
                    p = parent;
                }
            }
            catch { }
            return null;
        }

        private static string ShowOnCurrentThread(string title, string initialPath)
        {
            IFileDialog dialog = (IFileDialog)new FileOpenDialogRCW();
            IShellItem initItem = null;
            IShellItem resultItem = null;
            try
            {
                uint options;
                dialog.GetOptions(out options);
                dialog.SetOptions(options | FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST | FOS_NOCHANGEDIR);
                if (!string.IsNullOrEmpty(title)) dialog.SetTitle(title);
                dialog.SetOkButtonLabel("Select Folder");

                string startDir = ResolveExistingFolder(initialPath);
                if (!string.IsNullOrEmpty(startDir))
                {
                    Guid shellItemIid = new Guid("43826d1e-e718-42ee-bc55-a1e261c37bfe");
                    if (SHCreateItemFromParsingName(startDir, IntPtr.Zero, ref shellItemIid, out initItem) == 0 && initItem != null)
                    {
                        dialog.SetFolder(initItem);
                    }
                }

                IntPtr owner = GetForegroundWindow();
                if (owner == IntPtr.Zero) owner = GetConsoleWindow();
                int hr = dialog.Show(owner);
                if (hr == ERROR_CANCELLED) return null;
                if (hr != 0) Marshal.ThrowExceptionForHR(hr);

                dialog.GetResult(out resultItem);
                if (resultItem == null) return null;
                IntPtr pszPath;
                resultItem.GetDisplayName(SIGDN_FILESYSPATH, out pszPath);
                try
                {
                    return Marshal.PtrToStringUni(pszPath);
                }
                finally
                {
                    if (pszPath != IntPtr.Zero) Marshal.FreeCoTaskMem(pszPath);
                }
            }
            finally
            {
                if (resultItem != null) Marshal.ReleaseComObject(resultItem);
                if (initItem != null) Marshal.ReleaseComObject(initItem);
                if (dialog != null) Marshal.ReleaseComObject(dialog);
            }
        }

        public static string PickFolder(string title, string initialPath)
        {
            if (Thread.CurrentThread.GetApartmentState() == ApartmentState.STA)
            {
                return ShowOnCurrentThread(title, initialPath);
            }
            string picked = null;
            Exception err = null;
            Thread t = new Thread(delegate()
            {
                try { picked = ShowOnCurrentThread(title, initialPath); }
                catch (Exception ex) { err = ex; }
            });
            t.SetApartmentState(ApartmentState.STA);
            t.Start();
            t.Join();
            if (err != null) throw err;
            return picked;
        }
    }
}
'@
            Add-Type -TypeDefinition $pickerCs -Language CSharp -ErrorAction Stop
        }
        $picked = [NasClientUi.ExplorerFolderPicker]::PickFolder($Title, $InitialPath)
        return @{ Supported = $true; Cancelled = ([string]::IsNullOrWhiteSpace($picked)); Path = $picked }
    } catch {
        # Fall back to WinForms FolderBrowserDialog if C# Add-Type or COM dialog is unavailable.
    }

    if ([Threading.Thread]::CurrentThread.ApartmentState -ne 'STA') {
        return @{ Supported = $false; Cancelled = $false; Path = $null }
    }
    try {
        Add-Type -AssemblyName System.Windows.Forms -ErrorAction Stop
        $dlg = New-Object System.Windows.Forms.FolderBrowserDialog
        $dlg.Description = $Title
        $dlg.ShowNewFolderButton = $true
        $seed = $InitialPath
        if ($seed -match '^[A-Za-z]:$') { $seed = "$seed\" }
        while ($seed -and -not (Test-Path -LiteralPath $seed -PathType Container)) {
            $parent = Split-Path -Parent $seed
            if (-not $parent -or $parent -eq $seed) { $seed = ''; break }
            $seed = $parent
        }
        if ($seed) { $dlg.SelectedPath = $seed }
        $owner = New-Object System.Windows.Forms.Form
        $owner.TopMost = $true
        try {
            $res = $dlg.ShowDialog($owner)
            if ($res -eq [System.Windows.Forms.DialogResult]::OK -and -not [string]::IsNullOrWhiteSpace($dlg.SelectedPath)) {
                return @{ Supported = $true; Cancelled = $false; Path = $dlg.SelectedPath }
            }
            return @{ Supported = $true; Cancelled = $true; Path = $null }
        } finally {
            $owner.Dispose()
            $dlg.Dispose()
        }
    } catch {
        return @{ Supported = $false; Cancelled = $false; Path = $null }
    }
}

function Request-InteractiveFolderPath(
    [string]$Label,
    [string]$DialogTitle,
    [string]$SuggestedPath,
    [string]$HintText,
    [switch]$DisallowDriveRoot,
    [string]$NoOverlapWith = ''
) {
    $canUseGui = [Environment]::UserInteractive -and (-not $env:SSH_CONNECTION) -and (-not $env:SSH_TTY)
    while ($true) {
        if ($canUseGui) {
            Write-Host "Opening Windows File Explorer: $DialogTitle [$HintText]" -ForegroundColor Cyan
        }
        $pick = Show-ExplorerFolderPicker $DialogTitle $SuggestedPath
        $candidate = $null
        if ($pick -and $pick.Supported) {
            if (-not $pick.Cancelled -and $pick.Path) {
                $candidate = $pick.Path
            } else {
                $entered = Read-Host "File Explorer cancelled. Enter $Label [$HintText] (press Enter to accept, or Ctrl+C to abort)"
                $candidate = if ([string]::IsNullOrWhiteSpace($entered)) { $SuggestedPath } else { $entered }
            }
        } else {
            $entered = Read-Host "Enter $Label [$HintText] (press Enter to accept)"
            $candidate = if ([string]::IsNullOrWhiteSpace($entered)) { $SuggestedPath } else { $entered }
        }
        try {
            $norm = Normalize-WindowsMountPath $candidate $Label
            if ($DisallowDriveRoot -and ($norm -match '^[A-Za-z]:$')) {
                throw "Invalid $Label '$norm'. Please choose a subfolder (e.g. C:\GameData), not a drive root."
            }
            if ($NoOverlapWith -and (Test-PathsOverlap $NoOverlapWith $norm)) {
                throw "$Label ('$norm') cannot be the same as or inside the mounted NAS game path ('$NoOverlapWith'). Pick a separate local SSD folder (e.g. C:\LocalGameData)."
            }
            Write-Host "Selected ${Label}: $norm" -ForegroundColor Green
            return $norm
        } catch {
            Write-Warning "$_"
            Write-Host "Please choose a valid folder (or press Ctrl+C to abort)." -ForegroundColor Yellow
        }
    }
}

# Prompt for mounted NAS game drive/path if caller did not pass -GameDrive.
$driveWasPassed = $PSBoundParameters.ContainsKey('GameDrive') -and (-not [string]::IsNullOrWhiteSpace($GameDrive))
if (-not $driveWasPassed) {
    $detectedDrive = Find-MountedNasGameDrive
    $suggestedDrive = if ($detectedDrive) { $detectedDrive } else { $DefaultGameDrive }
    if ([Environment]::UserInteractive) {
        $hint = if ($detectedDrive) { "auto-detected: $detectedDrive" } else { "default: $suggestedDrive" }
        $GameDrive = Request-InteractiveFolderPath -Label 'GameDrive' -DialogTitle "Select mounted NAS game drive or folder ($hint)" -SuggestedPath $suggestedDrive -HintText $hint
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
        $InstallDir = Request-InteractiveFolderPath -Label 'InstallDir' -DialogTitle "Select local SSD folder for script & GameData (default: $DefaultInstallDir)" -SuggestedPath $DefaultInstallDir -HintText "default: $DefaultInstallDir" -DisallowDriveRoot -NoOverlapWith $GameDriveRoot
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
    Set-Content -LiteralPath $vbsPath -Value $vbsContent -Encoding Unicode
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
            if ($slug.Length -gt 48) {
                $sha1 = [System.Security.Cryptography.SHA1]::Create()
                try {
                    $hashBytes = $sha1.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($rel))
                    $h6 = ([System.BitConverter]::ToString($hashBytes) -replace '-', '').ToLowerInvariant().Substring(0, 6)
                } finally {
                    $sha1.Dispose()
                }
                $tail = $slug.Substring($slug.Length - 41).Trim('-')
                $slug = if ($tail) { "$tail-$h6" } else { "item-$h6" }
            }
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

$BlockedTop = @('windows', 'program files', 'program files (x86)', 'programdata', '$recycle.bin', 'system volume information', 'boot', 'efi', 'recovery', '.git', '.nas_winlinks', '.nas_winlinks_client', '.nas_defaults', '.nas_ai_backups')
$AllowedTargets = @{}
foreach ($fb in $Fallback) { $AllowedTargets[$fb.windows_target.ToLowerInvariant()] = $true }
$InstallDirPrefix = ($InstallDir.TrimEnd('\') + '\').ToLowerInvariant()
$DriveReady = Test-NasVolumeMounted $GameDriveRoot
$ConfigFileExtensions = @(
    '.ini', '.cfg', '.conf', '.json', '.xml', '.yaml', '.yml',
    '.toml', '.properties', '.sav', '.save', '.dat', '.db',
    '.sqlite', '.sqlite3', '.vdf', '.prefs', '.plist', '.bin',
    '.reg', '.inf', '.txt', '.config', '.settings', '.options',
    '.profile', '.lua', '.sol'
)
function Normalize-JunctionComparePath([string]$Path) {
    $p = ([string]$Path).Trim().Replace('/', '\')
    if ($p.StartsWith('\??\') -or $p.StartsWith('\\?\')) { $p = $p.Substring(4) }
    while ($p.Length -gt 3 -and $p.EndsWith('\')) { $p = $p.Substring(0, $p.Length - 1) }
    return $p.ToLowerInvariant()
}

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

    if (-not $DriveReady) {
        continue
    }
    if (-not $relOk) {
        continue
    }

    $linkPath = Join-Path $GameDriveRoot $relWin
    $parentDir = Split-Path -Parent $linkPath
    $linkItem = Get-Item -LiteralPath $linkPath -Force -ErrorAction SilentlyContinue
    $linkExists = ($null -ne $linkItem) -or (Test-Path -LiteralPath $linkPath)
    $linkIsLeaf = Test-Path -LiteralPath $linkPath -PathType Leaf
    $linkIsContainer = Test-Path -LiteralPath $linkPath -PathType Container
    $targetExists = Test-Path -LiteralPath $target
    $targetIsLeaf = Test-Path -LiteralPath $target -PathType Leaf
    $targetIsContainer = Test-Path -LiteralPath $target -PathType Container
    $relExt = [System.IO.Path]::GetExtension($relWin)
    $relExtLower = if ($relExt) { $relExt.ToLowerInvariant() } else { '' }
    $targetExt = [System.IO.Path]::GetExtension($target)
    $targetExtLower = if ($targetExt) { $targetExt.ToLowerInvariant() } else { '' }
    $looksLikeSingleFile = ($ConfigFileExtensions -contains $relExtLower) -or ($ConfigFileExtensions -contains $targetExtLower)

    if ($linkIsLeaf -or $targetIsLeaf -or ((-not $linkExists) -and (-not $targetExists) -and $looksLikeSingleFile)) {
        # Single-file client-local config: keep local copy under $InstallDir (avoid brittle file symlinks).
        if ($targetIsContainer) {
            Write-Warning "Skipping single-file redirect '$relPath': local target '$target' is an existing directory."
            continue
        }
        if ($linkIsContainer -and (-not $linkIsLeaf)) {
            Write-Warning "Skipping single-file redirect '$relPath': volume path '$linkPath' is an existing directory."
            continue
        }
        if ($linkIsLeaf) {
            $targetParent = Split-Path -Parent $target
            if ($targetParent -and -not (Test-Path -LiteralPath $targetParent)) {
                New-Item -ItemType Directory -Force -Path $targetParent | Out-Null
            }
            if ($targetIsLeaf) {
                Copy-Item -LiteralPath $target -Destination $linkPath -Force -ErrorAction SilentlyContinue
                Write-Host "[FILE]  $target -> $linkPath" -ForegroundColor Cyan
            } else {
                Copy-Item -LiteralPath $linkPath -Destination $target -Force -ErrorAction SilentlyContinue
                Write-Host "[SEED]  $linkPath -> $target" -ForegroundColor Green
            }
        } elseif ($targetIsLeaf) {
            if ($parentDir -and (Test-Path -LiteralPath $parentDir -PathType Container)) {
                Copy-Item -LiteralPath $target -Destination $linkPath -Force -ErrorAction SilentlyContinue
                Write-Host "[FILE]  $target -> $linkPath" -ForegroundColor Cyan
            }
        }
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
            Get-ChildItem -LiteralPath $defDir -Force -ErrorAction SilentlyContinue | ForEach-Object {
                Copy-Item -LiteralPath $_.FullName -Destination $target -Recurse -Force -ErrorAction SilentlyContinue
            }
            Write-Host "[SEED]  $defDir -> $target" -ForegroundColor Green
        }
    }

    # Automatically wire NTFS directory junction on this PC's thin clone for any new entry.
    if (-not (Test-Path -LiteralPath $parentDir -PathType Container)) {
        continue
    }
    $item = Get-Item -LiteralPath $linkPath -Force -ErrorAction SilentlyContinue
    if ($null -ne $item) {
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            $rawTargets = @($item.Target | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) })
            if ($rawTargets.Count -eq 0) {
                continue
            }
            $curTargetNorm = Normalize-JunctionComparePath ([string]$rawTargets[0])
            $wantTargetNorm = Normalize-JunctionComparePath $target
            if ($curTargetNorm -eq $wantTargetNorm) {
                continue
            }
            Write-Host "[RELINK] $linkPath ($($rawTargets[0]) -> $target)" -ForegroundColor Yellow
            if ($item.PSIsContainer) {
                [System.IO.Directory]::Delete($linkPath)
            } else {
                [System.IO.File]::Delete($linkPath)
            }
        } else {
            $hasLocal = Get-ChildItem -LiteralPath $target -Force -ErrorAction SilentlyContinue
            if ($r.seed_defaults -and (-not $hasLocal)) {
                Get-ChildItem -LiteralPath $linkPath -Force -ErrorAction SilentlyContinue | ForEach-Object {
                    Copy-Item -LiteralPath $_.FullName -Destination $target -Recurse -Force -ErrorAction SilentlyContinue
                }
            }
            Remove-Item -LiteralPath $linkPath -Recurse -Force
        }
    }
    try {
        New-Item -ItemType Junction -Path $linkPath -Target $target | Out-Null
        Write-Host "[LINK]  $linkPath -> $target" -ForegroundColor Cyan
    } catch {
        Write-Warning "Could not create junction $linkPath -> ${target}: $_"
    }
}
Write-Host "$InstallDir & clone redirects are ready." -ForegroundColor Green
