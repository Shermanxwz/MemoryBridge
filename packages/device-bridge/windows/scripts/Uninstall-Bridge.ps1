[CmdletBinding()]
param([switch]$Elevated)
. (Join-Path $PSScriptRoot 'Common.ps1')
Invoke-ElevatedSelf $PSCommandPath
Assert-Administrator
try {
    if (-not (Test-Path -LiteralPath $script:WdbRoot)) { Write-Host 'No bridge installation exists.'; exit 0 }
    $state = Get-ManagedState
    if ((Read-Host ('Remove bridge ' + $state.DeviceId + '? Type YES. Workspaces will be preserved')) -cne 'YES') { exit 0 }
    $task = Get-ScheduledTask -TaskName $script:WdbTask -ErrorAction SilentlyContinue
    if ($task -and $task.Description -ne ($script:WdbMarker + ':' + $state.DeviceId)) { throw 'Task ownership mismatch; nothing removed.' }
    if ($task) {
        Stop-ScheduledTask -TaskName $script:WdbTask -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $script:WdbTask -Confirm:$false
    }
    # Task cancellation may not execute finally. Kill only children carrying our exact config/key paths.
    Stop-ManagedChildren
    $account = Get-LocalUser -Name $state.WindowsUser -ErrorAction SilentlyContinue
    if ($account) {
        if ($account.SID.Value -ne $state.AccountSid -or
            -not (Test-BridgeAccountDescription -Description $account.Description -DeviceId $state.DeviceId)) {
            throw 'Account identity mismatch; account and files were preserved.'
        }
        # Per-connection sshd/session children do not carry our config path; end every
        # process owned by the managed account before deleting the account itself.
        foreach ($process in @(Get-CimInstance Win32_Process)) {
            $owner = Invoke-CimMethod -InputObject $process -MethodName GetOwner -ErrorAction SilentlyContinue
            if ($owner -and $owner.ReturnValue -eq 0 -and $owner.User -eq $state.WindowsUser -and $owner.Domain -eq $env:COMPUTERNAME) {
                Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
            }
        }
        Remove-LocalUser -Name $state.WindowsUser
    }
    Remove-StandaloneOpenSSH $state
    # Explicit owned targets only. Never remove user workspaces, user profiles or Microsoft OpenSSH.
    foreach ($relative in @('keys', 'scripts', 'logs')) {
        $path = Join-Path $script:WdbRoot $relative
        if (Test-Path -LiteralPath $path) {
            Assert-NotReparsePoint $path
            foreach ($child in @(Get-ChildItem -LiteralPath $path -Force -Recurse)) { Assert-NotReparsePoint $child.FullName }
            Remove-Item -LiteralPath $path -Recurse -Force
        }
    }
    foreach ($relative in @('device.json', 'manifest.json', 'openssh-runtime.json', 'installed.json', 'sshd_config', 'ssh_client_config', 'Setup-Windows.cmd', 'Diagnose-Windows.cmd', 'Uninstall-Windows.cmd')) {
        $path = Join-Path $script:WdbRoot $relative
        if (Test-Path -LiteralPath $path) { Assert-NotReparsePoint $path; Remove-Item -LiteralPath $path -Force }
    }
    Write-Host 'Bridge task, managed account, keys and logs were removed. They cannot be recovered from this installation.'
    Write-Host 'Workspaces and Windows profile data were preserved. Existing SSH, RDP and networking were not removed.'
    Write-Host ('Also revoke the relay grant on RelayHost: windows-bridge revoke ' + $state.DeviceId)
    exit 0
} catch { Write-Error $_ -ErrorAction Continue; exit 1 }
