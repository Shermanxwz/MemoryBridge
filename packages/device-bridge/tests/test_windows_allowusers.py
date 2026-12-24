"""Keep AllowUsers tied to the same local account across Windows SSH versions."""

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
COMMON = ROOT / "windows/scripts/Common.ps1"
INSTALLER = ROOT / "windows/scripts/Install-Bridge.ps1"
POWERSHELL = (os.environ.get("DEVICE_BRIDGE_TEST_PWSH")
              or shutil.which("powershell") or shutil.which("pwsh"))
SSHD = shutil.which("sshd") or ("/usr/sbin/sshd" if Path("/usr/sbin/sshd").is_file() else None)


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def ps_json(value):
    encoded = base64.b64encode(json.dumps(value).encode()).decode()
    return "([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String(" + literal(encoded) + ")) | ConvertFrom-Json)"


@unittest.skipUnless(POWERSHELL, "PowerShell is required for Windows AllowUsers checks")
class WindowsAllowUsersTests(unittest.TestCase):
    def run_powershell(self, body):
        # Load only actual helper definitions, not module initialization. SID
        # translation is represented by a read-only fixture; no account is made.
        prelude = r"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$tokens = $null; $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile(__COMMON__, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw ($errors | Out-String) }
foreach ($definition in $ast.FindAll({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] }, $false)) {
    . ([ScriptBlock]::Create($definition.Extent.Text))
}
function New-FixtureAccount {
    param([string]$Name, [string]$Canonical, [bool]$Fail = $false, [string]$SidValue = 'fixture-sid')
    $sid = [pscustomobject]@{ Value = $SidValue; Canonical = $Canonical; Fail = $Fail }
    $sid | Add-Member -MemberType ScriptMethod -Name Translate -Value {
        param($Type)
        if ($this.Fail) { throw 'SID resolution fixture failure' }
        return [pscustomobject]@{ Value = $this.Canonical }
    }
    return [pscustomobject]@{ Name = $Name; SID = $sid }
}
$global:LocalSam = @{}
$global:LookupCalls = @()
function Get-LocalUser {
    [CmdletBinding()] param($SID)
    $global:LookupCalls += $SID.Value
    if (-not $global:LocalSam.ContainsKey($SID.Value)) { throw 'Local SAM fixture account not found' }
    return $global:LocalSam[$SID.Value]
}
function New-LocalUser { throw 'Unexpected account creation' }
function Set-LocalUser { throw 'Unexpected account mutation' }
function Start-Service { throw 'Unexpected service mutation' }
function Set-Acl { throw 'Unexpected ACL mutation' }
""".replace("__COMMON__", literal(COMMON))
        with tempfile.TemporaryDirectory(prefix="devicebridge-allowusers-") as directory:
            script = Path(directory) / "fixture.ps1"
            script.write_text(prelude + "\n" + body, encoding="utf-8-sig")
            result = subprocess.run([POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(script)],
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_bare_and_sid_resolved_local_name_are_both_exactly_allowed(self):
        result = self.run_powershell(r"""
