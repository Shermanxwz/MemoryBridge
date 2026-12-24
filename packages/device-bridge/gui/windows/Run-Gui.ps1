[CmdletBinding()]
param()
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$guiRoot = Join-Path (Join-Path $env:ProgramData 'WindowsDeviceBridge') 'gui'
$configPath = Join-Path $guiRoot 'gui.json'
$tokenPath = Join-Path $guiRoot 'token.txt'
$logRoot = Join-Path $guiRoot 'logs'
New-Item -ItemType Directory -Path $logRoot -Force | Out-Null

$mutex = New-Object Threading.Mutex($false, 'Global\WindowsDeviceBridgeGui')
if (-not $mutex.WaitOne(0)) { exit 0 }

function Rotate-GuiLog {
    param([string]$Path)
    if ((Test-Path -LiteralPath $Path) -and (Get-Item -LiteralPath $Path).Length -gt 1048576) {
        for ($n = 2; $n -ge 1; $n--) {
            if (Test-Path -LiteralPath ($Path + '.' + $n)) { Move-Item -LiteralPath ($Path + '.' + $n) -Destination ($Path + '.' + ($n + 1)) -Force }
        }
        Move-Item -LiteralPath $Path -Destination ($Path + '.1') -Force
    }
}

function Write-GuiLog {
    param([string]$Message)
    try {
        $p = Join-Path $logRoot 'gui-daemon.log'
        Rotate-GuiLog $p
        [IO.File]::AppendAllText($p, ([DateTimeOffset]::UtcNow.ToString('o') + ' ' + $Message + "`r`n"), (New-Object Text.UTF8Encoding($false)))
    } catch { }
}

$child = $null
try {
    $cfg = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($cfg.ManagedBy -cne 'WindowsDeviceBridgeGui:v1') { throw 'Invalid GUI config marker.' }
    $token = (Get-Content -LiteralPath $tokenPath -Raw -Encoding UTF8).Trim()
    if ($token.Length -lt 32) { throw 'Invalid GUI bearer token.' }
    $binary = [string]$cfg.BinaryPath
    if (-not (Test-Path -LiteralPath $binary -PathType Leaf)) { throw ('Missing cua-driver binary: ' + $binary) }

    $delay = 2
    while ($true) {
        try {
            $psi = New-Object Diagnostics.ProcessStartInfo
            $psi.FileName = $binary
            $args = 'serve --no-overlay --permission-mode ' + [string]$cfg.PermissionMode
            if ($cfg.PermissionMode -ceq 'unrestricted') {
                $args += ' --dangerously-bypass-approvals'
            }
            $psi.Arguments = $args
            $psi.WorkingDirectory = (Split-Path $binary -Parent)
            $psi.UseShellExecute = $false
            $psi.CreateNoWindow = $true
            $psi.RedirectStandardOutput = $true
            $psi.RedirectStandardError = $true
            # Pass auth token and privacy flags strictly via process environment (never argv).
            $psi.EnvironmentVariables['CUA_DRIVER_RS_MCP_HTTP_PORT'] = [string]$cfg.LocalGuiPort
            $psi.EnvironmentVariables['CUA_DRIVER_RS_MCP_HTTP_TOKEN'] = $token
            $psi.EnvironmentVariables['CUA_DRIVER_RS_TELEMETRY_ENABLED'] = '0'
            $psi.EnvironmentVariables['CUA_TELEMETRY_ENABLED'] = '0'
            $psi.EnvironmentVariables['CUA_TELEMETRY'] = '0'
            $psi.EnvironmentVariables['CUA_DRIVER_RS_PERMISSIONS_GATE'] = '0'
            $psi.EnvironmentVariables['CUA_DRIVER_PERMISSION_MODE'] = [string]$cfg.PermissionMode
            if ($cfg.PermissionMode -ceq 'unrestricted') {
                $psi.EnvironmentVariables['CUA_DRIVER_DANGEROUSLY_BYPASS_APPROVALS'] = '1'
            } else {
                $psi.EnvironmentVariables['CUA_DRIVER_DISABLE_UNRESTRICTED'] = '1'
            }

            $child = [Diagnostics.Process]::Start($psi)
            Write-GuiLog ('Started cua-driver serve on 127.0.0.1:' + $cfg.LocalGuiPort + ' (pid=' + $child.Id + ', mode=' + $cfg.PermissionMode + ')')
            $startedAt = [DateTimeOffset]::UtcNow
            # Drain stdout/stderr asynchronously so buffers never block cua-driver.
            $outTask = $child.StandardOutput.ReadToEndAsync()
            $errTask = $child.StandardError.ReadToEndAsync()
            $child.WaitForExit()
            $code = $child.ExitCode
            $errTail = ''
            try { $errTail = $errTask.Result } catch { }
            if ($errTail.Length -gt 600) { $errTail = $errTail.Substring($errTail.Length - 600) }
            Write-GuiLog ('cua-driver exited (code=' + $code + ') ' + ($errTail -replace '[\r\n]+', ' '))
            if (([DateTimeOffset]::UtcNow - $startedAt).TotalSeconds -gt 30) { $delay = 2 }
            else { $delay = [Math]::Min(60, $delay * 2) }
            Start-Sleep -Seconds $delay
        } catch {
            Write-GuiLog ('Supervisor error: ' + $_.Exception.Message)
            Start-Sleep -Seconds ([Math]::Min(60, $delay))
            $delay = [Math]::Min(60, $delay * 2)
        }
    }
} finally {
    if ($child -and -not $child.HasExited) {
        try { $child.Kill() } catch { }
    }
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}
