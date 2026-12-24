"""Exercise standalone OpenSSH decisions and integrity checks without installing it."""

import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import warnings
import zipfile


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "windows/scripts/OpenSSH.ps1"
POWERSHELL = (os.environ.get("DEVICE_BRIDGE_TEST_PWSH")
              or shutil.which("powershell") or shutil.which("pwsh"))


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def ps_json(value):
    encoded = base64.b64encode(json.dumps(value).encode()).decode()
    return ("([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String("
            + literal(encoded) + ")) | ConvertFrom-Json)")


@unittest.skipUnless(POWERSHELL, "PowerShell is required for isolated Windows runtime checks")
class WindowsOpenSSHRuntimeTests(unittest.TestCase):
    def run_powershell(self, body, *, timeout=30):
        # Load function definitions through the parser, never the module's top-level
        # code. OS mutations fail closed unless a scenario explicitly mocks them.
        prelude = r"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$tokens = $null
$errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile(__SOURCE__, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw ($errors | Out-String) }
foreach ($function in $ast.FindAll({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] }, $false)) {
    . ([ScriptBlock]::Create($function.Extent.Text))
}
function Write-Host { param([Parameter(ValueFromRemainingArguments = $true)]$Value) }
function Write-Warning { param([string]$Message) }
function Add-WindowsCapability { throw 'Unexpected real Windows optional-feature operation' }
function Invoke-WebRequest { throw 'Unexpected real network download' }
function Set-Acl { throw 'Unexpected real Windows ACL mutation' }
function New-LocalUser { throw 'Unexpected real Windows account mutation' }
function Register-ScheduledTask { throw 'Unexpected real Windows task mutation' }
function Start-Service { throw 'Unexpected real service mutation' }
function Stop-Service { throw 'Unexpected real service mutation' }
function Set-ItemProperty { throw 'Unexpected real registry mutation' }
""".replace("__SOURCE__", literal(SOURCE))
        with tempfile.TemporaryDirectory(prefix="devicebridge-runtime-test-") as directory:
            script = Path(directory) / "fixture.ps1"
            script.write_text(prelude + "\n" + body, encoding="utf-8-sig")
            result = subprocess.run(
                [POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(script)],
                capture_output=True, text=True, timeout=timeout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_legacy_package_uses_system_and_explicit_modes_are_preserved(self):
        result = self.run_powershell(r"""
$result = @((Get-OpenSSHMode ([pscustomobject]@{ DeviceId = 'windows-test' })))
foreach ($mode in @('auto', 'system', 'standalone')) {
    $result += Get-OpenSSHMode ([pscustomobject]@{ WindowsOpenSSH = $mode })
}
ConvertTo-Json -InputObject $result -Compress
""")
        self.assertEqual(result, ["system", "auto", "system", "standalone"])

    def test_invalid_backend_modes_are_rejected(self):
        result = self.run_powershell(r"""
$result = @()
foreach ($mode in @('', 'portable', '../system', $null, $true, 1, @('auto', 'system'))) {
    try { $null = Get-OpenSSHMode ([pscustomobject]@{ WindowsOpenSSH = $mode }); $result += $false }
    catch { $result += $true }
}
ConvertTo-Json -InputObject $result -Compress
""")
        self.assertEqual(result, [True] * 7)

    def test_legacy_installation_backend_is_system(self):
        result = self.run_powershell(r"""
Get-InstalledOpenSSHBackend ([pscustomobject]@{ DeviceId = 'windows-test' }) | ConvertTo-Json -Compress
""")
        self.assertEqual(result, "system")

    def test_installed_backend_cannot_inject_a_runtime_path(self):
        result = self.run_powershell(r"""
$result = @()
foreach ($backend in @('C:\Users\someone\sshd.exe', '../standalone', '', $null, @('system', 'standalone'))) {
    try { $null = Get-InstalledOpenSSHBackend ([pscustomobject]@{ OpenSSHBackend = $backend }); $result += $false }
    catch { $result += $true }
}
ConvertTo-Json -InputObject $result -Compress
""")
        self.assertEqual(result, [True] * 5)

    def test_download_urls_require_https_and_exclude_credentials(self):
        values = ["https://downloads.example.test/openssh.zip", "http://downloads.example.test/a.zip",
                  "file:///C:/openssh.zip", "https://user@example.test/a.zip",
                  "https://example.test/a.zip#fragment", "https://example.test/a\n.zip"]
        result = self.run_powershell("$values = " + ps_json(values) + r"""
