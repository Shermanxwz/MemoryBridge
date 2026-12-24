[CmdletBinding()]
param([switch]$Elevated)
. (Join-Path $PSScriptRoot 'Common.ps1')
Invoke-ElevatedSelf $PSCommandPath
Assert-Administrator

$bundleRoot = Split-Path $PSScriptRoot -Parent
$createdAccount = $false
$createdRoot = $false
$stateSaved = $false
$existing = $null
$repairBackup = $null
$repairSnapshot = $null
$repairReady = $false
try {
    if (-not [Environment]::Is64BitProcess) { throw 'Use 64-bit Windows PowerShell.' }
    $deviceFile = Join-Path $bundleRoot 'device.json'
    if (-not (Test-Path -LiteralPath $deviceFile)) {
        throw 'This is source code, not a device onboarding bundle. Ask the relay controller to prepare a private per-device ZIP first.'
    }
    $config = Get-Content -LiteralPath $deviceFile -Raw -Encoding UTF8 | ConvertFrom-Json
    Assert-DeviceConfig $config
    $existing = $null
    # Uninstall deliberately keeps workspaces/, so only installed.json marks an installation.
    if (Test-Path -LiteralPath (Join-Path $script:WdbRoot 'installed.json')) {
        $existing = Get-ManagedState
        if ($existing.DeviceId -ne $config.DeviceId) { throw 'A different device bundle is installed. Uninstall it before changing identity.' }
        if ($existing.WindowsUser -ne $config.WindowsUser) { throw 'Managed account mismatch.' }
        if ($existing.AdminAccess -ne $config.AdminAccess) { throw 'Access mode differs from the installed identity; explicit re-pair required.' }
    } elseif (Test-Path -LiteralPath (Join-Path $script:WdbRoot 'keys')) {
        throw 'An incomplete bridge installation exists (keys without installed.json). Remove it with Uninstall-Windows.cmd or by hand first.'
    } elseif ([DateTimeOffset]::UtcNow -gt [DateTimeOffset]::Parse($config.InstallBeforeUtc)) {
        throw 'This onboarding ZIP is older than seven days. Generate a new device identity; do not change its expiry manually.'
    }
    $manifest = Get-Content -LiteralPath (Join-Path $bundleRoot 'manifest.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($manifest.SchemaVersion -ne 1) { throw 'Unsupported package manifest.' }
    $required = @('device.json', 'keys/tunnel.key', 'keys/host.key', 'keys/authorized_keys', 'keys/relay_known_hosts',
        'scripts/Common.ps1', 'scripts/Install-Bridge.ps1', 'scripts/Run-Bridge.ps1', 'scripts/Diagnose-Bridge.ps1', 'scripts/Uninstall-Bridge.ps1',
        'scripts/OpenSSH.ps1', 'openssh-runtime.json')
    foreach ($name in $required) {
        if ($manifest.Files.PSObject.Properties.Name -notcontains $name) { throw "Missing manifest entry: $name" }
    }
    foreach ($entry in $manifest.Files.PSObject.Properties) {
        if ($entry.Name -match '(^/|\\|(^|/)\.\.(/|$)|:)' -or $entry.Value -notmatch '^[a-f0-9]{64}$') { throw 'Unsafe package manifest entry.' }
        $source = Join-Path $bundleRoot $entry.Name
        Assert-NotReparsePoint $source
        if ((Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash -ne $entry.Value) { throw "Package verification failed: $($entry.Name)" }
    }
    if ($existing) {
        Assert-RepairKeysMatch $manifest
    } elseif (Test-LoopbackPort ([int]$config.LocalPort)) { throw 'Local bridge port is occupied; no existing service was stopped.' }

    $runtime = Resolve-OpenSSHRuntime -Config $config -Existing $existing
    $sshDirectory = $runtime.Directory
    $sshd = Join-Path $sshDirectory 'sshd.exe'
    # Downloads and trust checks finish while an existing installation is still running.
    if ($existing) {
        $repairBackup = Join-Path $script:WdbRoot ('.repair-' + [Guid]::NewGuid().ToString('N'))
        New-OpenSSHPrivateDirectory $repairBackup
        $repairSnapshot = Save-ManagedRepairSnapshot $repairBackup $manifest
        $repairReady = $true
        Stop-ScheduledTask -TaskName $script:WdbTask -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 2
        Stop-ManagedChildren
    }
    $account = Get-LocalUser -Name $config.WindowsUser -ErrorAction SilentlyContinue
    if ($account -and -not $existing) { throw 'Account already exists without our ownership record; refusing to modify it.' }
    if (-not $account) {
        $bytes = New-Object byte[] 48
        $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
        try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
        $password = ConvertTo-SecureString ([Convert]::ToBase64String($bytes) + 'aA1!') -AsPlainText -Force
        $account = New-LocalUser -Name $config.WindowsUser -Password $password -AccountNeverExpires -PasswordNeverExpires -UserMayNotChangePassword -Description (Get-BridgeAccountDescription -DeviceId $config.DeviceId)
        $createdAccount = $true
        Add-ManagedGroupMember -GroupSid 'S-1-5-32-545' -Account $account
    }
    if (-not (Test-BridgeAccountDescription -Description $account.Description -DeviceId $config.DeviceId)) { throw 'Account ownership marker mismatch.' }
    if ($config.AdminAccess) {
        Write-Warning 'This bundle authorizes administrator-level remote commands on this computer.'
        Add-ManagedGroupMember -GroupSid 'S-1-5-32-544' -Account $account
    }
    New-Item -ItemType Directory -Path $script:WdbRoot -Force | Out-Null
    if (-not $existing) { $createdRoot = $true }
    Set-ProtectedAcl $script:WdbRoot -Directory
    foreach ($entry in $manifest.Files.PSObject.Properties) {
        if ($existing -and $entry.Name -like 'keys/*') { continue }
        $destination = Join-Path $script:WdbRoot $entry.Name
        $parent = Split-Path $destination -Parent
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
        Assert-NotReparsePoint $parent
        Assert-NotReparsePoint $destination
        Copy-Item -LiteralPath (Join-Path $bundleRoot $entry.Name) -Destination $destination -Force
        if ((Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash -ne $entry.Value) { throw 'Protected copy verification failed.' }
    }
    Copy-Item -LiteralPath (Join-Path $bundleRoot 'manifest.json') -Destination (Join-Path $script:WdbRoot 'manifest.json') -Force
    # Never traverse/re-ACL existing workspaces during repair.
    foreach ($relative in @('keys', 'scripts')) {
        if ($existing -and $relative -eq 'keys') { continue }
        $directory = Join-Path $script:WdbRoot $relative
        Set-ProtectedAcl $directory -Directory
        foreach ($path in @(Get-ChildItem -LiteralPath $directory -Force -Recurse)) {
            Assert-NotReparsePoint $path.FullName
            if ($path.PSIsContainer) { Set-ProtectedAcl $path.FullName -Directory }
            else { Set-ProtectedAcl $path.FullName }
        }
    }
    # Existing keys and workspace permissions survive repair unchanged.
    if (-not $existing) {
        $authorization = Join-Path $script:WdbRoot 'keys\authorized_keys'
        $acl = Get-Acl -LiteralPath $authorization
        $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($account.SID, 'Read', 'Allow')))
        Set-Acl -LiteralPath $authorization -AclObject $acl
        $keyDirectory = Join-Path $script:WdbRoot 'keys'
        $acl = Get-Acl -LiteralPath $keyDirectory
        $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($account.SID, 'ReadAndExecute', 'Allow')))
        Set-Acl -LiteralPath $keyDirectory -AclObject $acl
    }
    $acl = Get-Acl -LiteralPath $script:WdbRoot
    $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($account.SID, 'ReadAndExecute', 'Allow')))
    Set-Acl -LiteralPath $script:WdbRoot -AclObject $acl
    $workspace = Join-Path $script:WdbRoot 'workspaces'
    if (-not $existing -or -not (Test-Path -LiteralPath $workspace)) {
        New-Item -ItemType Directory -Path $workspace -Force | Out-Null
        Set-ProtectedAcl $workspace -Directory
        $acl = Get-Acl -LiteralPath $workspace
        $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($account.SID, 'Modify', 'ContainerInherit,ObjectInherit', 'None', 'Allow')))
        Set-Acl -LiteralPath $workspace -AclObject $acl
    }
    $rootSlash = $script:WdbRoot.Replace('\', '/')
    $sftpPath = (Join-Path $sshDirectory 'sftp-server.exe').Replace('\', '/')
    $allowedUsers = Get-BridgeAllowedUsers -Account $account -WindowsUser $config.WindowsUser
    $serverConfig = @"
Port $($config.LocalPort)
ListenAddress 127.0.0.1
HostKey "$rootSlash/keys/host.key"
AuthorizedKeysFile "$rootSlash/keys/authorized_keys"
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
AllowUsers $allowedUsers
AllowTcpForwarding no
AllowAgentForwarding no
X11Forwarding no
StrictModes yes
LogLevel INFO
Subsystem sftp "$sftpPath"
"@
    $serverPath = Join-Path $script:WdbRoot 'sshd_config'
    Write-Utf8File $serverPath $serverConfig
    Set-ProtectedAcl $serverPath
    $configurationPassed = Test-OpenSSHConfiguration $sshd $serverPath
    if (-not $configurationPassed -and -not $existing -and (Get-OpenSSHMode $config) -eq 'auto' -and $runtime.Backend -eq 'system') {
        Write-Host 'System OpenSSH could not validate the dedicated configuration; trying the pinned standalone runtime.'
        $runtime = Install-StandaloneOpenSSH $config
        $sshDirectory = $runtime.Directory
        $sshd = Join-Path $sshDirectory 'sshd.exe'
        $newSftp = (Join-Path $sshDirectory 'sftp-server.exe').Replace('\', '/')
        $serverConfig = $serverConfig.Replace(('Subsystem sftp "' + $sftpPath + '"'), ('Subsystem sftp "' + $newSftp + '"'))
        Write-Utf8File $serverPath $serverConfig
        Set-ProtectedAcl $serverPath
        $configurationPassed = Test-OpenSSHConfiguration $sshd $serverPath
    }
    if (-not $configurationPassed) { throw 'Dedicated SSH configuration did not pass sshd -t.' }
    $state = [ordered]@{ ManagedBy = $script:WdbMarker; DeviceId = $config.DeviceId; WindowsUser = $config.WindowsUser;
        AccountSid = $account.SID.Value; InstalledUtc = [DateTimeOffset]::UtcNow.ToString('o'); AdminAccess = $config.AdminAccess;
        OpenSSHBackend = $runtime.Backend; OpenSSHVersion = $runtime.Version }
    Write-Utf8File (Join-Path $script:WdbRoot 'installed.json') ($state | ConvertTo-Json)
    $stateSaved = $true
    $actionArgs = '-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + (Join-Path $script:WdbRoot 'scripts\Run-Bridge.ps1') + '"'
    $action = New-ScheduledTaskAction -Execute (Join-Path $PSHOME 'powershell.exe') -Argument $actionArgs -WorkingDirectory $script:WdbRoot
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    # Priority 4 is NORMAL_PRIORITY_CLASS. The default (7) is below normal, and the dedicated sshd
    # and every remote command started through it would inherit that class.
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -Priority 4
    Register-ScheduledTask -TaskName $script:WdbTask -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description ($script:WdbMarker + ':' + $config.DeviceId) -Force | Out-Null
    Start-ScheduledTask -TaskName $script:WdbTask
    Write-Host ('Installed device: ' + $config.DeviceId)
    Write-Host 'Startup/reconnect task is installed. Existing SSH, RDP, proxy, routes and sleep settings were not replaced.'
    Write-Host 'This is NOT an end-to-end connection success claim. Ask the controller to run: windows-bridge status ' $config.DeviceId
    Write-Host 'Keep this computer awake and online. Store or delete the original ZIP securely; it contains device keys.'
    if ($repairBackup) {
        try { Remove-Item -LiteralPath $repairBackup -Recurse -Force }
        catch { Write-Warning ('Installed successfully; an administrator-only repair backup remains at ' + $repairBackup) }
    }
    exit 0
} catch {
    $failureMessage = $_.Exception.Message
    if ($existing) {
        # Restore the prior runtime selection and scripts before restarting it.
        if ($repairReady) {
            try {
                Stop-ScheduledTask -TaskName $script:WdbTask -ErrorAction SilentlyContinue
                Stop-ManagedChildren
                Restore-ManagedRepairSnapshot $repairSnapshot
            } catch {
                Write-Error ('Repair failed: ' + $failureMessage + '. Recovery also failed; the backup is preserved at ' + $repairBackup + '. ' + $_.Exception.Message) -ErrorAction Continue
                exit 1
            }
        } elseif ($repairBackup -and (Test-Path -LiteralPath $repairBackup)) {
            # No installed files were changed before a complete snapshot existed.
            try {
                Assert-NotReparsePoint $repairBackup
                Remove-Item -LiteralPath $repairBackup -Recurse -Force
            } catch { Write-Warning ('An incomplete private repair backup remains at ' + $repairBackup) }
        }
        Start-ScheduledTask -TaskName $script:WdbTask -ErrorAction SilentlyContinue
    }
    if ($createdAccount -and -not $stateSaved) {
        $candidate = Get-LocalUser -Name $config.WindowsUser -ErrorAction SilentlyContinue
        if ($candidate -and $candidate.SID.Value -eq $account.SID.Value -and
            (Test-BridgeAccountDescription -Description $candidate.Description -DeviceId $config.DeviceId)) {
            Remove-LocalUser -Name $candidate.Name
        }
    }
    if ($createdRoot -and -not $stateSaved) {
        # Only a fresh, project-created directory is eligible for rollback.
        # Existing installations and any workspace data are never swept.
        foreach ($relative in @('keys', 'scripts')) {
            $path = Join-Path $script:WdbRoot $relative
            if (Test-Path -LiteralPath $path) {
                Assert-NotReparsePoint $path
                foreach ($child in @(Get-ChildItem -LiteralPath $path -Force -Recurse)) { Assert-NotReparsePoint $child.FullName }
                Remove-Item -LiteralPath $path -Recurse -Force
            }
        }
        foreach ($relative in @('device.json', 'manifest.json', 'openssh-runtime.json', 'sshd_config', 'Setup-Windows.cmd', 'Diagnose-Windows.cmd', 'Uninstall-Windows.cmd')) {
            $path = Join-Path $script:WdbRoot $relative
            if (Test-Path -LiteralPath $path) { Assert-NotReparsePoint $path; Remove-Item -LiteralPath $path -Force }
        }
        $workspacePath = Join-Path $script:WdbRoot 'workspaces'
        if ((Test-Path -LiteralPath $workspacePath) -and @(Get-ChildItem -LiteralPath $workspacePath -Force).Count -eq 0) {
            Remove-Item -LiteralPath $workspacePath
        }
        if (@(Get-ChildItem -LiteralPath $script:WdbRoot -Force).Count -eq 0) { Remove-Item -LiteralPath $script:WdbRoot }
    }
    Write-Error ('Installation failed: ' + $failureMessage) -ErrorAction Continue
    Write-Host 'No existing SSH service or existing user account was deleted. A partial managed directory may remain for diagnosis.'
    exit 1
}

