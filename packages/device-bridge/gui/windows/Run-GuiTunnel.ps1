[CmdletBinding()]
param()
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$wdbRoot = Join-Path $env:ProgramData 'WindowsDeviceBridge'
. (Join-Path $wdbRoot 'scripts\Common.ps1')
Assert-Administrator

$state = Get-ManagedState
$config = Get-Content -LiteralPath (Join-Path $wdbRoot 'device.json') -Raw -Encoding UTF8 | ConvertFrom-Json
Assert-DeviceConfig $config

$guiRoot = Join-Path $wdbRoot 'gui'
$guiConfig = Get-Content -LiteralPath (Join-Path $guiRoot 'gui.json') -Raw -Encoding UTF8 | ConvertFrom-Json
if ($guiConfig.ManagedBy -cne 'WindowsDeviceBridgeGui:v1' -or $guiConfig.DeviceId -cne $state.DeviceId) {
    throw 'GUI tunnel configuration ownership mismatch.'
}

$mutex = New-Object Threading.Mutex($false, 'Global\WindowsDeviceBridgeGuiTunnel')
if (-not $mutex.WaitOne(0)) { exit 0 }

$sshProcess = $null
$logRoot = Join-Path $guiRoot 'logs'
New-Item -ItemType Directory -Path $logRoot -Force | Out-Null
$sshDirectory = Get-ManagedOpenSSHDirectory $state

function Rotate-GuiTunnelLog {
    param([string]$Path)
    if ((Test-Path -LiteralPath $Path) -and (Get-Item -LiteralPath $Path).Length -gt 1048576) {
        for ($n = 2; $n -ge 1; $n--) {
            if (Test-Path -LiteralPath ($Path + '.' + $n)) { Move-Item -LiteralPath ($Path + '.' + $n) -Destination ($Path + '.' + ($n + 1)) -Force }
        }
        Move-Item -LiteralPath $Path -Destination ($Path + '.1') -Force
    }
}

function Write-GuiTunnelLog {
    param([string]$Message)
    try {
        $p = Join-Path $logRoot 'gui-tunnel-supervisor.log'
        Rotate-GuiTunnelLog $p
        [IO.File]::AppendAllText($p, ([DateTimeOffset]::UtcNow.ToString('o') + ' ' + $Message + "`r`n"), (New-Object Text.UTF8Encoding($false)))
    } catch { }
}

try {
    $delay = 2
    while ($true) {
        try {
            if (-not $sshProcess -or $sshProcess.HasExited) {
                $clientLog = Join-Path $logRoot 'gui-tunnel.log'
                try { Rotate-GuiTunnelLog $clientLog } catch { }
                $keyPath = Join-Path $wdbRoot 'keys\tunnel.key'
                $pinPath = Join-Path $wdbRoot 'keys\relay_known_hosts'
                $emptyConfig = Join-Path $wdbRoot 'ssh_client_config'
                if (-not (Test-Path -LiteralPath $emptyConfig)) { Write-Utf8File $emptyConfig "# WindowsDeviceBridge managed client`r`n" }
                $arguments = '-NT -F "' + $emptyConfig + '" -i "' + $keyPath + '" -p ' + $config.RelayPort +
                    ' -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o HostKeyAlias=wdb-relay' +
                    ' -o "UserKnownHostsFile=' + $pinPath + '" -o GlobalKnownHostsFile=NUL' +
                    ' -o ExitOnForwardFailure=yes -o ConnectTimeout=15 -o ServerAliveInterval=20 -o ServerAliveCountMax=3' +
                    ' -o ForwardAgent=no -R 127.0.0.1:' + $guiConfig.GuiPort + ':127.0.0.1:' + $guiConfig.LocalGuiPort +
                    ' -E "' + $clientLog + '" ' + $config.RelayUser + '@' + $config.RelayHost
                $sshProcess = Start-Process -FilePath (Join-Path $sshDirectory 'ssh.exe') -ArgumentList $arguments -WindowStyle Hidden -PassThru
                Write-GuiTunnelLog ('Started isolated GUI reverse tunnel 127.0.0.1:' + $guiConfig.GuiPort + ' -> 127.0.0.1:' + $guiConfig.LocalGuiPort)
            }
            Start-Sleep -Seconds $delay
            if ($sshProcess.HasExited) {
                $delay = [Math]::Min(60, $delay * 2)
                Write-GuiTunnelLog ('GUI tunnel exited; retrying with backoff ' + $delay + ' seconds.')
            } else {
                $delay = 5
            }
        } catch {
            Write-GuiTunnelLog ('GUI tunnel runtime error: ' + $_.Exception.Message)
            Start-Sleep -Seconds ([Math]::Min(60, $delay))
            $delay = [Math]::Min(60, $delay * 2)
        }
    }
} finally {
    if ($sshProcess -and -not $sshProcess.HasExited) {
        Stop-Process -Id $sshProcess.Id -Force -ErrorAction SilentlyContinue
    }
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
