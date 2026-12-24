"""Run account ownership paths with Windows' real description length constraint."""

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "windows/scripts"
POWERSHELL = (os.environ.get("DEVICE_BRIDGE_TEST_PWSH")
              or shutil.which("powershell") or shutil.which("pwsh"))


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def ps_json(value):
    value = base64.b64encode(json.dumps(value).encode()).decode()
    return "([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String(" + literal(value) + ")) | ConvertFrom-Json)"


@unittest.skipUnless(POWERSHELL, "PowerShell is required for Windows account ownership checks")
class WindowsAccountDescriptionTests(unittest.TestCase):
    def run_fragment(self, fragment, cases, body):
        # Only load common function definitions. No platform initialization,
        # local account, task, process or filesystem mutation runs on the host.
        prelude = r"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$tokens = $null; $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile(__COMMON__, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw ($errors | Out-String) }
foreach ($definition in $ast.FindAll({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] }, $false)) {
    . ([ScriptBlock]::Create($definition.Extent.Text))
}
$script:WdbMarker = 'WindowsDeviceBridge:v1'
function Get-LocalUser { [CmdletBinding()] param($Name); return $global:FixtureAccount }
function New-LocalUser {
    [CmdletBinding()] param($Name, $Password, [switch]$AccountNeverExpires,
        [switch]$PasswordNeverExpires, [switch]$UserMayNotChangePassword,
        [ValidateLength(0,48)][string]$Description)
    $global:Created++
    return [pscustomobject]@{ Name = $Name; Description = $Description; SID = [pscustomobject]@{ Value = 'owned-sid' } }
}
function Add-ManagedGroupMember { param($GroupSid, $Account); $global:Groups += $GroupSid }
function Remove-LocalUser { param($Name); $global:Removed += $Name }
function Get-CimInstance { param($ClassName); return @() }
function Stop-Process { throw 'Unexpected real process operation' }
function Write-Warning { param($Message) }
""".replace("__COMMON__", literal(SCRIPTS / "Common.ps1"))
        script = (prelude + "\n$fragment = " + literal(fragment) + "; $cases = " + ps_json(cases)
                  + "; $results = @();\n" + body + "\nConvertTo-Json -InputObject $results -Depth 5 -Compress\n")
        with tempfile.TemporaryDirectory(prefix="devicebridge-account-description-") as directory:
            path = Path(directory) / "fixture.ps1"
            path.write_text(script, encoding="utf-8-sig")
            result = subprocess.run([POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(path)],
                                    capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def install_fragment(self):
        source = (SCRIPTS / "Install-Bridge.ps1").read_text()
        start = source.index("    $account = Get-LocalUser")
        return source[start:source.index("    New-Item -ItemType Directory", start)]

    def test_new_accounts_accept_long_device_ids_with_windows_description_limit(self):
        # Same length and hostname layout as the reported failure, without
        # publishing the real machine identity. Also cover the maximum valid ID.
        device_ids = ["windows-sample-workstation", "w" + "x" * 31]
        result = self.run_fragment(self.install_fragment(), device_ids, r"""
foreach ($deviceId in $cases) {
    $config = [pscustomobject]@{ DeviceId = $deviceId; WindowsUser = 'wdb0123456789'; AdminAccess = $false }
    $existing = $null; $global:FixtureAccount = $null; $global:Created = 0; $global:Groups = @()
    $createdAccount = $false; $message = ''
    try { . ([ScriptBlock]::Create($fragment)) } catch { $message = $_.Exception.Message }
    $results += [pscustomobject]@{ error = $message; created = $global:Created; owned = $createdAccount
        description = $(if ($account) { $account.Description } else { '' }); groups = @($global:Groups) }
}
""")
        for device_id, actual in zip(device_ids, result):
            self.assertEqual(actual["error"], "")
            self.assertEqual(actual["created"], 1)
            self.assertTrue(actual["owned"])
            self.assertEqual(actual["description"], "DeviceBridge:v1:" + device_id)
            self.assertLessEqual(len(actual["description"]), 48)
            self.assertEqual(actual["groups"], ["S-1-5-32-545"])

    def test_repair_accepts_both_exact_markers_and_rejects_other_accounts(self):
        cases = [
            {"description": "DeviceBridge:v1:windows-test", "existing": True, "accepted": True},
            {"description": "WindowsDeviceBridge:v1:windows-test", "existing": True, "accepted": True},
            {"description": "DeviceBridge:v1:windows-other", "existing": True, "accepted": False},
            {"description": "DeviceBridge:v1:windows-test-extra", "existing": True, "accepted": False},
            {"description": "devicebridge:v1:windows-test", "existing": True, "accepted": False},
            {"description": "DeviceBridge:v1:windows-test", "existing": False, "accepted": False},
        ]
        result = self.run_fragment(self.install_fragment(), cases, r"""
