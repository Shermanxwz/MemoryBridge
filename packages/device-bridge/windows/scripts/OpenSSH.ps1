# OpenSSH runtime selection and private, version-pinned standalone installation.
# Loaded by Common.ps1; no services, downloads, or machine settings change on import.
$script:WdbRuntimeManifest = Join-Path (Split-Path $PSScriptRoot -Parent) 'openssh-runtime.json'

function Get-OpenSSHMode {
    param($Config)
    if ($Config.PSObject.Properties.Name -notcontains 'WindowsOpenSSH') { return 'system' }
    if ($Config.WindowsOpenSSH -cnotin @('auto', 'system', 'standalone')) { throw 'Invalid Windows OpenSSH mode.' }
    return [string]$Config.WindowsOpenSSH
}

function Assert-OpenSSHDownloadUrl {
    param([string]$Url)
    $uri = $null
    if (-not [uri]::TryCreate($Url, [UriKind]::Absolute, [ref]$uri) -or $uri.Scheme -ne 'https' -or
        -not $uri.Host -or $uri.UserInfo -or $uri.Fragment -or $Url -match '[\x00-\x20\x7f]') {
        throw 'The standalone OpenSSH download requires an HTTPS URL without credentials or fragments.'
    }
}

function Get-OpenSSHPackage {
    $package = Get-Content -LiteralPath $script:WdbRuntimeManifest -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($package.SchemaVersion -ne 1 -or $package.Architecture -cne 'x64' -or
        $package.Version -notmatch '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+p[0-9]+-Preview$' -or
        $package.Sha256 -notmatch '^[a-f0-9]{64}$' -or $package.Size -le 0 -or $package.Size -gt 52428800) {
        throw 'Invalid pinned OpenSSH package manifest.'
    }
    Assert-OpenSSHDownloadUrl $package.DownloadUrl
    foreach ($entry in $package.Files.PSObject.Properties) {
        # Normalize algorithm-qualified checksums and retain support for older bundles.
        if ($entry.Value -cmatch '^sha256:([a-f0-9]{64})$') { $entry.Value = $Matches[1] }
        # Normalize algorithm-qualified checksums and retain support for older bundles.
        if ($entry.Value -cmatch '^sha256:([a-f0-9]{64})$') { $entry.Value = $Matches[1] }
        if ($entry.Name -match '(^/|\\|(^|/)\.\.(/|$)|:)' -or $entry.Value -notmatch '^[a-f0-9]{64}$') {
            throw 'Unsafe OpenSSH package file manifest.'
        }
    }
    foreach ($name in @('ssh.exe', 'sshd.exe', 'sshd-auth.exe', 'sshd-session.exe', 'ssh-shellhost.exe', 'ssh-keygen.exe', 'sftp-server.exe', 'libcrypto.dll')) {
        if ($package.Files.PSObject.Properties.Name -notcontains $name) { throw ('Incomplete OpenSSH file manifest: ' + $name) }
    }
    return $package
}

function Test-MicrosoftOpenSSHSignature {
    param([string]$Path)
    $signature = Get-AuthenticodeSignature -LiteralPath $Path
    return ($signature.Status -eq 'Valid' -and $signature.SignerCertificate -and
        $signature.SignerCertificate.Subject -match '(?:^|,\s*)O=Microsoft Corporation(?:,|$)')
}

function Test-SystemOpenSSH {
    param([string]$Directory)
    $versions = @()
    foreach ($name in @('sshd.exe', 'ssh.exe', 'ssh-keygen.exe', 'sftp-server.exe')) {
        $path = Join-Path $Directory $name
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $false }
        $item = Get-Item -LiteralPath $path
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0 -or -not $item.VersionInfo.FileVersion) { return $false }
        if (-not (Test-MicrosoftOpenSSHSignature $path)) { return $false }
        $versions += [string]$item.VersionInfo.FileVersion
    }
    return @($versions | Select-Object -Unique).Count -eq 1
}

