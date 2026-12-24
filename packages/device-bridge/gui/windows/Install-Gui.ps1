[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$BundleRoot,
    [Parameter(Mandatory = $true)][string]$ArchivePath
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$commonPath = Join-Path (Join-Path $env:ProgramData 'WindowsDeviceBridge') 'scripts\Common.ps1'
if (-not (Test-Path -LiteralPath $commonPath)) {
    throw 'Device-Bridge is not installed on this computer. Install Device-Bridge first.'
}
. $commonPath
Assert-Administrator

$script:GuiRoot = Join-Path $script:WdbRoot 'gui'
$script:GuiTask = 'WindowsDeviceBridgeGui'
$script:GuiTunnelTask = 'WindowsDeviceBridgeGuiTunnel'
$script:GuiMarker = 'WindowsDeviceBridgeGui:v1'

function Get-CuaInstallRoot {
    param([Parameter(Mandatory = $true)][string]$DeviceId)
    if ($DeviceId -notmatch '^[a-z][a-z0-9-]{1,31}$') { throw 'Invalid device identity.' }
    return Join-Path (Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'DeviceBridgeCua') $DeviceId
}

function Test-CuaAuthenticodeSignature {
    param([Parameter(Mandatory = $true)][string]$Path, [Parameter(Mandatory = $true)][string]$SignerOrg)
    $sig = Get-AuthenticodeSignature -LiteralPath $Path
    if ($sig.Status -ne 'Valid' -or -not $sig.SignerCertificate) { return $false }
    $escaped = [regex]::Escape($SignerOrg)
    return ($sig.SignerCertificate.Subject -match ('(?:^|,\s*)O="?' + $escaped + '"?(?:,|$)'))
}

function Resolve-InteractiveDesktopUser {
    param([string]$RequestedUser, [string]$ManagedSshUser)
    if ($RequestedUser) {
        $nt = New-Object Security.Principal.NTAccount($RequestedUser)
        $sid = $nt.Translate([Security.Principal.SecurityIdentifier])
        $canonical = $sid.Translate([Security.Principal.NTAccount]).Value
        $active = $false
        foreach ($proc in @(Get-CimInstance Win32_Process -Filter "Name='explorer.exe'" -ErrorAction SilentlyContinue | Where-Object { $_.SessionId -gt 0 })) {
            $owner = Invoke-CimMethod -InputObject $proc -MethodName GetOwner -ErrorAction SilentlyContinue
            if ($owner -and $owner.ReturnValue -eq 0 -and $owner.User) {
                $cand = if ($owner.Domain) { "$($owner.Domain)\$($owner.User)" } else { $owner.User }
                if ($cand -ieq $canonical -or $owner.User -ieq ($canonical -split '\\')[-1]) { $active = $true; break }
            }
        }
        return [pscustomobject]@{ Account = $canonical; Sid = $sid.Value; ActiveSession = $active }
    }
    # 1. Prefer the owner of an active interactive explorer.exe session (SessionId > 0).
    $explorers = @(Get-CimInstance Win32_Process -Filter "Name='explorer.exe'" -ErrorAction SilentlyContinue | Where-Object { $_.SessionId -gt 0 })
    foreach ($proc in $explorers) {
        $owner = Invoke-CimMethod -InputObject $proc -MethodName GetOwner -ErrorAction SilentlyContinue
        if ($owner -and $owner.ReturnValue -eq 0 -and $owner.User) {
            if ($owner.User -ieq $ManagedSshUser -or $owner.User -ieq 'SYSTEM') { continue }
            $candidate = if ($owner.Domain) { "$($owner.Domain)\$($owner.User)" } else { $owner.User }
            try {
                $sid = (New-Object Security.Principal.NTAccount($candidate)).Translate([Security.Principal.SecurityIdentifier])
                return [pscustomobject]@{ Account = $candidate; Sid = $sid.Value; ActiveSession = $true }
            } catch { }
        }
    }
    # 2. Check Win32_ComputerSystem.UserName.
    $cs = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue
    if ($cs -and $cs.UserName) {
        $userOnly = ($cs.UserName -split '\\')[-1]
        if ($userOnly -ine $ManagedSshUser) {
            try {
                $sid = (New-Object Security.Principal.NTAccount($cs.UserName)).Translate([Security.Principal.SecurityIdentifier])
                return [pscustomobject]@{ Account = $cs.UserName; Sid = $sid.Value; ActiveSession = $true }
            } catch { }
        }
    }
    # 3. Lock-screen / unattended fallback: pick the primary non-managed desktop user profile
    #    (supports local accounts, Microsoft accounts, and Entra ID accounts) so AtLogon starts automatically.
    $profiles = @(Get-CimInstance Win32_UserProfile -ErrorAction SilentlyContinue | Where-Object {
        -not $_.Special -and $_.SID -like 'S-1-5-21-*' -and $_.LocalPath -and
        ($_.LocalPath -split '\\')[-1] -notlike 'wdb*'
    } | Sort-Object -Property LastUseTime -Descending)
    foreach ($prof in $profiles) {
        try {
            $sidObj = New-Object Security.Principal.SecurityIdentifier($prof.SID)
            $ntName = $sidObj.Translate([Security.Principal.NTAccount]).Value
            $shortName = ($ntName -split '\\')[-1]
            if ($shortName -ieq $ManagedSshUser -or $shortName -like 'wdb*') { continue }
            return [pscustomobject]@{ Account = $ntName; Sid = $sidObj.Value; ActiveSession = $false }
        } catch { }
    }
    # 4. Final fallback: enabled non-builtin local account.
    $locals = @(Get-LocalUser -ErrorAction SilentlyContinue | Where-Object {
        $_.Enabled -and $_.Name -ine $ManagedSshUser -and $_.Name -notlike 'wdb*' -and
        $_.Name -notin @('Guest', 'DefaultAccount', 'WDAGUtilityAccount')
    })
    $preferred = $locals | Where-Object { $_.Name -ine 'Administrator' } | Select-Object -First 1
    if (-not $preferred) { $preferred = $locals | Select-Object -First 1 }
    if ($preferred) {
        $ntName = $preferred.SID.Translate([Security.Principal.NTAccount]).Value
        return [pscustomobject]@{ Account = $ntName; Sid = $preferred.SID.Value; ActiveSession = $false }
    }
    throw 'No interactive desktop user account was found on this computer. Pass --interactive-user explicitly.'
}

function Stop-GuiManagedProcesses {
    param([string]$DeviceId)
    $cuaPrefix = (Get-CuaInstallRoot $DeviceId).TrimEnd('\') + '\'
    $guiTunnelLog = Join-Path $script:GuiRoot 'logs\gui-tunnel.log'
    foreach ($proc in @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)) {
        $exe = [string]$proc.ExecutablePath
        $cmd = [string]$proc.CommandLine
        if ($exe -and $exe.StartsWith($cuaPrefix, [StringComparison]::OrdinalIgnoreCase)) {
            Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
        } elseif ($proc.Name -ieq 'ssh.exe' -and $cmd -and $cmd.Contains($guiTunnelLog)) {
            Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
        } elseif ($proc.Name -ieq 'powershell.exe' -and $cmd -and ($cmd.Contains('Run-Gui.ps1') -or $cmd.Contains('Run-GuiTunnel.ps1'))) {
            Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
        }
    }
}

if (-not [Environment]::Is64BitProcess) { throw 'Use 64-bit Windows PowerShell.' }
Assert-NotReparsePoint $BundleRoot
Assert-NotReparsePoint $ArchivePath

$state = Get-ManagedState
$manifestPath = Join-Path $BundleRoot 'gui-manifest.json'
$manifest = Get-Content -LiteralPath $manifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
if ($manifest.SchemaVersion -ne 1) { throw 'Unsupported GUI bundle manifest.' }
$requiredBundleFiles = @('gui.json', 'cua-driver-runtime.json', 'token.txt',
    'scripts/Install-Gui.ps1', 'scripts/Run-Gui.ps1', 'scripts/Run-GuiTunnel.ps1', 'scripts/Uninstall-Gui.ps1')
foreach ($req in $requiredBundleFiles) {
    if ($manifest.Files.PSObject.Properties.Name -notcontains $req) { throw "Missing GUI bundle entry: $req" }
}
foreach ($entry in $manifest.Files.PSObject.Properties) {
    if ($entry.Name -match '(^/|\\|(^|/)\.\.(/|$)|:)' -or $entry.Value -notmatch '^[a-f0-9]{64}$') {
        throw 'Unsafe GUI bundle manifest entry.'
    }
    $src = Join-Path $BundleRoot $entry.Name
    Assert-NotReparsePoint $src
    if ((Get-FileHash -LiteralPath $src -Algorithm SHA256).Hash -ne $entry.Value) {
        throw ("GUI bundle verification failed: " + $entry.Name)
    }
}

$guiConfig = Get-Content -LiteralPath (Join-Path $BundleRoot 'gui.json') -Raw -Encoding UTF8 | ConvertFrom-Json
if ($guiConfig.SchemaVersion -ne 1 -or $guiConfig.ManagedBy -cne $script:GuiMarker) { throw 'Invalid gui.json marker.' }
if ($guiConfig.DeviceId -cne $state.DeviceId) { throw 'GUI bundle DeviceId does not match installed Device-Bridge identity.' }
if ([int]$guiConfig.GuiPort -lt 1024 -or [int]$guiConfig.GuiPort -gt 65535) { throw 'Invalid GuiPort.' }
if ([int]$guiConfig.LocalGuiPort -lt 1024 -or [int]$guiConfig.LocalGuiPort -gt 65535) { throw 'Invalid LocalGuiPort.' }
if ($guiConfig.PermissionMode -cnotin @('standard', 'bounded', 'unrestricted')) { throw 'Invalid PermissionMode.' }

$runtime = Get-Content -LiteralPath (Join-Path $BundleRoot 'cua-driver-runtime.json') -Raw -Encoding UTF8 | ConvertFrom-Json
if ($runtime.SchemaVersion -ne 1 -or $runtime.Platform -cne 'windows' -or $runtime.Architecture -cne 'x64') {
    throw 'Invalid cua-driver runtime manifest.'
}
if ((Get-Item -LiteralPath $ArchivePath).Length -ne [int64]$runtime.Size -or
    (Get-FileHash -LiteralPath $ArchivePath -Algorithm SHA256).Hash -ne $runtime.Sha256) {
    throw 'cua-driver archive failed pinned size/SHA-256 verification.'
}

$desktop = Resolve-InteractiveDesktopUser -RequestedUser ([string]$guiConfig.InteractiveUser) -ManagedSshUser ([string]$state.WindowsUser)
$desktopSid = New-Object Security.Principal.SecurityIdentifier($desktop.Sid)

# Stop only existing GUI tasks/processes (never touch primary SSH WindowsDeviceBridge).
Stop-ScheduledTask -TaskName $script:GuiTask -ErrorAction SilentlyContinue
Stop-ScheduledTask -TaskName $script:GuiTunnelTask -ErrorAction SilentlyContinue
Start-Sleep -Seconds 1
Stop-GuiManagedProcesses -DeviceId $state.DeviceId

# Verify and install pinned cua-driver binaries into Program Files\DeviceBridgeCua\<DeviceId>\<Version>.
$cuaRoot = Get-CuaInstallRoot $state.DeviceId
$cuaBase = Split-Path $cuaRoot -Parent
$versionDir = Join-Path $cuaRoot $runtime.Version
if (-not (Test-Path -LiteralPath $cuaBase)) {
    New-OpenSSHPrivateDirectory $cuaBase
    Set-OpenSSHApplicationAcl $cuaBase -Directory
} else {
    Assert-OpenSSHApplicationAcl $cuaBase
}
if (-not (Test-Path -LiteralPath $cuaRoot)) {
    New-OpenSSHPrivateDirectory $cuaRoot
    Write-Utf8File (Join-Path $cuaRoot 'runtime-owner.json') (([ordered]@{ ManagedBy = $script:GuiMarker; DeviceId = $state.DeviceId }) | ConvertTo-Json)
    Set-OpenSSHApplicationAcl (Join-Path $cuaRoot 'runtime-owner.json')
    Set-OpenSSHApplicationAcl $cuaRoot -Directory
} else {
    Assert-OpenSSHApplicationAcl $cuaRoot
}

$needExtract = $true
if (Test-Path -LiteralPath $versionDir) {
    $allOk = $true
    foreach ($entry in $runtime.Files.PSObject.Properties) {
        $p = Join-Path $versionDir $entry.Name
        if (-not (Test-Path -LiteralPath $p -PathType Leaf) -or
            (Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash -ne $entry.Value) {
            $allOk = $false
            break
        }
    }
    if ($allOk) { $needExtract = $false }
}

if ($needExtract) {
    $stageDir = Join-Path $cuaRoot ('.stage-' + [Guid]::NewGuid().ToString('N'))
    New-OpenSSHPrivateDirectory $stageDir
    try {
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $archive = [IO.Compression.ZipFile]::OpenRead($ArchivePath)
        try {
            $seen = @{}
            foreach ($item in $archive.Entries) {
                if ($item.FullName -match '(^/|\\|(^|/)\.\.(/|$)|:)' -or $seen.ContainsKey($item.FullName)) {
                    throw 'Unsafe or duplicate cua-driver archive entry.'
                }
                $seen[$item.FullName] = $true
                if ($item.FullName.EndsWith('/')) { continue }
                $dest = Join-Path $stageDir ($item.FullName.Replace('/', '\'))
                New-Item -ItemType Directory -Path (Split-Path $dest -Parent) -Force | Out-Null
                [IO.Compression.ZipFileExtensions]::ExtractToFile($item, $dest, $true)
            }
        } finally { $archive.Dispose() }

        foreach ($entry in $runtime.Files.PSObject.Properties) {
            $target = Join-Path $stageDir ($entry.Name.Replace('/', '\'))
            Assert-NotReparsePoint $target
            if (-not (Test-Path -LiteralPath $target -PathType Leaf) -or
                (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash -ne $entry.Value) {
                throw ("Extracted cua-driver file failed SHA-256 check: " + $entry.Name)
            }
        }
        foreach ($signed in @($runtime.SignedFiles)) {
            $target = Join-Path $stageDir ($signed.Replace('/', '\'))
            if (-not (Test-CuaAuthenticodeSignature -Path $target -SignerOrg ([string]$runtime.SignerOrganization))) {
                throw ("Invalid Authenticode signature on " + $signed)
            }
        }
        if (Test-Path -LiteralPath $versionDir) {
            Remove-Item -LiteralPath $versionDir -Recurse -Force
        }
        Move-Item -LiteralPath $stageDir -Destination $versionDir
        Set-OpenSSHApplicationAcl $versionDir -Directory
        foreach ($child in @(Get-ChildItem -LiteralPath $versionDir -Recurse -Force)) {
            if ($child.PSIsContainer) { Set-OpenSSHApplicationAcl $child.FullName -Directory }
            else { Set-OpenSSHApplicationAcl $child.FullName }
        }
    } finally {
        if (Test-Path -LiteralPath $stageDir) { Remove-Item -LiteralPath $stageDir -Recurse -Force -ErrorAction SilentlyContinue }
    }
}

$binaryPath = Join-Path $versionDir ([string]$runtime.MainBinary)

# Ensure parent WdbRoot grants traverse/read to desktop user so Session 1+ task can reach gui\ without touching keys\.
$rootAcl = Get-Acl -LiteralPath $script:WdbRoot
$rootAcl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($desktopSid, 'ReadAndExecute', 'None', 'None', 'Allow')))
Set-Acl -LiteralPath $script:WdbRoot -AclObject $rootAcl

# Populate C:\ProgramData\WindowsDeviceBridge\gui\ with tight ACLs.
New-Item -ItemType Directory -Path $script:GuiRoot -Force | Out-Null
Set-ProtectedAcl $script:GuiRoot -Directory
$guiAcl = Get-Acl -LiteralPath $script:GuiRoot
$guiAcl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($desktopSid, 'ReadAndExecute', 'None', 'None', 'Allow')))
Set-Acl -LiteralPath $script:GuiRoot -AclObject $guiAcl

$scriptsDir = Join-Path $script:GuiRoot 'scripts'
New-Item -ItemType Directory -Path $scriptsDir -Force | Out-Null
Set-ProtectedAcl $scriptsDir -Directory
$sAcl = Get-Acl -LiteralPath $scriptsDir
$sAcl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($desktopSid, 'ReadAndExecute', 'ContainerInherit,ObjectInherit', 'None', 'Allow')))
Set-Acl -LiteralPath $scriptsDir -AclObject $sAcl

$logsDir = Join-Path $script:GuiRoot 'logs'
New-Item -ItemType Directory -Path $logsDir -Force | Out-Null
Set-ProtectedAcl $logsDir -Directory
$lAcl = Get-Acl -LiteralPath $logsDir
$lAcl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($desktopSid, 'Modify', 'ContainerInherit,ObjectInherit', 'None', 'Allow')))
Set-Acl -LiteralPath $logsDir -AclObject $lAcl

foreach ($scriptName in @('Install-Gui.ps1', 'Run-Gui.ps1', 'Run-GuiTunnel.ps1', 'Uninstall-Gui.ps1')) {
    $dst = Join-Path $scriptsDir $scriptName
    Copy-Item -LiteralPath (Join-Path $BundleRoot ('scripts\' + $scriptName)) -Destination $dst -Force
    Set-ProtectedAcl $dst
    $fAcl = Get-Acl -LiteralPath $dst
    $fAcl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($desktopSid, 'ReadAndExecute', 'Allow')))
    Set-Acl -LiteralPath $dst -AclObject $fAcl
}

$installedGui = [ordered]@{
    SchemaVersion = 1
    ManagedBy = $script:GuiMarker
    DeviceId = $state.DeviceId
    GuiPort = [int]$guiConfig.GuiPort
    LocalGuiPort = [int]$guiConfig.LocalGuiPort
    PermissionMode = [string]$guiConfig.PermissionMode
    InteractiveUser = $desktop.Account
    InteractiveUserSid = $desktop.Sid
    Elevated = [bool]$guiConfig.Elevated
    CuaVersion = [string]$runtime.Version
    BinaryPath = $binaryPath
    InstalledUtc = [DateTimeOffset]::UtcNow.ToString('o')
}
$guiJsonPath = Join-Path $script:GuiRoot 'gui.json'
Write-Utf8File $guiJsonPath ($installedGui | ConvertTo-Json)
Set-ProtectedAcl $guiJsonPath
$gAcl = Get-Acl -LiteralPath $guiJsonPath
$gAcl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($desktopSid, 'Read', 'Allow')))
Set-Acl -LiteralPath $guiJsonPath -AclObject $gAcl

