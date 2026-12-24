Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$script:WdbRoot = Join-Path $env:ProgramData 'WindowsDeviceBridge'
$script:WdbTask = 'WindowsDeviceBridge'
$script:WdbMarker = 'WindowsDeviceBridge:v1'

function Get-BridgeAccountDescription {
    param([Parameter(Mandatory = $true)][string]$DeviceId)
    if ($DeviceId -cnotmatch '^[a-z][a-z0-9-]{1,31}$') { throw 'Invalid device ID for account ownership.' }
    # New-LocalUser permits 48 characters. Keep the complete device ID so two
    # registrations cannot share an ownership marker after truncation.
    return ('DeviceBridge:v1:' + $DeviceId)
}

function Test-BridgeAccountDescription {
    param([string]$Description, [string]$DeviceId)
    if ($DeviceId -cnotmatch '^[a-z][a-z0-9-]{1,31}$') { return $false }
    # Existing installations with shorter IDs used the full project marker.
    # Accept that exact legacy value without changing their local account.
    return ($Description -ceq (Get-BridgeAccountDescription -DeviceId $DeviceId) -or
        $Description -ceq ($script:WdbMarker + ':' + $DeviceId))
}

function Get-BridgeAllowedUsers {
    param([Parameter(Mandatory = $true)]$Account,
        [Parameter(Mandatory = $true)][string]$WindowsUser)
    if ($WindowsUser -cnotmatch '\Awdb[a-f0-9]{10}\z' -or
        [string]$Account.Name -ine $WindowsUser) { throw 'Managed SSH account name mismatch.' }
    # Prove locality through the local account database, not a machine-name
    # string comparison. Cloud images can retain a different SAM domain alias.
    $localAccounts = @(Get-LocalUser -SID $Account.SID -ErrorAction Stop)
    if ($localAccounts.Count -ne 1 -or $localAccounts[0].Name -ine $WindowsUser -or
        $localAccounts[0].SID.Value -ne $Account.SID.Value) {
        throw 'Managed SSH account SID does not match the local account database.'
    }
    # Use the verified local SID's canonical name, never a supplied domain or
    # COMPUTERNAME. Both allowed names remain tied to this one local account.
    $canonical = [string]$localAccounts[0].SID.Translate([Security.Principal.NTAccount]).Value
    if ($canonical -notmatch '\A([^\\]+)\\([^\\]+)\z') { throw 'Could not resolve the managed local SSH account.' }
    $domain, $user = $Matches[1], $Matches[2]
    if ($user -ine $WindowsUser -or
        $domain -match '[\s\x00-\x1f\x7f\\"''*?@,#!]') {
        throw 'Managed SSH account does not resolve to a safe local account name.'
    }
    # Both spellings refer to this one local account. A single backslash is
    # literal before the generated username in sshd_config; no wildcard is used.
    return ($WindowsUser + ' ' + $canonical.ToLowerInvariant())
}

function Assert-Administrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Run this script as administrator.'
    }
}

function Invoke-ElevatedSelf {
    param([string]$ScriptPath)
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        $arguments = '-NoLogo -NoProfile -ExecutionPolicy Bypass -File "' + $ScriptPath + '" -Elevated'
        $child = Start-Process -FilePath (Join-Path $PSHOME 'powershell.exe') -ArgumentList $arguments -Verb RunAs -Wait -PassThru
        exit $child.ExitCode
    }
}

function Add-ManagedGroupMember {
    param([Parameter(Mandatory = $true)][string]$GroupSid, [Parameter(Mandatory = $true)]$Account)
    # Never enumerate the group first: Get-LocalGroupMember throws when a group holds members that
    # no longer resolve (common after Entra ID or domain join). "Already a member" is success.
    $group = Get-LocalGroup -SID $GroupSid
    try { Add-LocalGroupMember -Group $group.Name -Member $Account -ErrorAction Stop }
    catch {
        if ($_.Exception.GetType().Name -ne 'MemberExistsException' -and $_.FullyQualifiedErrorId -notlike 'MemberExists*') { throw }
    }
}

function Write-Utf8File {
    param([string]$Path, [string]$Text)
    [IO.File]::WriteAllText($Path, $Text, (New-Object Text.UTF8Encoding($false)))
}