function Test-OpenSSHConfiguration {
    param([string]$Executable, [string]$Configuration)
    $previous = $ErrorActionPreference
    try {
        # Native diagnostic stderr must not terminate Windows PowerShell 5.1
        # before its exit status is examined.
        $ErrorActionPreference = 'Continue'
        $messages = & $Executable -t -f $Configuration 2>&1
        $passed = $LASTEXITCODE -eq 0
        foreach ($message in $messages) { Write-Host ([string]$message) }
        return $passed
    } catch { return $false }
    finally { $ErrorActionPreference = $previous }
}

function Install-SystemOpenSSH {
    $directory = Join-Path $env:WINDIR 'System32\OpenSSH'
    if (-not (Test-Path -LiteralPath (Join-Path $directory 'sshd.exe'))) {
        Write-Host 'Installing the Microsoft OpenSSH optional feature. Windows Update access may be required.'
        $ruleBefore = @(Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue)
        try {
            $capability = Add-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0'
            if ($capability.RestartNeeded) { throw 'Windows requests a restart. Restart and run this same installer again.' }
        } finally {
            if ($ruleBefore.Count -eq 0) {
                Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue | Disable-NetFirewallRule
            }
        }
    }
    if (-not (Test-Path -LiteralPath (Join-Path $directory 'ssh.exe'))) {
        Write-Host 'Installing the Microsoft OpenSSH client optional feature.'
        $capability = Add-WindowsCapability -Online -Name 'OpenSSH.Client~~~~0.0.1.0'
        if ($capability.RestartNeeded) { throw 'Windows requests a restart. Restart and run this same installer again.' }
    }
    if (-not (Test-SystemOpenSSH $directory)) {
        throw 'System OpenSSH components are missing, mismatched, or untrusted. Use a standalone-enabled device bundle, or repair Windows OpenSSH.'
    }
    return [pscustomobject]@{ Backend = 'system'; Version = ''; Directory = $directory }
}

function Get-StandaloneOpenSSHRoot {
    param([string]$DeviceId)
    if ($DeviceId -notmatch '^[a-z][a-z0-9-]{1,31}$') { throw 'Invalid standalone runtime device identity.' }
    return Join-Path (Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'DeviceBridgeOpenSSH') $DeviceId
}

function Assert-OpenSSHApplicationAcl {
    param([string]$Path)
    Assert-NotReparsePoint $Path
    $acl = Get-Acl -LiteralPath $Path
    if ($acl.GetOwner([Security.Principal.SecurityIdentifier]).Value -notin @('S-1-5-18', 'S-1-5-32-544')) {
        throw 'OpenSSH runtime must be owned by SYSTEM or Administrators.'
    }
    if (-not $acl.AreAccessRulesProtected) { throw 'OpenSSH runtime permissions must be protected.' }
    foreach ($rule in $acl.Access) {
        if ($rule.AccessControlType -ne 'Allow') { continue }
        $sid = $rule.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value
        if ($sid -in @('S-1-5-18', 'S-1-5-32-544')) { continue }
        $allowed = [Security.AccessControl.FileSystemRights]::ReadAndExecute -bor [Security.AccessControl.FileSystemRights]::Synchronize
        if ($sid -ne 'S-1-5-32-545' -or ([int]$rule.FileSystemRights -band (-bnot [int]$allowed)) -ne 0) {
            throw 'OpenSSH runtime grants access beyond the permitted read/execute users.'
        }
    }
}