$tokenDest = Join-Path $script:GuiRoot 'token.txt'
Copy-Item -LiteralPath (Join-Path $BundleRoot 'token.txt') -Destination $tokenDest -Force
Set-ProtectedAcl $tokenDest
$tAcl = Get-Acl -LiteralPath $tokenDest
$tAcl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($desktopSid, 'Read', 'Allow')))
Set-Acl -LiteralPath $tokenDest -AclObject $tAcl

# Task 1: Interactive Session 1+ cua-driver daemon (never runs in Session 0).
$guiArgs = '-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + (Join-Path $scriptsDir 'Run-Gui.ps1') + '"'
$guiAction = New-ScheduledTaskAction -Execute (Join-Path $PSHOME 'powershell.exe') -Argument $guiArgs -WorkingDirectory $script:GuiRoot
$guiTrigger = New-ScheduledTaskTrigger -AtLogon -User $desktop.Account
$runLevel = if ($guiConfig.Elevated) { 'Highest' } else { 'Limited' }
$guiPrincipal = New-ScheduledTaskPrincipal -UserId $desktop.Account -LogonType Interactive -RunLevel $runLevel
$guiSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -Priority 4
Register-ScheduledTask -TaskName $script:GuiTask -Action $guiAction -Trigger $guiTrigger -Principal $guiPrincipal -Settings $guiSettings -Description ($script:GuiMarker + ':' + $state.DeviceId) -Force | Out-Null