$result = @()
foreach ($url in $values) {
    try { Assert-OpenSSHDownloadUrl $url; $result += $true }
    catch { $result += $false }
}
ConvertTo-Json -InputObject $result -Compress
""")
        self.assertEqual(result, [True, False, False, False, False, False])

    def test_auto_selection_and_repair_preserve_the_chosen_backend_and_privilege(self):
        cases = [
            {"mode": "auto", "healthy": True, "existing": None, "want": "system", "install": ""},
            {"mode": "auto", "healthy": False, "existing": None, "want": "standalone", "install": "standalone"},
            {"mode": "standalone", "healthy": True, "existing": None, "want": "standalone", "install": "standalone"},
            {"mode": "system", "healthy": False, "existing": None, "want": "system", "install": "system"},
            {"mode": "auto", "healthy": False, "existing": {"DeviceId": "windows-test"}, "want": "system", "install": "system"},
            {"mode": "standalone", "healthy": True, "existing": {"DeviceId": "windows-test"}, "want": "standalone", "install": "standalone"},
            {"mode": "auto", "healthy": True, "existing": {"OpenSSHBackend": "standalone", "OpenSSHVersion": "test-version"}, "want": "standalone", "install": "standalone"},
        ]
        result = self.run_powershell("$cases = " + ps_json(cases) + r"""
$env:WINDIR = [IO.Path]::GetTempPath()
function Test-SystemOpenSSH { param($Directory); return $global:Healthy }
function Install-SystemOpenSSH { $global:Installed = 'system'; return [pscustomobject]@{ Backend = 'system' } }
function Install-StandaloneOpenSSH { param($Config); $global:Installed = 'standalone'; return [pscustomobject]@{ Backend = 'standalone' } }
function Get-OpenSSHPackage { return [pscustomobject]@{ Version = 'test-version' } }
$result = @()
foreach ($case in $cases) {
    $global:Healthy = $case.healthy
    $global:Installed = ''
    $config = [pscustomobject]@{ DeviceId = 'windows-test'; WindowsOpenSSH = $case.mode; AdminAccess = $false }
    $resolved = Resolve-OpenSSHRuntime $config $case.existing
    $result += [pscustomobject]@{ backend = $resolved.Backend; install = $global:Installed; admin = $config.AdminAccess }
}
ConvertTo-Json -InputObject $result -Compress
""")
        self.assertEqual(result, [{"backend": case["want"], "install": case["install"], "admin": False}
                                  for case in cases])

    def test_existing_standalone_version_is_not_silently_upgraded(self):
        result = self.run_powershell(r"""
function Get-OpenSSHPackage { return [pscustomobject]@{ Version = 'new-preview' } }
function Install-StandaloneOpenSSH { throw 'Unexpected runtime replacement' }
$config = [pscustomobject]@{ WindowsOpenSSH = 'auto' }
$existing = [pscustomobject]@{ OpenSSHBackend = 'standalone'; OpenSSHVersion = 'older-version' }
$message = ''
try { $null = Resolve-OpenSSHRuntime $config $existing } catch { $message = $_.Exception.Message }
$message | ConvertTo-Json -Compress
""")
        self.assertIn("version differs", result)

    def test_explicit_system_failure_does_not_switch_to_standalone(self):
        result = self.run_powershell(r"""
function Install-SystemOpenSSH { throw 'Windows Update unavailable' }
function Install-StandaloneOpenSSH { throw 'Unexpected preview installation' }
$message = ''
try { $null = Resolve-OpenSSHRuntime ([pscustomobject]@{ WindowsOpenSSH = 'system' }) $null }
catch { $message = $_.Exception.Message }
$message | ConvertTo-Json -Compress
""")
        self.assertEqual(result, "Windows Update unavailable")

    def test_configuration_failure_falls_back_only_for_a_new_auto_system_install(self):
        source = (ROOT / "windows/scripts/Install-Bridge.ps1").read_text()
        start = source.index("    $configurationPassed = Test-OpenSSHConfiguration")
        end = source.index("    $state = ", start)
        fragment = source[start:end]
        cases = [
            {"mode": "auto", "existing": False, "backend": "system", "checks": [True], "accepted": True, "installs": 0},
            {"mode": "auto", "existing": False, "backend": "system", "checks": [False, True], "accepted": True, "installs": 1},
            {"mode": "auto", "existing": False, "backend": "system", "checks": [False, False], "accepted": False, "installs": 1},
            {"mode": "auto", "existing": True, "backend": "system", "checks": [False], "accepted": False, "installs": 0},
            {"mode": "system", "existing": False, "backend": "system", "checks": [False], "accepted": False, "installs": 0},
            {"mode": "standalone", "existing": False, "backend": "standalone", "checks": [False], "accepted": False, "installs": 0},
        ]
        result = self.run_powershell("$cases = " + ps_json(cases) + "; $fragment = " + literal(fragment) + r"""
