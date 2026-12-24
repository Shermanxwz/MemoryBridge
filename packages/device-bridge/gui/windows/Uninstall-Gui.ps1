[CmdletBinding()]
param([switch]$Force)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$wdbRoot = Join-Path $env:ProgramData 'WindowsDeviceBridge'
. (Join-Path $wdbRoot 'scripts\Common.ps1')
Assert-Administrator

$guiRoot = Join-Path $wdbRoot 'gui'
$guiTask = 'WindowsDeviceBridgeGui'
$guiTunnelTask = 'WindowsDeviceBridgeGuiTunnel'
$guiMarker = 'WindowsDeviceBridgeGui:v1'

if (-not (Test-Path -LiteralPath $guiRoot)) {
    Write-Output 'Device-Bridge GUI is not installed.'
    exit 0
}
$state = Get-ManagedState
if (-not $Force) {
    if ((Read-Host ('Remove Device-Bridge GUI for ' + $state.DeviceId + '? Type YES')) -cne 'YES') { exit 0 }
}

foreach ($taskName in @($guiTask, $guiTunnelTask)) {
    $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    if ($task) {
        if (-not $task.Description -or -not $task.Description.StartsWith($guiMarker, [StringComparison]::Ordinal)) {
            throw ('Task ownership mismatch: ' + $taskName)
        }
        Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    }
}

$cuaRoot = Join-Path (Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'DeviceBridgeCua') $state.DeviceId
$cuaPrefix = $cuaRoot.TrimEnd('\') + '\'
$guiTunnelLog = Join-Path $guiRoot 'logs\gui-tunnel.log'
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

if (Test-Path -LiteralPath $cuaRoot) {
    Assert-NotReparsePoint $cuaRoot
    Remove-Item -LiteralPath $cuaRoot -Recurse -Force
}
if (Test-Path -LiteralPath $guiRoot) {
    Assert-NotReparsePoint $guiRoot
    Remove-Item -LiteralPath $guiRoot -Recurse -Force
}

Write-Output ('Removed Device-Bridge GUI for ' + $state.DeviceId + '. Primary SSH bridge was preserved.')
exit 0
