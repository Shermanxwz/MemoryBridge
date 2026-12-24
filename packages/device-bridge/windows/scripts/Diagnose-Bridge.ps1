[CmdletBinding()]
param([switch]$Elevated)
. (Join-Path $PSScriptRoot 'Common.ps1')
Invoke-ElevatedSelf $PSCommandPath
Assert-Administrator

function Get-BridgeDiagnosticLogTail {
    param([Parameter(Mandatory = $true)][string]$Path)
    $stream = $null
    try {
        # Allow the writer to keep its handle, including during log rotation.
        # A writer that denies reads can still refuse this open; the caller
        # handles that one log without interrupting the rest of the diagnosis.
        $share = [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
        $stream = [IO.File]::Open($Path, [IO.FileMode]::Open, [IO.FileAccess]::Read, $share)
        $length = $stream.Length
        $start = [Math]::Max(0, $length - 65536)
        $null = $stream.Seek($start, [IO.SeekOrigin]::Begin)
        $buffer = New-Object byte[] ([int]($length - $start))
        $received = 0
        while ($received -lt $buffer.Length) {
            $count = $stream.Read($buffer, $received, $buffer.Length - $received)
            if ($count -eq 0) { break }
            $received += $count
        }
        $text = [Text.Encoding]::UTF8.GetString($buffer, 0, $received)
        $lines = @($text -split '\r?\n')
        # The first bytes of a bounded snapshot can be a partial UTF-8 line.
        if ($start -gt 0) { $lines = @($lines | Select-Object -Skip 1) }
        if ($lines.Count -gt 0 -and $lines[-1] -eq '') { $lines = @($lines | Select-Object -SkipLast 1) }
        $lines | Select-Object -Last 15
    } finally {
        if ($stream) { $stream.Dispose() }
    }
}

function Write-BridgeDiagnosticLogs {
    foreach ($filename in @('sshd.log', 'tunnel.log', 'bridge.log')) {
        try {
            $path = Join-Path $script:WdbRoot ('logs\' + $filename)
            if (-not (Test-Path -LiteralPath $path)) { continue }
            Assert-NotReparsePoint $path
            Write-Host ('--- ' + $filename + ' (last 15 lines, up to 64 KiB) ---')
            foreach ($line in @(Get-BridgeDiagnosticLogTail $path)) {
                # Never echo a credential-bearing URL or serialized key data
                # if an upstream error unexpectedly placed one in a log.
                if ($line -match '-----[A-Z ]*PRIVATE KEY-----' -or $line.Trim() -match '^[A-Za-z0-9+/=]{32,}$') {
                    Write-Output '[key data redacted]'
                } else {
                    Write-Output ($line -replace 'https?://[^\s"''<>]+', '[URL redacted]')
                }
            }
        } catch {
            # Do not print raw exception messages or stop live SSH/tunnel tasks.
            Write-Warning ($filename + ' could not be read (it may be locked or access was denied). Continuing with the remaining logs; running services were not stopped.')
        }
    }
}

try {
    $state = Get-ManagedState
    $config = Get-Content -LiteralPath (Join-Path $script:WdbRoot 'device.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    Assert-DeviceConfig $config
    $task = Get-ScheduledTask -TaskName $script:WdbTask -ErrorAction SilentlyContinue
    $info = Get-ScheduledTaskInfo -TaskName $script:WdbTask -ErrorAction SilentlyContinue
    [ordered]@{
        Device = $state.DeviceId
        Account = $state.WindowsUser
        AdministratorAccess = $state.AdminAccess
        OpenSSHBackend = Get-InstalledOpenSSHBackend $state
        OpenSSHDirectory = Get-ManagedOpenSSHDirectory $state
        TaskPresent = [bool]$task
        TaskState = $(if ($task) { [string]$task.State } else { 'Missing' })
        LastTaskResult = $(if ($info) { $info.LastTaskResult } else { $null })
        LocalSSHListening = Test-LoopbackPort ([int]$config.LocalPort)
        RelayHost = $config.RelayHost
        RelaySSHPort = $config.RelayPort
        ReversePort = $config.ReversePort
        EndToEndVerified = $false
        Note = 'Local checks cannot prove remote command success. Run windows-bridge status on RelayHost.'
    } | ConvertTo-Json
    Write-BridgeDiagnosticLogs
    exit 0
} catch { Write-Error $_ -ErrorAction Continue; exit 1 }