function Test-OpenSSHConfiguration {
    param($Executable, $Configuration)
    $answer = $global:Case.checks[$global:CheckIndex]
    $global:CheckIndex++
    return $answer
}
function Install-StandaloneOpenSSH {
    param($Config)
    $global:Installs++
    return [pscustomobject]@{ Backend = 'standalone'; Version = 'test'; Directory = (Join-Path ([IO.Path]::GetTempPath()) 'standalone') }
}
function Write-Utf8File { param($Path, $Text); $global:Written = $Text }
function Set-ProtectedAcl { param($Path) }
$result = @()
foreach ($case in $cases) {
    $global:Case = $case
    $global:CheckIndex = 0
    $global:Installs = 0
    $global:Written = ''
    $config = [pscustomobject]@{ WindowsOpenSSH = $case.mode; AdminAccess = $false }
    $existing = if ($case.existing) { [pscustomobject]@{ DeviceId = 'windows-test' } } else { $null }
    $runtime = [pscustomobject]@{ Backend = $case.backend; Directory = (Join-Path ([IO.Path]::GetTempPath()) 'system') }
    $sshDirectory = $runtime.Directory
    $sshd = Join-Path $sshDirectory 'sshd.exe'
    $sftpPath = (Join-Path $sshDirectory 'sftp-server.exe').Replace('\', '/')
    $serverPath = Join-Path ([IO.Path]::GetTempPath()) 'not-written-config'
    $serverConfig = 'Subsystem sftp "' + $sftpPath + '"'
    $accepted = $true
    try { . ([ScriptBlock]::Create($fragment)) } catch { $accepted = $false }
    $result += [pscustomobject]@{
        accepted = $accepted; installs = $global:Installs; checks = $global:CheckIndex
        admin = $config.AdminAccess; updated_sftp = $global:Written.Contains('/standalone/sftp-server.exe')
    }
}
ConvertTo-Json -InputObject $result -Compress
""")
        self.assertEqual(result, [{"accepted": case["accepted"], "installs": case["installs"],
                                   "checks": len(case["checks"]), "admin": False,
                                   "updated_sftp": case["installs"] == 1} for case in cases])

    def test_system_health_requires_complete_matching_microsoft_signed_components(self):
        cases = [{"missing": "", "mismatch": "", "untrusted": "", "reparse": ""},
                 {"missing": "sshd.exe", "mismatch": "", "untrusted": "", "reparse": ""},
                 {"missing": "", "mismatch": "sshd.exe", "untrusted": "", "reparse": ""},
                 {"missing": "", "mismatch": "", "untrusted": "sftp-server.exe", "reparse": ""},
                 {"missing": "", "mismatch": "", "untrusted": "", "reparse": "ssh.exe"}]
        result = self.run_powershell("$cases = " + ps_json(cases) + r"""
function Test-Path { param($LiteralPath, $PathType); return (Split-Path -Path $LiteralPath -Leaf) -ne $global:Case.missing }
function Get-Item {
    param($LiteralPath)
    $name = Split-Path -Path $LiteralPath -Leaf
    $version = if ($name -eq $global:Case.mismatch) { [version]::new(9, 5, 0, 1).ToString() } else { [version]::new(9, 5, 5, 1).ToString() }
    $attributes = if ($name -eq $global:Case.reparse) { [IO.FileAttributes]::ReparsePoint } else { [IO.FileAttributes]::Normal }
    return [pscustomobject]@{ Attributes = $attributes; VersionInfo = [pscustomobject]@{ FileVersion = $version } }
}
function Get-AuthenticodeSignature {
    param($LiteralPath)
    $status = if ((Split-Path -Path $LiteralPath -Leaf) -eq $global:Case.untrusted) { 'NotSigned' } else { 'Valid' }
    return [pscustomobject]@{ Status = $status; SignerCertificate = [pscustomobject]@{ Subject = 'CN=Microsoft Corporation, O=Microsoft Corporation, C=US' } }
}
$result = @()
foreach ($case in $cases) { $global:Case = $case; $result += Test-SystemOpenSSH ([IO.Path]::GetTempPath()) }
ConvertTo-Json -InputObject $result -Compress
""")
        self.assertEqual(result, [True, False, False, False, False])

    def test_archive_hash_and_length_are_verified_before_extracting(self):
        with tempfile.TemporaryDirectory(prefix="devicebridge-archive-") as directory:
            good = Path(directory) / "valid.zip"
            with zipfile.ZipFile(good, "w") as archive:
                archive.writestr("OpenSSH-Win64/sshd.exe", b"fixture binary")
            data = good.read_bytes()
            wrong_size = Path(directory) / "truncated.zip"
            wrong_size.write_bytes(data[:-1])
            wrong_hash = Path(directory) / "changed.zip"
            wrong_hash.write_bytes(bytes([data[0] ^ 1]) + data[1:])
            package = {"Size": len(data), "Sha256": hashlib.sha256(data).hexdigest()}
            result = self.run_powershell("$package = " + ps_json(package) + "; $paths = "
                                        + ps_json([str(good), str(wrong_size), str(wrong_hash)]) + r"""
$result = @()
foreach ($path in $paths) {
    try { Assert-OpenSSHArchive $path $package; $result += $true }
    catch { $result += $false }
}
ConvertTo-Json -InputObject $result -Compress
""")
        self.assertEqual(result, [True, False, False])

    def test_archive_rejects_traversal_absolute_paths_and_duplicate_entries(self):
        with tempfile.TemporaryDirectory(prefix="devicebridge-archive-layout-") as directory:
            cases = []
            for index, names in enumerate([
                    ["OpenSSH-Win64/../escape.exe"], ["/OpenSSH-Win64/sshd.exe"],
                    ["OtherFolder/sshd.exe"], ["OpenSSH-Win64/dir\\escape.exe"],
                    ["OpenSSH-Win64/sshd.exe", "OpenSSH-Win64/sshd.exe"],
                    ["OpenSSH-Win64/sshd.exe", "OpenSSH-Win64/SSHD.EXE"]]):
                path = Path(directory) / f"unsafe-{index}.zip"
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    with zipfile.ZipFile(path, "w") as archive:
                        for name in names:
                            # ZipInfo normalizes backslashes on Windows. Keep the
                            # original spelling so this remains a malicious ZIP,
                            # rather than silently testing a harmless slash path.
                            entry = zipfile.ZipInfo(name)
                            entry.filename = name
                            archive.writestr(entry, b"fixture")
                with zipfile.ZipFile(path) as archive:
                    self.assertEqual([entry.orig_filename for entry in archive.infolist()], names)
                data = path.read_bytes()
                cases.append({"path": str(path), "package": {"Size": len(data), "Sha256": hashlib.sha256(data).hexdigest()}})
            result = self.run_powershell("$cases = " + ps_json(cases) + r"""
$result = @()
foreach ($case in $cases) {
    try { Assert-OpenSSHArchive $case.path $case.package; $result += $false }
    catch { $result += $true }
}
ConvertTo-Json -InputObject $result -Compress
""")
        self.assertEqual(result, [True] * 6)

    def test_runtime_file_checks_reject_missing_changed_and_extra_dlls(self):
        with tempfile.TemporaryDirectory(prefix="devicebridge-runtime-files-") as directory:
            base = Path(directory)
            files = {"sshd.exe": b"fixture-server", "sshd-session.exe": b"fixture-session", "libcrypto.dll": b"fixture-library"}
            cases = []
            for kind in ("valid", "missing", "changed", "extra"):
                root = base / kind
                root.mkdir()
                for name, data in files.items():
                    (root / name).write_bytes(data)
                if kind == "missing":
                    (root / "sshd-session.exe").unlink()
                elif kind == "changed":
                    (root / "libcrypto.dll").write_bytes(b"wrong-library")
                elif kind == "extra":
                    (root / "injected.dll").write_bytes(b"unlisted-library")
                cases.append(str(root))
            package = {"Files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}}
            result = self.run_powershell("$package = " + ps_json(package) + "; $paths = " + ps_json(cases) + r"""
function Assert-NotReparsePoint { param($Path) }
$result = @()
foreach ($path in $paths) {
    try { Assert-OpenSSHFiles $path $package; $result += $true }
    catch { $result += $false }
}
ConvertTo-Json -InputObject $result -Compress
""")
        self.assertEqual(result, [True, False, False, False])

    def test_runtime_executables_and_libraries_require_valid_microsoft_signatures(self):
        with tempfile.TemporaryDirectory(prefix="devicebridge-runtime-signature-") as directory:
            root = Path(directory)
            files = {"sshd.exe": b"server", "libcrypto.dll": b"library", "NOTICE.txt": b"notice"}
            for name, data in files.items():
                (root / name).write_bytes(data)
            package = {"Files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}}
            result = self.run_powershell("$package = " + ps_json(package) + "; $directory = " + literal(root) + r"""
function Assert-NotReparsePoint { param($Path) }
function Get-AuthenticodeSignature {
    param($LiteralPath)
    $global:Checked += Split-Path -Path $LiteralPath -Leaf
    $status = if ($global:Mode -eq 'invalid') { 'HashMismatch' } else { 'Valid' }
    $subject = if ($global:Mode -eq 'foreign') { 'CN=Other Publisher, O=Other Publisher' } else { 'CN=Microsoft Corporation, O=Microsoft Corporation, C=US' }
    return [pscustomobject]@{ Status = $status; SignerCertificate = [pscustomobject]@{ Subject = $subject } }
}
$result = @()
foreach ($mode in @('valid', 'invalid', 'foreign')) {
    $global:Mode = $mode
    $global:Checked = @()
    $accepted = $true
    try { Assert-OpenSSHFiles $directory $package -CheckSignatures } catch { $accepted = $false }
    $result += [pscustomobject]@{ accepted = $accepted; checked = @($global:Checked) }
}
ConvertTo-Json -InputObject $result -Depth 4 -Compress
""")
        self.assertTrue(result[0]["accepted"])
        self.assertEqual(set(result[0]["checked"]), {"sshd.exe", "libcrypto.dll"})
        self.assertFalse(result[1]["accepted"])
        self.assertFalse(result[2]["accepted"])

    def test_runtime_acl_requires_protected_admin_ownership_and_read_only_users(self):
        cases = [
            {"owner": "S-1-5-32-544", "protected": True, "sid": "S-1-5-32-545", "rights": "ReadAndExecute"},
            {"owner": "S-1-5-18", "protected": True, "sid": "S-1-5-32-544", "rights": "FullControl"},
            {"owner": "S-1-5-21-1", "protected": True, "sid": "S-1-5-32-545", "rights": "ReadAndExecute"},
            {"owner": "S-1-5-32-544", "protected": False, "sid": "S-1-5-32-545", "rights": "ReadAndExecute"},
            {"owner": "S-1-5-32-544", "protected": True, "sid": "S-1-5-32-545", "rights": "Modify"},
            {"owner": "S-1-5-32-544", "protected": True, "sid": "S-1-1-0", "rights": "FullControl"},
        ]
        result = self.run_powershell("$cases = " + ps_json(cases) + r"""
function Assert-NotReparsePoint { param($Path) }
function Get-Acl {
    param($LiteralPath)
    $identity = [pscustomobject]@{ Sid = $global:Case.sid }
    $identity | Add-Member -MemberType ScriptMethod -Name Translate -Value { param($Type) return [pscustomobject]@{ Value = $this.Sid } }
    $access = [pscustomobject]@{ IdentityReference = $identity; AccessControlType = 'Allow'; FileSystemRights = [Security.AccessControl.FileSystemRights]$global:Case.rights }
    $acl = [pscustomobject]@{ OwnerSid = $global:Case.owner; AreAccessRulesProtected = $global:Case.protected; Access = @($access) }
    $acl | Add-Member -MemberType ScriptMethod -Name GetOwner -Value { param($Type) return [pscustomobject]@{ Value = $this.OwnerSid } }
    return $acl
}
$result = @()
foreach ($case in $cases) {
    $global:Case = $case
    try { Assert-OpenSSHApplicationAcl 'fixture-path'; $result += $true }
    catch { $result += $false }
}
ConvertTo-Json -InputObject $result -Compress
""")
        self.assertEqual(result, [True, True, False, False, False, False])

    def test_runtime_install_failure_cleans_staging_and_successful_retry_reuses_files(self):
        with tempfile.TemporaryDirectory(prefix="devicebridge-runtime-install-") as directory:
            base = Path(directory)
            archive_path = base / "source.zip"
            files = {"sshd.exe": b"fixture-server", "libcrypto.dll": b"fixture-library"}
            with zipfile.ZipFile(archive_path, "w") as archive:
                for name, data in files.items():
                    archive.writestr("OpenSSH-Win64/" + name, data)
            package = {"Version": "test-version", "DownloadUrl": "https://example.test/runtime.zip",
                       "Size": archive_path.stat().st_size,
                       "Sha256": hashlib.sha256(archive_path.read_bytes()).hexdigest(),
                       "Files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}}
            result = self.run_powershell("$global:Package = " + ps_json(package) + "; $global:SourceZip = "
                                        + literal(archive_path) + "; $global:FixtureBase = " + literal(base) + r"""
$script:WdbMarker = 'WindowsDeviceBridge:v1'
function Get-CimInstance { param($ClassName); return [pscustomobject]@{ Architecture = 9 } }
function Get-OpenSSHPackage { return $global:Package }
function Get-StandaloneOpenSSHRoot { param($DeviceId); return (Join-Path (Join-Path $global:FixtureBase $global:Mode) $DeviceId) }
function Assert-NotReparsePoint { param($Path) }
function Assert-OpenSSHApplicationAcl { param($Path) }
function Set-OpenSSHApplicationAcl { param($Path, [switch]$Directory) }
function New-OpenSSHPrivateDirectory { param($Path); $null = New-Item -ItemType Directory -Path $Path }
function Write-Utf8File { param($Path, $Text); [IO.File]::WriteAllText($Path, $Text) }
function Test-MicrosoftOpenSSHSignature { param($Path); return $global:Mode -ne 'signature-failure' }
function Invoke-WebRequest {
    param($Uri, $OutFile, [switch]$UseBasicParsing, $TimeoutSec)
    $global:Downloads++
    if ($global:Mode -eq 'download-failure') { throw 'Mock unavailable download' }
    Copy-Item -LiteralPath $global:SourceZip -Destination $OutFile
    if ($global:Mode -eq 'hash-failure') {
        $data = [IO.File]::ReadAllBytes($OutFile)
        $data[0] = $data[0] -bxor 1
        [IO.File]::WriteAllBytes($OutFile, $data)
    }
}
$result = @()
foreach ($mode in @('download-failure', 'hash-failure', 'signature-failure', 'success')) {
    $global:Mode = $mode
    $global:Downloads = 0
    $config = [pscustomobject]@{ DeviceId = 'windows-test'; AdminAccess = $false }
    $root = Get-StandaloneOpenSSHRoot $config.DeviceId
    $accepted = $true
    try { $null = Install-StandaloneOpenSSH $config } catch { $accepted = $false }
    if ($accepted) { $null = Install-StandaloneOpenSSH $config }
    $result += [pscustomobject]@{
        accepted = $accepted
        downloads = $global:Downloads
        admin = $config.AdminAccess
        staging = @(Get-ChildItem -LiteralPath $root -Directory -Filter '.download-*').Count
        installed = Test-Path -LiteralPath (Join-Path $root 'test-version/OpenSSH-Win64/sshd.exe')
    }
}
ConvertTo-Json -InputObject $result -Compress
""", timeout=45)
        self.assertEqual(result, [
            {"accepted": False, "downloads": 1, "admin": False, "staging": 0, "installed": False},
            {"accepted": False, "downloads": 1, "admin": False, "staging": 0, "installed": False},
            {"accepted": False, "downloads": 1, "admin": False, "staging": 0, "installed": False},
            {"accepted": True, "downloads": 1, "admin": False, "staging": 0, "installed": True},
        ])

    def test_stopping_managed_children_tolerates_a_removed_runtime_without_touching_other_ssh(self):
        common = ROOT / "windows/scripts/Common.ps1"
        result = self.run_powershell("$commonPath = " + literal(common) + r"""
$tokens = $null
$errors = $null
$common = [Management.Automation.Language.Parser]::ParseFile($commonPath, [ref]$tokens, [ref]$errors)
$definition = $common.Find({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Stop-ManagedChildren' }, $true)
. ([ScriptBlock]::Create($definition.Extent.Text))
$script:WdbRoot = Join-Path ([IO.Path]::GetTempPath()) 'bridge-state'
$global:RuntimeRoot = Join-Path ([IO.Path]::GetTempPath()) 'runtime-windows-test'
function Get-ManagedState { return [pscustomobject]@{ DeviceId = 'windows-test'; OpenSSHBackend = 'standalone' } }
function Get-StandaloneOpenSSHRoot { param($DeviceId); return $global:RuntimeRoot }
function Test-Path {
    param($LiteralPath, $PathType)
    if ($LiteralPath -eq (Join-Path $script:WdbRoot 'installed.json')) { return $true }
    if ($LiteralPath -eq $global:RuntimeRoot) { return $global:RuntimeExists }
    throw ('Unexpected filesystem read: ' + $LiteralPath)
}
function Assert-StandaloneOpenSSHOwner {
    param($Root, $DeviceId)
    $global:OwnerChecks++
    if (-not $global:RuntimeExists) { throw 'Ownership checks cannot read a deleted runtime' }
}
function Get-CimInstance {
    param($ClassName)
    return @(
        [pscustomobject]@{ ProcessId = 41; Name = 'ssh.exe'; ExecutablePath = 'system-ssh.exe'; CommandLine = ('ssh -i "' + (Join-Path $script:WdbRoot 'keys\tunnel.key') + '"') },
        [pscustomobject]@{ ProcessId = 42; Name = 'ssh.exe'; ExecutablePath = 'unrelated-ssh.exe'; CommandLine = 'ssh unrelated-server' },
        [pscustomobject]@{ ProcessId = 43; Name = 'sshd-session.exe'; ExecutablePath = ($global:RuntimeRoot + '\version\sshd-session.exe'); CommandLine = 'sshd-session' },
        [pscustomobject]@{ ProcessId = 44; Name = 'sshd-session.exe'; ExecutablePath = ($global:RuntimeRoot + '-another\version\sshd-session.exe'); CommandLine = 'sshd-session' }
    )
}
function Stop-Process {
    [CmdletBinding()] param($Id, [switch]$Force)
    $global:Stopped += $Id
}
$result = @()
foreach ($present in @($false, $true)) {
    $global:RuntimeExists = $present
    $global:OwnerChecks = 0
    $global:Stopped = @()
    $failed = $false
    try { Stop-ManagedChildren } catch { $failed = $true }
    $result += [pscustomobject]@{ failed = $failed; owner_checks = $global:OwnerChecks; stopped = @($global:Stopped) }
}
ConvertTo-Json -InputObject $result -Depth 4 -Compress
""")
        self.assertEqual(result, [
            {"failed": False, "owner_checks": 0, "stopped": [41]},
            {"failed": False, "owner_checks": 1, "stopped": [41, 43]},
        ])

    def test_repair_rejects_changed_authorization_and_relay_pins_as_well_as_private_keys(self):
        with tempfile.TemporaryDirectory(prefix="devicebridge-repair-identity-") as directory:
            root = Path(directory)
            key_names = ["host.key", "tunnel.key", "authorized_keys", "relay_known_hosts"]
            (root / "keys").mkdir()
            hashes = {}
            for name in key_names:
                data = ("fixture identity " + name).encode()
                (root / "keys" / name).write_bytes(data)
                hashes["keys/" + name] = hashlib.sha256(data).hexdigest()
            result = self.run_powershell("$commonPath = " + literal(ROOT / "windows/scripts/Common.ps1")
                                        + "; $script:WdbRoot = " + literal(root) + "; $original = " + ps_json(hashes) + r"""
$tokens = $null; $errors = $null
$common = [Management.Automation.Language.Parser]::ParseFile($commonPath, [ref]$tokens, [ref]$errors)
foreach ($name in @('Assert-RepairKeysMatch', 'Assert-NotReparsePoint')) {
    $definition = $common.Find({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq $name }, $true)
    . ([ScriptBlock]::Create($definition.Extent.Text))
}
$result = @()
foreach ($changed in @('', 'keys/host.key', 'keys/tunnel.key', 'keys/authorized_keys', 'keys/relay_known_hosts')) {
    $files = $original | ConvertTo-Json | ConvertFrom-Json
    if ($changed) { $files.$changed = '0' * 64 }
    try { Assert-RepairKeysMatch ([pscustomobject]@{ Files = $files }); $result += $true }
    catch { $result += $false }
}
ConvertTo-Json -InputObject $result -Compress
""")
        self.assertEqual(result, [True, False, False, False, False])

    def test_failed_repair_restores_files_and_acls_without_rewriting_keys_or_workspaces(self):
        installer = (ROOT / "windows/scripts/Install-Bridge.ps1").read_text()
        copy_start = installer.index("    foreach ($entry in $manifest.Files.PSObject.Properties)",
                                     installer.index("    Set-ProtectedAcl $script:WdbRoot -Directory"))
        copy_end = installer.index("    Copy-Item -LiteralPath (Join-Path $bundleRoot 'manifest.json')", copy_start)
        acl_start = installer.index("    foreach ($relative in @('keys', 'scripts'))", copy_end)
        acl_end = installer.index("    # Existing keys and workspace permissions", acl_start)
        mutate_fragment = installer[copy_start:copy_end] + installer[acl_start:acl_end]
        with tempfile.TemporaryDirectory(prefix="devicebridge-repair-restore-") as directory:
            base = Path(directory)
            installed, incoming, backup = base / "installed", base / "incoming", base / "backup"
            backup.mkdir()
            old_files = {
                "keys/host.key": b"host identity", "keys/tunnel.key": b"tunnel identity",
                "keys/authorized_keys": b"original authorization", "keys/relay_known_hosts": b"original relay pin",
                "scripts/Common.ps1": b"old common", "scripts/Run-Bridge.ps1": b"old runner",
                "device.json": b"old device config", "manifest.json": b"old manifest",
                "installed.json": b"old installed state", "sshd_config": b"old sshd configuration",
                "workspaces/user.txt": b"user workspace data",
            }
            new_files = {name: data for name, data in old_files.items() if name.startswith("keys/")}
            new_files.update({"scripts/Common.ps1": b"new common", "scripts/OpenSSH.ps1": b"new runtime helper",
                              "device.json": b"new device config", "openssh-runtime.json": b"new runtime manifest"})
            for root, contents in ((installed, old_files), (incoming, new_files)):
                for name, data in contents.items():
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
            manifest = {"Files": {name: hashlib.sha256(data).hexdigest() for name, data in new_files.items()}}
            result = self.run_powershell("$commonPath = " + literal(ROOT / "windows/scripts/Common.ps1")
                                        + "; $script:WdbRoot = " + literal(installed) + "; $bundleRoot = " + literal(incoming)
                                        + "; $backupPath = " + literal(backup) + "; $manifest = " + ps_json(manifest)
                                        + "; $mutate = " + literal(mutate_fragment) + r"""
$tokens = $null; $errors = $null
$common = [Management.Automation.Language.Parser]::ParseFile($commonPath, [ref]$tokens, [ref]$errors)
foreach ($definition in $common.FindAll({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] }, $false)) {
    . ([ScriptBlock]::Create($definition.Extent.Text))
}
$global:AclValues = @{}
$global:KeyCopies = 0
$global:KeyAclWrites = 0
$global:RestorationFails = $false
$global:Workspace = Join-Path $script:WdbRoot 'workspaces'
$global:KeyDirectory = Join-Path $script:WdbRoot 'keys'
function Get-Acl {
    param($LiteralPath)
    if ($LiteralPath.StartsWith($global:Workspace + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Repair must not traverse user workspace contents'
    }
    if (-not $global:AclValues.ContainsKey($LiteralPath)) {
        $global:AclValues[$LiteralPath] = [pscustomobject]@{ Token = ('original ACL: ' + $LiteralPath) }
    }
    return $global:AclValues[$LiteralPath]
}
function Set-Acl {
    param($LiteralPath, $AclObject)
    if ($global:RestorationFails -and $LiteralPath -eq $script:WdbRoot) { throw 'Simulated ACL restoration failure' }
    $global:AclValues[$LiteralPath] = $AclObject
}
function Set-ProtectedAcl {
    param($Path, [switch]$Directory)
    if ($Path.StartsWith($global:KeyDirectory, [StringComparison]::OrdinalIgnoreCase)) { $global:KeyAclWrites++ }
    $global:AclValues[$Path] = [pscustomobject]@{ Token = ('changed ACL: ' + $Path) }
}
function Copy-Item {
    [CmdletBinding()] param($LiteralPath, $Destination, [switch]$Force)
    if ($Destination.StartsWith($global:KeyDirectory, [StringComparison]::OrdinalIgnoreCase)) {
        $global:KeyCopies++
        throw 'Repair must preserve existing key files without copying over them'
    }
    Microsoft.PowerShell.Management\Copy-Item -LiteralPath $LiteralPath -Destination $Destination -Force:$Force
}
Assert-RepairKeysMatch $manifest
$snapshot = Save-ManagedRepairSnapshot $backupPath $manifest
$existing = [pscustomobject]@{ DeviceId = 'windows-test' }
Set-ProtectedAcl $script:WdbRoot -Directory
. ([ScriptBlock]::Create($mutate))
[IO.File]::WriteAllText((Join-Path $script:WdbRoot 'installed.json'), 'failed new state')
[IO.File]::WriteAllText((Join-Path $script:WdbRoot 'sshd_config'), 'failed new config')
$global:RestorationFails = $true
$failed = $false
try { Restore-ManagedRepairSnapshot $snapshot } catch { $failed = $true }
$retained = Test-Path -LiteralPath $backupPath
$global:RestorationFails = $false
Restore-ManagedRepairSnapshot $snapshot
$restored = $true
foreach ($entry in $snapshot.Acls) {
    if ($global:AclValues[$entry.Path].Token -cne $entry.Acl.Token) { $restored = $false }
}
[pscustomobject]@{
    failed_restore = $failed; retained_backup = $retained; backup_removed_after_success = (-not (Test-Path -LiteralPath $backupPath))
    acl_restored = $restored; key_copies = $global:KeyCopies; key_acl_writes = $global:KeyAclWrites
    snapshot_contains_key_copies = @($snapshot.Files | Where-Object { $_.Relative -like 'keys/*' }).Count
} | ConvertTo-Json -Compress
""")
            self.assertEqual(result, {"failed_restore": True, "retained_backup": True,
                                      "backup_removed_after_success": True, "acl_restored": True,
                                      "key_copies": 0, "key_acl_writes": 0, "snapshot_contains_key_copies": 0})
            for name, content in old_files.items():
                self.assertEqual((installed / name).read_bytes(), content, name)
            self.assertFalse((installed / "scripts/OpenSSH.ps1").exists())
            self.assertFalse((installed / "openssh-runtime.json").exists())


if __name__ == "__main__":
    unittest.main()