# Task 2: Isolated SYSTEM reverse tunnel strictly forwarding GuiPort -> 127.0.0.1:LocalGuiPort.
$tunArgs = '-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + (Join-Path $scriptsDir 'Run-GuiTunnel.ps1') + '"'
$tunAction = New-ScheduledTaskAction -Execute (Join-Path $PSHOME 'powershell.exe') -Argument $tunArgs -WorkingDirectory $script:GuiRoot
$tunTrigger = New-ScheduledTaskTrigger -AtStartup
$tunPrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$tunSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -Priority 4
Register-ScheduledTask -TaskName $script:GuiTunnelTask -Action $tunAction -Trigger $tunTrigger -Principal $tunPrincipal -Settings $tunSettings -Description ($script:GuiMarker + ':tunnel:' + $state.DeviceId) -Force | Out-Null

Start-ScheduledTask -TaskName $script:GuiTunnelTask
if ($desktop.ActiveSession) {
    Start-ScheduledTask -TaskName $script:GuiTask
    $sessionNote = 'active_session=true'
} else {
    # No interactive desktop session is signed in right now; AtLogon will start WindowsDeviceBridgeGui automatically upon login.
    $sessionNote = 'active_session=false(armed_for_atlogon)'
}

Write-Output ("Installed Device-Bridge GUI (" + $runtime.Version + ") for " + $state.DeviceId + " interactive_user=" + $desktop.Account + " " + $sessionNote + " gui_port=" + $guiConfig.GuiPort + " local_port=" + $guiConfig.LocalGuiPort)
exit 0
