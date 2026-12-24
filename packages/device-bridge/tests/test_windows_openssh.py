"""Exercise explicit system-OpenSSH installation with Windows APIs mocked."""

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = (os.environ.get("DEVICE_BRIDGE_TEST_PWSH")
              or shutil.which("pwsh") or shutil.which("powershell"))
SERVER = "OpenSSH.Server~~~~0.0.1.0"
CLIENT = "OpenSSH.Client~~~~0.0.1.0"


@unittest.skipUnless(POWERSHELL, "PowerShell is required for mocked Windows OpenSSH installation")
class WindowsOpenSSHTests(unittest.TestCase):
    def run_scenario(self, *, server=True, client=True, fail="", restart="", existing_rule=False, healthy=True):
        source = (ROOT / "windows/scripts/OpenSSH.ps1").read_text()
        start = source.index("function Install-SystemOpenSSH {")
        stop = source.index("\nfunction ", start + 1)
        fragment = source[start:stop] + "\n$null = Install-SystemOpenSSH\n"
        scenario = {"server": server, "client": client, "fail": fail,
                    "restart": restart, "existing_rule": existing_rule, "healthy": healthy}

        def encode(value):
            return base64.b64encode(value.encode()).decode()

        fixture = r'''
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$env:WINDIR = '/fixture/windows'
$scenario = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__SCENARIO__')) | ConvertFrom-Json
$global:Binaries = @{
    'sshd.exe' = [bool]$scenario.server
    'sftp-server.exe' = [bool]$scenario.server
    'ssh.exe' = [bool]$scenario.client
    'ssh-keygen.exe' = [bool]$scenario.client
}
$global:Capabilities = @()
$global:FirewallPresent = [bool]$scenario.existing_rule
$global:FirewallReads = 0
$global:DisabledRules = @()
function Test-Path {
    [CmdletBinding()] param([string]$LiteralPath)
    $binary = Microsoft.PowerShell.Management\Split-Path -Path $LiteralPath -Leaf
    if (-not $global:Binaries.ContainsKey($binary)) { throw ('Unexpected filesystem access: ' + $binary) }
    return $global:Binaries[$binary]
}
function Write-Host { param([Parameter(ValueFromRemainingArguments = $true)]$Object) }
function Test-SystemOpenSSH { param([string]$Directory); return [bool]$scenario.healthy }
function Get-NetFirewallRule {
    [CmdletBinding()] param([string]$Name)
    if ($Name -ne 'OpenSSH-Server-In-TCP') { throw 'Unexpected firewall rule' }
    $global:FirewallReads++
    if ($global:FirewallPresent) { [pscustomobject]@{ Name = $Name } }
}
function Disable-NetFirewallRule {
    [CmdletBinding()] param([Parameter(ValueFromPipeline = $true)]$InputObject)
    process {
        if ($null -ne $InputObject) { $global:DisabledRules += $InputObject.Name }
    }
}
function Add-WindowsCapability {
    [CmdletBinding()] param([switch]$Online, [string]$Name)
    if (-not $Online) { throw 'OpenSSH must be installed online' }
    if ($Name -notin @('OpenSSH.Server~~~~0.0.1.0', 'OpenSSH.Client~~~~0.0.1.0')) {
        throw ('Unexpected Windows capability: ' + $Name)
    }
    $global:Capabilities += $Name
    # Model Windows creating an inbound rule even if installation subsequently fails.
    if ($Name -eq 'OpenSSH.Server~~~~0.0.1.0') { $global:FirewallPresent = $true }
    if ($scenario.fail -eq $Name) { throw 'Fixture Windows Update installation failed' }
    if ($Name -eq 'OpenSSH.Server~~~~0.0.1.0') {
        $global:Binaries['sshd.exe'] = $true
        $global:Binaries['sftp-server.exe'] = $true
    } else {
        $global:Binaries['ssh.exe'] = $true
        $global:Binaries['ssh-keygen.exe'] = $true
    }
    return [pscustomobject]@{ RestartNeeded = ($scenario.restart -eq $Name) }
}
$failed = $false
$reachedAccount = $false
$message = ''
try {
    & ([ScriptBlock]::Create([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__FRAGMENT__'))))
    $reachedAccount = $true
} catch {
    $failed = $true
    $message = $_.Exception.Message
}
[ordered]@{
    capabilities = @($global:Capabilities)
    failed = $failed
    reached_account = $reachedAccount
    message = $message
    disabled_rules = @($global:DisabledRules)
    firewall_reads = $global:FirewallReads
} | ConvertTo-Json -Compress
'''.replace("__SCENARIO__", encode(json.dumps(scenario))).replace("__FRAGMENT__", encode(fragment))
        with tempfile.TemporaryDirectory(prefix="devicebridge-system-openssh-") as directory:
            path = Path(directory) / "fixture.ps1"
            path.write_text(fixture, encoding="utf-8-sig")
            result = subprocess.run(
                [POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(path)],
                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_existing_server_and_client_skip_optional_feature_installation(self):
        result = self.run_scenario()
        self.assertEqual(result["capabilities"], [])
        self.assertFalse(result["failed"], result["message"])
        self.assertTrue(result["reached_account"])
        self.assertEqual(result["firewall_reads"], 0)
        self.assertEqual(result["disabled_rules"], [])

    def test_missing_client_is_installed_without_reinstalling_server(self):
        result = self.run_scenario(client=False)
        self.assertEqual(result["capabilities"], [CLIENT])
        self.assertFalse(result["failed"], result["message"])
        self.assertTrue(result["reached_account"])
        self.assertEqual(result["firewall_reads"], 0)

    def test_both_missing_capabilities_are_installed_before_account_creation(self):
        result = self.run_scenario(server=False, client=False)
        self.assertEqual(result["capabilities"], [SERVER, CLIENT])
        self.assertFalse(result["failed"], result["message"])
        self.assertTrue(result["reached_account"])
        self.assertEqual(result["disabled_rules"], ["OpenSSH-Server-In-TCP"])

    def test_missing_server_does_not_reinstall_existing_client(self):
        result = self.run_scenario(server=False)
        self.assertEqual(result["capabilities"], [SERVER])
        self.assertFalse(result["failed"], result["message"])
        self.assertTrue(result["reached_account"])

    def test_installation_failure_stops_before_account_creation(self):
        for capability in (SERVER, CLIENT):
            with self.subTest(capability=capability):
                result = self.run_scenario(
                    server=(capability != SERVER), client=False, fail=capability)
                self.assertEqual(result["capabilities"], [capability])
                self.assertTrue(result["failed"])
                self.assertFalse(result["reached_account"])
                self.assertIn("installation failed", result["message"])

    def test_requested_restart_stops_before_account_creation_with_retry_instructions(self):
        for capability in (SERVER, CLIENT):
            with self.subTest(capability=capability):
                result = self.run_scenario(
                    server=(capability != SERVER), client=False, restart=capability)
                self.assertEqual(result["capabilities"], [capability])
                self.assertTrue(result["failed"])
                self.assertFalse(result["reached_account"])
                self.assertIn("restart", result["message"].lower())
                self.assertIn("again", result["message"].lower())

    def test_only_new_server_firewall_rule_is_disabled_on_failure_or_restart(self):
        for key in ("fail", "restart"):
            with self.subTest(condition=key):
                result = self.run_scenario(server=False, client=False, **{key: SERVER})
                self.assertTrue(result["failed"])
                self.assertEqual(result["disabled_rules"], ["OpenSSH-Server-In-TCP"])
                self.assertFalse(result["reached_account"])

    def test_existing_server_firewall_rule_is_preserved(self):
        result = self.run_scenario(server=False, existing_rule=True)
        self.assertFalse(result["failed"], result["message"])
        self.assertEqual(result["capabilities"], [SERVER])
        self.assertEqual(result["disabled_rules"], [])
        self.assertEqual(result["firewall_reads"], 1)

    def test_system_mode_rejects_inconsistent_components_without_downloading_preview(self):
        result = self.run_scenario(healthy=False)
        self.assertTrue(result["failed"])
        self.assertFalse(result["reached_account"])
        self.assertEqual(result["capabilities"], [])
        self.assertIn("mismatched", result["message"])


if __name__ == "__main__":
    unittest.main()