foreach ($case in $cases) {
    $config = [pscustomobject]@{ DeviceId = 'windows-test'; WindowsUser = 'wdb0123456789'; AdminAccess = $false }
    $existing = if ($case.existing) { [pscustomobject]@{ DeviceId = 'windows-test' } } else { $null }
    $global:FixtureAccount = [pscustomobject]@{ Name = $config.WindowsUser; Description = $case.description }
    $global:Created = 0; $global:Groups = @(); $createdAccount = $false; $accepted = $true
    try { . ([ScriptBlock]::Create($fragment)) } catch { $accepted = $false }
    $results += [pscustomobject]@{ accepted = $accepted; created = $global:Created; description = $global:FixtureAccount.Description }
}
""")
        for case, actual in zip(cases, result):
            self.assertEqual(actual, {"accepted": case["accepted"], "created": 0, "description": case["description"]})

    def test_uninstall_requires_exact_description_and_recorded_sid(self):
        source = (SCRIPTS / "Uninstall-Bridge.ps1").read_text()
        start = source.index("    $account = Get-LocalUser")
        fragment = source[start:source.index("    Remove-StandaloneOpenSSH", start)]
        cases = [
            {"description": "DeviceBridge:v1:windows-test", "sid": "owned-sid", "accepted": True},
            {"description": "WindowsDeviceBridge:v1:windows-test", "sid": "owned-sid", "accepted": True},
            {"description": "DeviceBridge:v1:windows-other", "sid": "owned-sid", "accepted": False},
            {"description": "WindowsDeviceBridge:v1:windows-test-extra", "sid": "owned-sid", "accepted": False},
            {"description": "DeviceBridge:v1:windows-test", "sid": "replaced-sid", "accepted": False},
        ]
        result = self.run_fragment(fragment, cases, r"""
foreach ($case in $cases) {
    $state = [pscustomobject]@{ DeviceId = 'windows-test'; WindowsUser = 'wdb0123456789'; AccountSid = 'owned-sid' }
    $global:FixtureAccount = [pscustomobject]@{ Name = $state.WindowsUser; Description = $case.description; SID = [pscustomobject]@{ Value = $case.sid } }
    $global:Removed = @(); $accepted = $true
    try { . ([ScriptBlock]::Create($fragment)) } catch { $accepted = $false }
    $results += [pscustomobject]@{ accepted = $accepted; removed = @($global:Removed) }
}
""")
        for case, actual in zip(cases, result):
            self.assertEqual(actual, {"accepted": case["accepted"], "removed": ["wdb0123456789"] if case["accepted"] else []})

    def test_failed_install_cleanup_preserves_replaced_or_unowned_accounts(self):
        source = (SCRIPTS / "Install-Bridge.ps1").read_text()
        start = source.index("    if ($createdAccount -and -not $stateSaved)")
        fragment = source[start:source.index("    if ($createdRoot -and -not $stateSaved)", start)]
        cases = [
            {"description": "DeviceBridge:v1:windows-test", "sid": "owned-sid", "created": True, "saved": False, "removed": True},
            {"description": "WindowsDeviceBridge:v1:windows-test", "sid": "owned-sid", "created": True, "saved": False, "removed": True},
            {"description": "DeviceBridge:v1:windows-other", "sid": "owned-sid", "created": True, "saved": False, "removed": False},
            {"description": "DeviceBridge:v1:windows-test", "sid": "replaced-sid", "created": True, "saved": False, "removed": False},
            {"description": "DeviceBridge:v1:windows-test", "sid": "owned-sid", "created": False, "saved": False, "removed": False},
            {"description": "DeviceBridge:v1:windows-test", "sid": "owned-sid", "created": True, "saved": True, "removed": False},
        ]
        result = self.run_fragment(fragment, cases, r"""
foreach ($case in $cases) {
    $config = [pscustomobject]@{ DeviceId = 'windows-test'; WindowsUser = 'wdb0123456789' }
    $account = [pscustomobject]@{ SID = [pscustomobject]@{ Value = 'owned-sid' } }
    $global:FixtureAccount = [pscustomobject]@{ Name = $config.WindowsUser; Description = $case.description; SID = [pscustomobject]@{ Value = $case.sid } }
    $createdAccount = $case.created; $stateSaved = $case.saved; $global:Removed = @()
    . ([ScriptBlock]::Create($fragment))
    $results += ,@($global:Removed)
}
""")
        self.assertEqual(result, [["wdb0123456789"] if case["removed"] else [] for case in cases])


if __name__ == "__main__":
    unittest.main()