function Set-OpenSSHApplicationAcl {
    param([string]$Path, [switch]$Directory)
    Set-ProtectedAcl $Path -Directory:$Directory
    $acl = Get-Acl -LiteralPath $Path
    $users = New-Object Security.Principal.SecurityIdentifier('S-1-5-32-545')
    $rule = if ($Directory) {
        New-Object Security.AccessControl.FileSystemAccessRule($users, 'ReadAndExecute', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
    } else { New-Object Security.AccessControl.FileSystemAccessRule($users, 'ReadAndExecute', 'Allow') }
    $acl.AddAccessRule($rule)
    Set-Acl -LiteralPath $Path -AclObject $acl
}

function New-OpenSSHPrivateDirectory {
    param([string]$Path)
    Assert-NotReparsePoint $Path
    if (Test-Path -LiteralPath $Path) { throw 'A standalone staging directory already exists.' }
    $acl = New-Object Security.AccessControl.DirectorySecurity
    $acl.SetAccessRuleProtection($true, $false)
    $admins = New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544')
    $acl.SetOwner($admins)
    foreach ($value in @('S-1-5-18', 'S-1-5-32-544')) {
        $sid = New-Object Security.Principal.SecurityIdentifier($value)
        $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')))
    }
    [IO.Directory]::CreateDirectory($Path, $acl) | Out-Null
}

function Assert-StandaloneOpenSSHOwner {
    param([string]$Root, [string]$DeviceId)
    if ($Root -ine (Get-StandaloneOpenSSHRoot $DeviceId)) { throw 'Unexpected standalone OpenSSH root.' }
    Assert-OpenSSHApplicationAcl (Split-Path $Root -Parent)
    Assert-OpenSSHApplicationAcl $Root
    $markerPath = Join-Path $Root 'runtime-owner.json'
    Assert-OpenSSHApplicationAcl $markerPath
    $marker = Get-Content -LiteralPath $markerPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($marker.ManagedBy -cne $script:WdbMarker -or $marker.DeviceId -cne $DeviceId) {
        throw 'Standalone OpenSSH ownership marker mismatch.'
    }
}

function Assert-OpenSSHArchive {
    param([string]$Path, $Package)
    if ((Get-Item -LiteralPath $Path).Length -ne $Package.Size -or
        (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash -ne $Package.Sha256) {
        throw 'Standalone OpenSSH download failed its pinned SHA-256 check.'
    }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [IO.Compression.ZipFile]::OpenRead($Path)
    try {
        $seen = @{}
        foreach ($entry in $archive.Entries) {
            if (-not $entry.FullName.StartsWith('OpenSSH-Win64/', [StringComparison]::Ordinal) -or
                $entry.FullName -match '(^/|\\|(^|/)\.\.(/|$)|:)' -or $seen.ContainsKey($entry.FullName)) {
                throw 'Unsafe or duplicate standalone OpenSSH archive entry.'
            }
            $seen[$entry.FullName] = $true
        }
    } finally { $archive.Dispose() }
}

function Assert-OpenSSHFiles {
    param([string]$Directory, $Package, [switch]$CheckSignatures, [switch]$CheckAcl)
    if ($CheckAcl) { Assert-OpenSSHApplicationAcl $Directory }
    foreach ($entry in $Package.Files.PSObject.Properties) {
        $path = Join-Path $Directory $entry.Name
        Assert-NotReparsePoint $path
        if (-not (Test-Path -LiteralPath $path -PathType Leaf) -or
            (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $entry.Value) {
            throw ('OpenSSH file verification failed: ' + $entry.Name)
        }
        if ($CheckSignatures -and [IO.Path]::GetExtension($path) -in @('.exe', '.dll') -and
            -not (Test-MicrosoftOpenSSHSignature $path)) { throw ('Invalid Microsoft signature: ' + $entry.Name) }
    }
    $allowed = @($Package.Files.PSObject.Properties | ForEach-Object { $_.Name })
    $pending = New-Object 'System.Collections.Generic.Queue[object]'
    $pending.Enqueue([pscustomobject]@{ Path = $Directory; Prefix = '' })
    while ($pending.Count -gt 0) {
        $current = $pending.Dequeue()
        foreach ($item in @(Get-ChildItem -LiteralPath $current.Path -Force)) {
            Assert-NotReparsePoint $item.FullName
            if ($CheckAcl) { Assert-OpenSSHApplicationAcl $item.FullName }
            $relative = if ($current.Prefix) { $current.Prefix + '/' + $item.Name } else { $item.Name }
            if ($item.PSIsContainer) {
                $pending.Enqueue([pscustomobject]@{ Path = $item.FullName; Prefix = $relative })
            } elseif ($allowed -notcontains $relative) {
                throw 'Unexpected file in standalone OpenSSH directory.'
            }
        }
    }
}

function Install-StandaloneOpenSSH {
    param($Config)
    $processors = @(Get-CimInstance Win32_Processor)
    if ($processors.Count -eq 0 -or @($processors | Where-Object { $_.Architecture -ne 9 }).Count -ne 0) {
        throw 'The pinned standalone OpenSSH package supports x64 Windows. Use healthy system OpenSSH on other architectures.'
    }
    $package = Get-OpenSSHPackage
    $root = Get-StandaloneOpenSSHRoot $Config.DeviceId
    $base = Split-Path $root -Parent
    $versionRoot = Join-Path $root $package.Version
    $directory = Join-Path $versionRoot 'OpenSSH-Win64'
    Write-Warning ('Using Microsoft standalone OpenSSH ' + $package.Version + ' (Preview). DeviceBridge owns its updates; Windows Update will not update this copy.')
    if (Test-Path -LiteralPath $root) {
        Assert-StandaloneOpenSSHOwner $root $Config.DeviceId
        if (Test-Path -LiteralPath $directory) {
            Assert-OpenSSHApplicationAcl $versionRoot
            Assert-OpenSSHFiles $directory $package -CheckSignatures -CheckAcl
            return [pscustomobject]@{ Backend = 'standalone'; Version = $package.Version; Directory = $directory }
        }
    }
    if (-not (Test-Path -LiteralPath $base)) {
        New-OpenSSHPrivateDirectory $base
        Set-OpenSSHApplicationAcl $base -Directory
    } else { Assert-OpenSSHApplicationAcl $base }
    if (-not (Test-Path -LiteralPath $root)) {
        New-OpenSSHPrivateDirectory $root
        Write-Utf8File (Join-Path $root 'runtime-owner.json') (([ordered]@{ ManagedBy = $script:WdbMarker; DeviceId = $Config.DeviceId }) | ConvertTo-Json)
        Set-OpenSSHApplicationAcl (Join-Path $root 'runtime-owner.json')
        Set-OpenSSHApplicationAcl $root -Directory
    }
    $work = Join-Path $root ('.download-' + [Guid]::NewGuid().ToString('N'))
    New-OpenSSHPrivateDirectory $work
    try {
        $url = [string]$package.DownloadUrl
        if ($Config.PSObject.Properties.Name -contains 'OpenSSHDownloadUrl') { $url = [string]$Config.OpenSSHDownloadUrl }
        Assert-OpenSSHDownloadUrl $url
        $zip = Join-Path $work 'openssh.zip'
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Write-Host 'Downloading the verified standalone OpenSSH package (about 6 MB).'
        try { Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing -TimeoutSec 120 }
        catch { throw 'Standalone OpenSSH download failed. Retry the same installer; the controller can provide an HTTPS mirror.' }
        Assert-OpenSSHArchive $zip $package
        $unpacked = Join-Path $work 'unpacked'
        New-OpenSSHPrivateDirectory $unpacked
        Expand-Archive -LiteralPath $zip -DestinationPath $unpacked
        $source = Join-Path $unpacked 'OpenSSH-Win64'
        Assert-OpenSSHFiles $source $package -CheckSignatures
        foreach ($item in @(Get-ChildItem -LiteralPath $source -Recurse -Force)) {
            Set-OpenSSHApplicationAcl $item.FullName -Directory:$item.PSIsContainer
        }
        Set-OpenSSHApplicationAcl $source -Directory
        if (-not (Test-Path -LiteralPath $versionRoot)) {
            New-OpenSSHPrivateDirectory $versionRoot
            Set-OpenSSHApplicationAcl $versionRoot -Directory
        } else { Assert-OpenSSHApplicationAcl $versionRoot }
        if (Test-Path -LiteralPath $directory) { throw 'The standalone destination appeared during installation; retry safely.' }
        Move-Item -LiteralPath $source -Destination $directory
        Assert-OpenSSHFiles $directory $package -CheckAcl
        return [pscustomobject]@{ Backend = 'standalone'; Version = $package.Version; Directory = $directory }
    } finally {
        if (Test-Path -LiteralPath $work) {
            Assert-NotReparsePoint $work
            foreach ($item in @(Get-ChildItem -LiteralPath $work -Recurse -Force)) { Assert-NotReparsePoint $item.FullName }
            Remove-Item -LiteralPath $work -Recurse -Force
        }
    }
}

function Get-InstalledOpenSSHBackend {
    param($State)
    if ($State.PSObject.Properties.Name -notcontains 'OpenSSHBackend') { return 'system' }
    if ($State.OpenSSHBackend -cnotin @('system', 'standalone')) { throw 'Unknown installed OpenSSH backend.' }
    return [string]$State.OpenSSHBackend
}

function Resolve-OpenSSHRuntime {
    param($Config, $Existing)
    $mode = Get-OpenSSHMode $Config
    if ($Existing) {
        $installed = Get-InstalledOpenSSHBackend $Existing
        if ($installed -eq 'standalone') {
            $package = Get-OpenSSHPackage
            if ($Existing.OpenSSHVersion -cne $package.Version) { throw 'The installed standalone runtime version differs. Review the runtime upgrade before replacing it.' }
            return Install-StandaloneOpenSSH $Config
        }
        # Existing system installations move only with an explicit standalone bundle.
        if ($mode -ne 'standalone') { return Install-SystemOpenSSH }
    }
    if ($mode -eq 'system') { return Install-SystemOpenSSH }
    $system = Join-Path $env:WINDIR 'System32\OpenSSH'
    if ($mode -eq 'auto' -and (Test-SystemOpenSSH $system)) {
        return [pscustomobject]@{ Backend = 'system'; Version = ''; Directory = $system }
    }
    return Install-StandaloneOpenSSH $Config
}

function Get-ManagedOpenSSHDirectory {
    param($State)
    if ((Get-InstalledOpenSSHBackend $State) -eq 'system') { return Join-Path $env:WINDIR 'System32\OpenSSH' }
    $package = Get-OpenSSHPackage
    if ($State.OpenSSHVersion -cne $package.Version) { throw 'Installed standalone OpenSSH version does not match its manifest.' }
    $root = Get-StandaloneOpenSSHRoot $State.DeviceId
    Assert-StandaloneOpenSSHOwner $root $State.DeviceId
    $versionRoot = Join-Path $root $package.Version
    Assert-OpenSSHApplicationAcl $versionRoot
    $directory = Join-Path $versionRoot 'OpenSSH-Win64'
    Assert-OpenSSHFiles $directory $package -CheckAcl
    return $directory
}

function Remove-StandaloneOpenSSH {
    param($State)
    $root = Get-StandaloneOpenSSHRoot $State.DeviceId
    if (-not (Test-Path -LiteralPath $root)) { return }
    Assert-StandaloneOpenSSHOwner $root $State.DeviceId
    # This exact device-owned directory contains program files only, never workspaces.
    foreach ($item in @(Get-ChildItem -LiteralPath $root -Recurse -Force)) { Assert-NotReparsePoint $item.FullName }
    Remove-Item -LiteralPath $root -Recurse -Force
    $base = Split-Path $root -Parent
    if (@(Get-ChildItem -LiteralPath $base -Force).Count -eq 0) { Remove-Item -LiteralPath $base }
}
