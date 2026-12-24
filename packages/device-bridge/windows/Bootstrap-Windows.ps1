[CmdletBinding()]
param([switch]$Elevated)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$script:RegisterUrl = '@REGISTER_URL@'
$script:AdminAccess = $false # @ADMIN_ACCESS@
$script:CommonData = [Environment]::GetFolderPath('CommonApplicationData')
$script:PendingRoot = Join-Path $script:CommonData 'DeviceBridgeBootstrap'
$script:ManagedRoot = Join-Path $script:CommonData 'WindowsDeviceBridge'
$script:Marker = 'WindowsDeviceBridge:v1'

function Test-BridgeAdministrator {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-BridgePowerShell {
    $relative = 'System32\WindowsPowerShell\v1.0\powershell.exe'
    if ([Environment]::Is64BitOperatingSystem -and -not [Environment]::Is64BitProcess) {
        $relative = 'Sysnative\WindowsPowerShell\v1.0\powershell.exe'
    }
    return Join-Path ([Environment]::GetFolderPath('Windows')) $relative
}

function Assert-BridgeNotReparsePoint {
    param([Parameter(Mandatory = $true)][string]$Path)
    if (Test-Path -LiteralPath $Path) {
        $item = Get-Item -LiteralPath $Path -Force
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
            throw 'DeviceBridge refuses a junction or symbolic link in its installation state.'
        }
    }
}

function Get-BridgeOwnerSid {
    param([string]$Path)
    $acl = Get-Acl -LiteralPath $Path
    return $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
}

function Assert-BridgeTrustedPath {
    param([string]$Path)
    Assert-BridgeNotReparsePoint $Path
    if ((Get-BridgeOwnerSid $Path) -notin @('S-1-5-18', 'S-1-5-32-544')) {
        throw 'DeviceBridge installation state must be owned by SYSTEM or Administrators.'
    }
}