$user = 'wdb0123456789'
$machine = [Environment]::MachineName
$env:COMPUTERNAME = 'untrusted-environment-name'
$account = New-FixtureAccount $user.ToUpperInvariant() ($machine.ToUpperInvariant() + '\' + $user.ToUpperInvariant())
$global:LocalSam[$account.SID.Value] = $account
$allowed = Get-BridgeAllowedUsers -Account $account -WindowsUser $user
@{ machine = $machine; allowed = $allowed; accountName = $account.Name; lookupCalls = @($global:LookupCalls) } | ConvertTo-Json -Compress
""")
        self.assertEqual(result["allowed"].split(), ["wdb0123456789", result["machine"].lower() + "\\wdb0123456789"])
        self.assertNotIn("untrusted-environment-name", result["allowed"])
        self.assertNotIn("*", result["allowed"])
        self.assertNotIn("?", result["allowed"])
        self.assertEqual(result["accountName"], "WDB0123456789")
        self.assertEqual(result["lookupCalls"], ["fixture-sid"])

    def test_local_sam_alias_can_differ_from_machine_name_and_overrides_input_name(self):
        result = self.run_powershell(r"""
$user = 'wdb0123456789'
$alias = 'old-cloud-sam'
if ($alias -ieq [Environment]::MachineName) { $alias += '-alias' }
$env:COMPUTERNAME = 'untrusted-environment-name'
$account = New-FixtureAccount $user ('untrusted-input-domain\' + $user)
$localAccount = New-FixtureAccount $user ($alias.ToUpperInvariant() + '\' + $user.ToUpperInvariant())
$global:LocalSam[$account.SID.Value] = $localAccount
$allowed = Get-BridgeAllowedUsers -Account $account -WindowsUser $user
@{ alias = $alias; machine = [Environment]::MachineName; allowed = $allowed; lookupCalls = @($global:LookupCalls) } | ConvertTo-Json -Compress
""")
        self.assertNotEqual(result["alias"].lower(), result["machine"].lower())
        self.assertEqual(result["allowed"].split(), ["wdb0123456789", result["alias"] + "\\wdb0123456789"])
        self.assertEqual(result["lookupCalls"], ["fixture-sid"])
        self.assertNotIn("untrusted", result["allowed"])

    def test_nonlocal_or_mismatched_sam_accounts_are_rejected(self):
        result = self.run_powershell(r"""
$user = 'wdb0123456789'
$canonical = [Environment]::MachineName + '\' + $user
$results = @()
foreach ($mode in @('missing', 'null', 'wrong-sid', 'wrong-name')) {
    $global:LocalSam = @{}
    $account = New-FixtureAccount $user $canonical
    switch ($mode) {
        'null' { $global:LocalSam[$account.SID.Value] = $null }
        'wrong-sid' { $global:LocalSam[$account.SID.Value] = New-FixtureAccount $user $canonical $false 'another-sid' }
        'wrong-name' { $global:LocalSam[$account.SID.Value] = New-FixtureAccount 'wdb9876543210' $canonical }
    }
    $accepted = $true
    try { $null = Get-BridgeAllowedUsers -Account $account -WindowsUser $user } catch { $accepted = $false }
    $results += [pscustomobject]@{ mode = $mode; accepted = $accepted }
}
ConvertTo-Json -InputObject $results -Compress
""")
        self.assertEqual(result, [{"mode": mode, "accepted": False}
                                  for mode in ("missing", "null", "wrong-sid", "wrong-name")])

    def test_wrong_principals_and_config_injection_are_rejected(self):
        cases = [
            {"account": "wdb9876543210", "canonical": "@LOCAL@\\wdb0123456789", "requested": "wdb0123456789"},
            {"account": "wdb0123456789", "canonical": "@LOCAL@\\wdb9876543210", "requested": "wdb0123456789"},
            {"account": "wdb0123456789", "canonical": "@LOCAL@\\wdb0123456789-extra", "requested": "wdb0123456789"},
            {"account": "wdb0123456789", "canonical": "@LOCAL@\\wdb0123456789\\extra", "requested": "wdb0123456789"},
            {"account": "wdb0123456789", "canonical": "wdb0123456789", "requested": "wdb0123456789"},
            {"account": "wdb0123456789", "canonical": "*\\wdb0123456789", "requested": "wdb0123456789"},
            {"account": "wdb0123456789", "canonical": "@LOCAL@\\*", "requested": "wdb0123456789"},
            {"account": "wdb0123456789", "canonical": "@LOCAL@\\wdb0123456789\nAllowUsers *", "requested": "wdb0123456789"},
            {"account": "wdb0123456789", "canonical": "@LOCAL@\\wdb0123456789\n", "requested": "wdb0123456789"},
        ]
        for domain in ("cloud*", "cloud?", "cloud@host", "cloud,other", "cloud name", "cloud\nAllowUsers *", "cloud#comment", 'cloud"quote'):
            cases.append({"account": "wdb0123456789", "canonical": domain + "\\wdb0123456789", "requested": "wdb0123456789"})
        for name in ("wdb*", "wdb0123456789 other-user", "wdb0123456789\nAllowUsers *", "wdb0123456789@host", "wdb0123456789\n"):
            cases.append({"account": name, "canonical": "@LOCAL@\\" + name, "requested": name})
        result = self.run_powershell("$cases=" + ps_json(cases) + r"""
$results = @()
foreach ($case in $cases) {
    $canonical = $case.canonical.Replace('@LOCAL@', [Environment]::MachineName)
    $account = New-FixtureAccount $case.account $canonical
    $global:LocalSam[$account.SID.Value] = $account
    try { $null = Get-BridgeAllowedUsers -Account $account -WindowsUser $case.requested; $results += $false }
    catch { $results += $true }
}
ConvertTo-Json -InputObject $results -Compress
""")
        self.assertEqual(result, [True] * len(cases))

    def test_unresolvable_sid_fails_without_falling_back_to_environment(self):
        result = self.run_powershell(r"""
$env:COMPUTERNAME = [Environment]::MachineName
$account = New-FixtureAccount 'wdb0123456789' ([Environment]::MachineName + '\wdb0123456789') $true
$global:LocalSam[$account.SID.Value] = $account
$rejected = $false
try { $null = Get-BridgeAllowedUsers -Account $account -WindowsUser 'wdb0123456789' }
catch { $rejected = $true }
$rejected | ConvertTo-Json -Compress
""")
        self.assertTrue(result)

    def installer_configuration(self):
        source = INSTALLER.read_text()
        fragment = source[source.index("    $rootSlash ="):source.index("    $serverPath =")]
        return self.run_powershell("$fragment=" + literal(fragment) + r"""
$script:WdbRoot = 'C:\ProgramData\WindowsDeviceBridge'
$sshDirectory = [IO.Path]::GetTempPath()
$config = [pscustomobject]@{ WindowsUser = 'wdb0123456789'; LocalPort = 22122 }
$account = New-FixtureAccount $config.WindowsUser ([Environment]::MachineName + '\' + $config.WindowsUser)
$global:LocalSam[$account.SID.Value] = $account
. ([ScriptBlock]::Create($fragment))
@{ machine = [Environment]::MachineName; config = $serverConfig } | ConvertTo-Json -Compress
""")

    def test_installer_emits_both_names_and_retains_publickey_only_configuration(self):
        result = self.installer_configuration()
        lines = result["config"].splitlines()
        allow = [line for line in lines if line.startswith("AllowUsers ")]
        self.assertEqual(allow, ["AllowUsers wdb0123456789 " + result["machine"].lower() + "\\wdb0123456789"])
        for setting in ("ListenAddress 127.0.0.1", "PasswordAuthentication no", "PubkeyAuthentication yes", "StrictModes yes"):
            self.assertIn(setting, lines)

    @unittest.skipUnless(sys.platform.startswith("linux") and SSHD and shutil.which("ssh-keygen") and Path("/run/sshd").is_dir(),
                         "Linux sshd parser fixture dependencies are unavailable")
    def test_openssh_config_parser_preserves_machine_separator(self):
        # This exercises OpenSSH's shared configuration tokenization only.
        # Windows account/SID matching requires separate real Windows checks.
        result = self.installer_configuration()
        allow = next(line for line in result["config"].splitlines() if line.startswith("AllowUsers "))
        with tempfile.TemporaryDirectory(prefix="devicebridge-sshd-allowusers-") as directory:
            root = Path(directory)
            key = root / "host.key"
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True, capture_output=True)
            config = root / "sshd_config"
            config.write_text('HostKey "' + str(key) + '"\nUsePAM no\n' + allow + "\n")
            parsed = subprocess.run([SSHD, "-T", "-f", str(config)], capture_output=True, text=True, timeout=15)
        self.assertEqual(parsed.returncode, 0, parsed.stderr)
        names = [line.split(" ", 1)[1] for line in parsed.stdout.splitlines() if line.startswith("allowusers ")]
        self.assertEqual(names, ["wdb0123456789", result["machine"].lower() + "\\wdb0123456789"])


if __name__ == "__main__":
    unittest.main()
