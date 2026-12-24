[CmdletBinding()]
param()
. (Join-Path $PSScriptRoot 'Common.ps1')
Assert-Administrator
$state = Get-ManagedState
$config = Get-Content -LiteralPath (Join-Path $script:WdbRoot 'device.json') -Raw -Encoding UTF8 | ConvertFrom-Json
Assert-DeviceConfig $config
$mutex = New-Object Threading.Mutex($false, 'Global\WindowsDeviceBridge')
if (-not $mutex.WaitOne(0)) { exit 0 }
$sshdProcess = $null
$sshProcess = $null
$logRoot = Join-Path $script:WdbRoot 'logs'
New-Item -ItemType Directory -Path $logRoot -Force | Out-Null
$sshDirectory = Get-ManagedOpenSSHDirectory $state

function Rotate-Log {
    param([string]$Path)
    if ((Test-Path -LiteralPath $Path) -and (Get-Item -LiteralPath $Path).Length -gt 1048576) {
        for ($number = 2; $number -ge 1; $number--) {
            if (Test-Path -LiteralPath ($Path + '.' + $number)) { Move-Item -LiteralPath ($Path + '.' + $number) -Destination ($Path + '.' + ($number + 1)) -Force }
        }
        Move-Item -LiteralPath $Path -Destination ($Path + '.1') -Force
    }
}

function Write-BridgeLog {
    param([string]$Message)
    # Logging must never end the supervisor (e.g. a reader holds the file during rotation).
    try {
        $path = Join-Path $logRoot 'bridge.log'
        Rotate-Log $path
        [IO.File]::AppendAllText($path, ([DateTimeOffset]::UtcNow.ToString('o') + ' ' + $Message + "`r`n"), (New-Object Text.UTF8Encoding($false)))
    } catch { }
}

try {
    $delay = 2
    while ($true) {
        try {
            if (-not $sshdProcess -or $sshdProcess.HasExited) {
                if (Test-LoopbackPort ([int]$config.LocalPort)) { throw 'Local port occupied by another process; refusing to take it over.' }
                $sshdLog = Join-Path $logRoot 'sshd.log'
                try { Rotate-Log $sshdLog } catch { }
                $arguments = '-D -f "' + (Join-Path $script:WdbRoot 'sshd_config') + '" -E "' + $sshdLog + '"'
                $sshdProcess = Start-Process -FilePath (Join-Path $sshDirectory 'sshd.exe') -ArgumentList $arguments -WindowStyle Hidden -PassThru
                Write-BridgeLog 'Started the dedicated loopback-only SSH server.'
                for ($wait = 0; $wait -lt 20 -and -not $sshdProcess.HasExited -and -not (Test-LoopbackPort ([int]$config.LocalPort)); $wait++) {
                    Start-Sleep -Milliseconds 500
                }
            }
            if (-not $sshProcess -or $sshProcess.HasExited) {
                if (-not (Test-LoopbackPort ([int]$config.LocalPort))) { throw 'Dedicated SSH server is not ready yet.' }
                $clientLog = Join-Path $logRoot 'tunnel.log'
                try { Rotate-Log $clientLog } catch { }
                $keyPath = Join-Path $script:WdbRoot 'keys\tunnel.key'
                $pinPath = Join-Path $script:WdbRoot 'keys\relay_known_hosts'
                $emptyConfig = Join-Path $script:WdbRoot 'ssh_client_config'
                if (-not (Test-Path -LiteralPath $emptyConfig)) { Write-Utf8File $emptyConfig "# WindowsDeviceBridge managed client`r`n" }
                $arguments = '-NT -F "' + $emptyConfig + '" -i "' + $keyPath + '" -p ' + $config.RelayPort +
                    ' -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o HostKeyAlias=wdb-relay' +
                    ' -o "UserKnownHostsFile=' + $pinPath + '" -o GlobalKnownHostsFile=NUL' +
                    ' -o ExitOnForwardFailure=yes -o ConnectTimeout=15 -o ServerAliveInterval=20 -o ServerAliveCountMax=3' +
                    ' -o ForwardAgent=no -R 127.0.0.1:' + $config.ReversePort + ':127.0.0.1:' + $config.LocalPort +
                    ' -E "' + $clientLog + '" ' + $config.RelayUser + '@' + $config.RelayHost
                $sshProcess = Start-Process -FilePath (Join-Path $sshDirectory 'ssh.exe') -ArgumentList $arguments -WindowStyle Hidden -PassThru
                Write-BridgeLog 'Started an authenticated reverse tunnel attempt; remote command authentication is checked by the controller.'
            }
            Start-Sleep -Seconds $delay
            if ($sshdProcess.HasExited -or $sshProcess.HasExited) {
                $delay = [Math]::Min(60, $delay * 2)
                Write-BridgeLog ('A child exited; retrying with backoff ' + $delay + ' seconds. See sshd.log/tunnel.log.')
            } else { $delay = 5 }
            # Never rename an OpenSSH log that may still have an open Windows
            # handle, or disconnect live commands merely for log rotation.
            # Those logs rotate when their corresponding child is restarted.
        } catch {
            Write-BridgeLog ('Runtime error: ' + $_.Exception.Message)
            Start-Sleep -Seconds ([Math]::Min(60, $delay))
            $delay = [Math]::Min(60, $delay * 2)
        }
    }
} finally {
    foreach ($child in @($sshProcess, $sshdProcess)) {
        if ($child -and -not $child.HasExited) { Stop-Process -Id $child.Id -ErrorAction SilentlyContinue }
    }
    Stop-ManagedChildren
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}