function New-BridgePrivateDirectory {
    param([string]$Path)
    Assert-BridgeNotReparsePoint $Path
    if (-not (Test-Path -LiteralPath $Path)) {
        $acl = New-Object Security.AccessControl.DirectorySecurity
        $acl.SetAccessRuleProtection($true, $false)
        $admins = New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544')
        $acl.SetOwner($admins)
        foreach ($sid in @('S-1-5-18', 'S-1-5-32-544')) {
            $identity = New-Object Security.Principal.SecurityIdentifier($sid)
            $rule = New-Object Security.AccessControl.FileSystemAccessRule($identity, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
            $acl.AddAccessRule($rule)
        }
        [IO.Directory]::CreateDirectory($Path, $acl) | Out-Null
    }
    Assert-BridgeTrustedPath $Path
    $current = Get-Acl -LiteralPath $Path
    if (-not $current.AreAccessRulesProtected) { throw 'DeviceBridge bootstrap directory must have a protected ACL.' }
    foreach ($rule in $current.Access) {
        $sid = $rule.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value
        if ($rule.AccessControlType -eq 'Allow' -and $sid -notin @('S-1-5-18', 'S-1-5-32-544')) {
            throw 'DeviceBridge bootstrap directory is accessible to another account.'
        }
    }
}

function Get-BridgeInstallation {
    Assert-BridgeNotReparsePoint $script:ManagedRoot
    $stateFile = Join-Path $script:ManagedRoot 'installed.json'
    if (-not (Test-Path -LiteralPath $stateFile)) {
        if (Get-ScheduledTask -TaskName 'WindowsDeviceBridge' -TaskPath '\' -ErrorAction SilentlyContinue) {
            return [pscustomobject]@{ Complete = $false; Partial = $true; State = $null }
        }
        foreach ($relative in @('keys', 'device.json', 'sshd_config')) {
            if (Test-Path -LiteralPath (Join-Path $script:ManagedRoot $relative)) {
                return [pscustomobject]@{ Complete = $false; Partial = $true; State = $null }
            }
        }
        return [pscustomobject]@{ Complete = $false; Partial = $false; State = $null }
    }
    Assert-BridgeTrustedPath $script:ManagedRoot
    Assert-BridgeTrustedPath $stateFile
    $state = Get-Content -LiteralPath $stateFile -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($state.ManagedBy -ne $script:Marker -or $state.DeviceId -notmatch '^[a-z][a-z0-9-]{1,31}$' -or $state.WindowsUser -notmatch '^wdb[a-f0-9]{10}$') {
        throw 'DeviceBridge existing installation has an invalid ownership record.'
    }
    $task = Get-ScheduledTask -TaskName 'WindowsDeviceBridge' -TaskPath '\' -ErrorAction SilentlyContinue
    $runner = Join-Path $script:ManagedRoot 'scripts\Run-Bridge.ps1'
    $complete = $false
    if ($task -and $task.Description -eq ($script:Marker + ':' + $state.DeviceId) -and [string]$task.State -ne 'Disabled') {
        $system = [string]$task.Principal.UserId
        $actions = @($task.Actions)
        if ($system -in @('SYSTEM', 'S-1-5-18', 'NT AUTHORITY\SYSTEM') -and $actions.Count -eq 1) {
            $arguments = [string]$actions[0].Arguments
            $expectedExe = Get-BridgePowerShell
            $complete = [string]$actions[0].Execute -eq $expectedExe -and $arguments.IndexOf($runner, [StringComparison]::OrdinalIgnoreCase) -ge 0 -and (Test-Path -LiteralPath $runner)
        }
    }
    return [pscustomobject]@{ Complete = $complete; Partial = -not $complete; State = $state }
}

function Get-BridgeDownloadFailure {
    param([Exception]$Exception)
    # PowerShell may wrap WebException in a method-invocation exception. Never
    # print its message: it can contain the private registration URL.
    $web = $null
    $current = $Exception
    for ($depth = 0; $current -and $depth -lt 12; $depth++) {
        if ($current -is [Net.WebException]) { $web = $current; break }
        $current = $current.InnerException
    }
    $status = 'Unknown'
    $http = 'unavailable'
    $hint = 'Check this computer network, proxy and security software, then retry.'
    if ($web) {
        if ([Enum]::IsDefined([Net.WebExceptionStatus], $web.Status)) { $status = [string]$web.Status }
        $response = $web.Response
        if ($response) {
            try {
                if ($response.PSObject.Properties['StatusCode']) {
                    $code = [int]$response.StatusCode
                    if ($code -ge 100 -and $code -le 599) { $http = [string]$code }
                }
                switch ($http) {
                    '404' { $hint = 'Ask the controller administrator for the current installation link.' }
                    '409' { $hint = 'Ask the controller administrator to check this pending registration; keep its request ID.' }
                    '429' { $hint = 'Wait before retrying; the controller may have reached its registration or device limit.' }
                    '502' { $hint = 'The controller gateway is unavailable; retry later.' }
                    '503' { $hint = 'The controller is temporarily unavailable; retry later.' }
                    '504' { $hint = 'The controller gateway timed out; retry later.' }
                }
                # Only exact known server messages select a fixed local hint.
                # Unknown bodies (including proxy HTML) never reach the terminal.
                $hints = @{
                    'MemoryBridge registration is pending; retry the same installation command' = 'The controller credential registration is pending; retry the same command later.'
                    'This device is revoked; its old registration cannot be reused' = 'This device registration was revoked; ask the controller administrator to pair it again.'
                    'This registration no longer has a device record; contact the controller administrator' = 'The controller no longer has this device record; ask its administrator to review the pending registration.'
                    'Registration did not finish; contact the controller administrator' = 'The controller installation package is missing; ask its administrator to repair the pending registration.'
                    'This pending device has a different access mode; contact the controller administrator' = 'The pending registration has a different access mode; ask the controller administrator to review it.'
                    'This request ID belongs to a different platform' = 'The pending request belongs to another platform; ask the controller administrator to review it.'
                    'The registered device belongs to a different platform' = 'The pending device belongs to another platform; ask the controller administrator to review it.'
                    'Device limit reached; contact the controller administrator' = 'The controller device limit was reached; ask its administrator to review it.'
                    'Registration rate limit reached; retry later' = 'Too many registrations were attempted; wait a minute and retry.'
                }
                $reader = $null
                try {
                    $reader = New-Object IO.StreamReader($response.GetResponseStream())
                    $buffer = New-Object char[] 1025
                    $count = $reader.ReadBlock($buffer, 0, $buffer.Length)
                    if ($count -gt 0 -and $count -le 1024) {
                        $body = (-join $buffer[0..($count - 1)]).Trim()
                        if ($hints.ContainsKey($body)) { $hint = $hints[$body] }
                    }
                } finally { if ($reader) { $reader.Dispose() } }
            } catch { } # Diagnostic extraction must not mask the original failure.
        }
    }
    return ('DeviceBridge registration/download failed (HTTP {0}; WebExceptionStatus={1}). {2} The pending device identity was retained; do not delete its request ID.' -f $http, $status, $hint)
}

function Receive-BridgeBundle {
    param([string]$RequestId, [string]$ZipPath)
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $values = New-Object Collections.Specialized.NameValueCollection
    $values.Add('request_id', $RequestId)
    $values.Add('hostname', $env:COMPUTERNAME)
    $values.Add('platform', 'windows')
    $client = New-Object Net.WebClient
    try {
        $client.Encoding = [Text.Encoding]::UTF8
        $client.Headers['Cache-Control'] = 'no-store'
        [byte[]]$bytes = $client.UploadValues($script:RegisterUrl, 'POST', $values)
    } catch {
        throw (Get-BridgeDownloadFailure $_.Exception)
    } finally { $client.Dispose() }
    try { [IO.File]::WriteAllBytes($ZipPath, $bytes) }
    catch {
        throw 'DeviceBridge downloaded its installation package but could not save the temporary ZIP. Check free disk space and security software access to ProgramData, then retry. The pending device identity was retained; do not delete its request ID.'
    }
}

function Expand-BridgeBundle {
    param([string]$ZipPath, [string]$Destination)
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [IO.Compression.ZipFile]::OpenRead($ZipPath)
    try {
        foreach ($entry in $archive.Entries) {
            if (-not $entry.FullName.StartsWith('WindowsDeviceBridge/', [StringComparison]::Ordinal) -or $entry.FullName -match '(^/|\\|(^|/)\.\.(/|$)|:)') {
                throw 'DeviceBridge received an unsafe onboarding archive.'
            }
        }
    } finally { $archive.Dispose() }
    Expand-Archive -LiteralPath $ZipPath -DestinationPath $Destination -Force
}

function Invoke-BridgeSetup {
    param([string]$Directory)
    $setup = Join-Path $Directory 'WindowsDeviceBridge\Setup-Windows.cmd'
    if (-not (Test-Path -LiteralPath $setup -PathType Leaf)) { throw 'DeviceBridge onboarding package is incomplete.' }
    & $setup --no-pause | Out-Host
    if ($LASTEXITCODE -ne 0) { throw ('DeviceBridge installer failed (exit ' + $LASTEXITCODE + '). Run the same command again to retry.') }
}

function Invoke-BridgeBootstrap {
    $env:ProgramData = Split-Path $script:PendingRoot -Parent
    $env:WINDIR = [Environment]::GetFolderPath('Windows')
    if ($script:RegisterUrl -notlike 'https://*') { throw 'Use the private DeviceBridge installation command, not this source template.' }
    if ($env:OS -ne 'Windows_NT' -or -not [Environment]::Is64BitOperatingSystem) {
        throw 'DeviceBridge requires 64-bit Windows 10 1809+, Windows 11 or Windows Server 2019+.'
    }
    if (-not (Test-BridgeAdministrator) -or -not [Environment]::Is64BitProcess) {
        $arguments = '-NoLogo -NoProfile -ExecutionPolicy Bypass -File "' + $PSCommandPath + '" -Elevated'
        $child = Start-Process -FilePath (Get-BridgePowerShell) -ArgumentList $arguments -Verb RunAs -Wait -PassThru
        return $child.ExitCode
    }
    $existing = Get-BridgeInstallation
    if ($existing.Complete) {
        Write-Host ('DeviceBridge is already installed: ' + $existing.State.DeviceId + '. No new device was registered.')
        return 0
    }
    New-BridgePrivateDirectory $script:PendingRoot
    $requestFile = Join-Path $script:PendingRoot 'request-id'
    if ($existing.Partial -and -not (Test-Path -LiteralPath $requestFile)) {
        throw 'DeviceBridge has an incomplete existing installation. Run its diagnostic/uninstaller before pairing a new identity.'
    }
    $lockPath = Join-Path $script:PendingRoot 'lock'
    Assert-BridgeNotReparsePoint $lockPath
    $lock = $null
    $work = $null
    try {
        try { $lock = [IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None') }
        catch { throw 'Another DeviceBridge installation is already running.' }
        Assert-BridgeNotReparsePoint $requestFile
        if (Test-Path -LiteralPath $requestFile) {
            Assert-BridgeTrustedPath $requestFile
            $requestId = [IO.File]::ReadAllText($requestFile).Trim()
            if ($requestId -notmatch '^[a-f0-9]{32}$') { throw 'DeviceBridge pending request ID is invalid.' }
        } else {
            $requestId = [Guid]::NewGuid().ToString('N')
            [IO.File]::WriteAllText($requestFile, $requestId, (New-Object Text.UTF8Encoding($false)))
        }
        if ($script:AdminAccess) { Write-Host 'DeviceBridge: this installation authorizes administrator access to this computer.' }
        else { Write-Host 'DeviceBridge: installing a dedicated ordinary account.' }
        $work = Join-Path $script:PendingRoot ('install-' + [Guid]::NewGuid().ToString('N'))
        New-BridgePrivateDirectory $work
        $zip = Join-Path $work 'onboarding.zip'
        Receive-BridgeBundle -RequestId $requestId -ZipPath $zip
        Expand-BridgeBundle -ZipPath $zip -Destination $work
        Invoke-BridgeSetup $work
        $installed = Get-BridgeInstallation
        if (-not $installed.Complete) { throw 'DeviceBridge installer did not finish installing its startup task. The pending identity was retained; run the same command again.' }
        Remove-Item -LiteralPath $requestFile -Force
        Write-Host ('DeviceBridge installed: ' + $installed.State.DeviceId + '. It reconnects automatically after startup.')
        Write-Host 'Keep this computer online. The relay controller still needs to verify the end-to-end connection.'
        return 0
    } finally {
        if ($work -and (Test-Path -LiteralPath $work)) { Remove-Item -LiteralPath $work -Recurse -Force }
        if ($lock) { $lock.Dispose() }
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    try { exit (Invoke-BridgeBootstrap) }
    catch { Write-Error ('DeviceBridge: ' + $_.Exception.Message) -ErrorAction Continue; exit 1 }
}
# DeviceBridge bootstrap EOF