function Assert-NotReparsePoint {
    param([string]$Path)
    if (Test-Path -LiteralPath $Path) {
        $item = Get-Item -LiteralPath $Path -Force
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw "Refusing junction/symlink: $Path"
        }
    }
}

function Set-ProtectedAcl {
    param([string]$Path, [switch]$Directory)
    Assert-NotReparsePoint $Path
    if ($Directory) { $acl = New-Object Security.AccessControl.DirectorySecurity }
    else { $acl = New-Object Security.AccessControl.FileSecurity }
    $acl.SetAccessRuleProtection($true, $false)
    $system = New-Object Security.Principal.SecurityIdentifier('S-1-5-18')
    $admins = New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544')
    $acl.SetOwner($admins)
    foreach ($sid in @($system, $admins)) {
        if ($Directory) {
            $rule = New-Object Security.AccessControl.FileSystemAccessRule($sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
        } else {
            $rule = New-Object Security.AccessControl.FileSystemAccessRule($sid, 'FullControl', 'Allow')
        }
        $acl.AddAccessRule($rule)
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
}

function Test-LoopbackPort {
    param([int]$Port)
    $client = New-Object Net.Sockets.TcpClient
    try {
        $pending = $client.BeginConnect('127.0.0.1', $Port, $null, $null)
        if (-not $pending.AsyncWaitHandle.WaitOne(1000)) { return $false }
        $client.EndConnect($pending)
        return $true
    } catch { return $false }
    finally { $client.Dispose() }
}

function Get-ManagedState {
    $stateFile = Join-Path $script:WdbRoot 'installed.json'
    if (-not (Test-Path -LiteralPath $stateFile)) { throw 'No managed installation found.' }
    Assert-NotReparsePoint $script:WdbRoot
    $state = Get-Content -LiteralPath $stateFile -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($state.ManagedBy -ne $script:WdbMarker) { throw 'Installation ownership marker does not match.' }
    return $state
}

function Stop-ManagedChildren {
    $runtimePrefix = $null
    $stateFile = Join-Path $script:WdbRoot 'installed.json'
    if (Test-Path -LiteralPath $stateFile) {
        $state = Get-ManagedState
        if ((Get-InstalledOpenSSHBackend $state) -eq 'standalone') {
            $runtimeRoot = Get-StandaloneOpenSSHRoot $state.DeviceId
            if (Test-Path -LiteralPath $runtimeRoot) {
                Assert-StandaloneOpenSSHOwner $runtimeRoot $state.DeviceId
                $runtimePrefix = $runtimeRoot.TrimEnd('\') + '\'
            }
        }
    }
    $names = @('sshd.exe', 'ssh.exe', 'sshd-auth.exe', 'sshd-session.exe', 'ssh-shellhost.exe', 'sftp-server.exe', 'scp.exe', 'sftp.exe')
    foreach ($process in @(Get-CimInstance Win32_Process)) {
        if ($names -notcontains $process.Name) { continue }
        $line = [string]$process.CommandLine
        $binary = [string]$process.ExecutablePath
        $standalone = $runtimePrefix -and $binary.StartsWith($runtimePrefix, [StringComparison]::OrdinalIgnoreCase)
        $configured = $process.Name -in @('sshd.exe', 'ssh.exe') -and
            ($line.Contains((Join-Path $script:WdbRoot 'sshd_config')) -or $line.Contains((Join-Path $script:WdbRoot 'keys\tunnel.key')))
        if ($standalone -or $configured) { Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue }
    }
}

function Assert-RepairKeysMatch {
    param($Manifest)
    foreach ($relative in @('keys/host.key', 'keys/tunnel.key', 'keys/authorized_keys', 'keys/relay_known_hosts')) {
        $path = Join-Path $script:WdbRoot $relative
        Assert-NotReparsePoint $path
        if ($Manifest.Files.PSObject.Properties.Name -notcontains $relative -or
            (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $Manifest.Files.$relative) {
            throw ('Device key or SSH authorization changed: ' + $relative + '. Refusing a silent re-pair.')
        }
    }
}

function Save-ManagedRepairSnapshot {
    param([string]$BackupPath, $Manifest)
    $files = @()
    $acls = @()
    $paths = @($script:WdbRoot, (Join-Path $script:WdbRoot 'keys'), (Join-Path $script:WdbRoot 'scripts'), (Join-Path $script:WdbRoot 'workspaces'))
    foreach ($relative in @('keys/host.key', 'keys/tunnel.key', 'keys/authorized_keys', 'keys/relay_known_hosts')) {
        $paths += Join-Path $script:WdbRoot $relative
    }
    $relatives = @('manifest.json', 'installed.json', 'sshd_config') + @($Manifest.Files.PSObject.Properties.Name)
    foreach ($relative in @($relatives | Select-Object -Unique)) {
        if ($relative -match '(^/|\\|(^|/)\.\.(/|$)|:)') { throw 'Unsafe repair snapshot path.' }
        if ($relative -like 'keys/*') { continue } # Existing keys are verified and never overwritten.
        $path = Join-Path $script:WdbRoot $relative
        Assert-NotReparsePoint $path
        $present = Test-Path -LiteralPath $path -PathType Leaf
        $files += [pscustomobject]@{ Relative = $relative; Present = $present }
        if ($present) {
            $backupFile = Join-Path $BackupPath $relative
            New-Item -ItemType Directory -Path (Split-Path $backupFile -Parent) -Force | Out-Null
            Copy-Item -LiteralPath $path -Destination $backupFile
            $paths += $path
        }
    }
    $scripts = Join-Path $script:WdbRoot 'scripts'
    if (Test-Path -LiteralPath $scripts) {
        # Scripts are re-ACL'd by repair; workspaces and their contents are not.
        $paths += @(Get-ChildItem -LiteralPath $scripts -Recurse -Force | ForEach-Object { $_.FullName })
    }
    foreach ($path in @($paths | Select-Object -Unique)) {
        if (Test-Path -LiteralPath $path) {
            Assert-NotReparsePoint $path
            $acls += [pscustomobject]@{ Path = $path; Acl = (Get-Acl -LiteralPath $path) }
        }
    }
    return [pscustomobject]@{ BackupPath = $BackupPath; Files = @($files); Acls = @($acls) }
}

function Restore-ManagedRepairSnapshot {
    param($Snapshot)
    # Any restore error propagates before backup deletion, preserving recovery data.
    foreach ($entry in $Snapshot.Files) {
        $destination = Join-Path $script:WdbRoot $entry.Relative
        Assert-NotReparsePoint $destination
        if ($entry.Present) {
            $source = Join-Path $Snapshot.BackupPath $entry.Relative
            Assert-NotReparsePoint $source
            Copy-Item -LiteralPath $source -Destination $destination -Force
        } elseif (Test-Path -LiteralPath $destination) {
            Remove-Item -LiteralPath $destination -Force
        }
    }
    foreach ($entry in $Snapshot.Acls) {
        Assert-NotReparsePoint $entry.Path
        Set-Acl -LiteralPath $entry.Path -AclObject $entry.Acl
    }
    Remove-Item -LiteralPath $Snapshot.BackupPath -Recurse -Force
}

function Assert-DeviceConfig {
    param($Config)
    if ($Config.SchemaVersion -ne 1) { throw 'Unsupported device configuration version.' }
    if ($Config.DeviceId -notmatch '^[a-z][a-z0-9-]{1,31}$') { throw 'Invalid device ID.' }
    if ($Config.RelayHost -notmatch '^[A-Za-z0-9][A-Za-z0-9.:-]{0,252}$') { throw 'Invalid relay address.' }
    if ($Config.RelayUser -ne 'wdb-relay') { throw 'Unexpected relay user.' }
    if ($Config.WindowsUser -notmatch '^wdb[a-f0-9]{10}$') { throw 'Unexpected Windows account name.' }
    if (($Config.AdminAccess -isnot [bool])) { throw 'AdminAccess must be a boolean.' }
    if ([int]$Config.LocalPort -ne 22122) { throw 'Unexpected local listening port.' }
    if ([int]$Config.RelayPort -lt 1 -or [int]$Config.RelayPort -gt 65535) { throw 'Invalid relay port.' }
    if ([int]$Config.ReversePort -lt 1024 -or [int]$Config.ReversePort -gt 65535) { throw 'Invalid reverse port.' }
    $null = Get-OpenSSHMode $Config
    if ($Config.PSObject.Properties.Name -contains 'OpenSSHDownloadUrl') { Assert-OpenSSHDownloadUrl ([string]$Config.OpenSSHDownloadUrl) }
}


. (Join-Path $PSScriptRoot 'OpenSSH.ps1')
