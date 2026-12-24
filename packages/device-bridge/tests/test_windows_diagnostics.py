"""Read live log tails safely without changing Windows services or accounts."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "windows/scripts/Diagnose-Bridge.ps1"
POWERSHELL = (os.environ.get("DEVICE_BRIDGE_TEST_PWSH")
              or shutil.which("powershell") or shutil.which("pwsh"))


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


@unittest.skipUnless(POWERSHELL, "PowerShell is required for log-sharing diagnostics checks")
class WindowsDiagnosticsTests(unittest.TestCase):
    def run_powershell(self, body):
        prelude = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
Set-StrictMode -Version Latest
$tokens = $null; $errors = $null
$ast = [Management.Automation.Language.Parser]::ParseFile(__SOURCE__, [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw ($errors | Out-String) }
foreach ($definition in $ast.FindAll({ param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] }, $false)) {
    . ([ScriptBlock]::Create($definition.Extent.Text))
}
function Assert-NotReparsePoint { param($Path) }
function Stop-ScheduledTask { throw 'Unexpected task mutation' }
function Start-ScheduledTask { throw 'Unexpected task mutation' }
function Stop-Process { throw 'Unexpected process mutation' }
function Set-Acl { throw 'Unexpected ACL mutation' }
""".replace("__SOURCE__", literal(SOURCE))
        with tempfile.TemporaryDirectory(prefix="devicebridge-diagnostics-script-") as directory:
            script = Path(directory) / "fixture.ps1"
            script.write_text(prelude + "\n" + body, encoding="utf-8-sig")
            result = subprocess.run([POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(script)],
                                    capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_reads_last_lines_while_writer_is_open_and_releases_its_handle(self):
        with tempfile.TemporaryDirectory(prefix="devicebridge-shared-log-") as directory:
            path = Path(directory) / "sshd.log"
            path.write_bytes(("\r\n".join("entry-" + str(n) for n in range(35)) + "\r\n").encode())
            result = self.run_powershell("$path=" + literal(path) + r"""
$share = [IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete
$writer = [IO.File]::Open($path, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, $share)
try { $tail = @(Get-BridgeDiagnosticLogTail $path) } finally { $writer.Dispose() }
$exclusive = [IO.File]::Open($path, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
$exclusive.Dispose()
@{ tail = $tail; handleReleased = $true } | ConvertTo-Json -Compress
""")
            self.assertEqual(result, {"tail": ["entry-" + str(n) for n in range(20, 35)], "handleReleased": True})

    def test_bounds_large_files_and_handles_empty_or_incomplete_lines(self):
        with tempfile.TemporaryDirectory(prefix="devicebridge-bounded-log-") as directory:
            root = Path(directory)
            (root / "large.log").write_bytes(b"old-secret-prefix\n" + b"x" * (1024 * 1024)
                                             + b"\n" + b"\n".join(str(n).encode() for n in range(30)))
            (root / "empty.log").write_bytes(b"")
            (root / "long-line.log").write_bytes(b"x" * (1024 * 1024))
            (root / "unicode.log").write_text("\n".join("测试-" + str(n) for n in range(20)), encoding="utf-8")
            result = self.run_powershell("$root=" + literal(root) + r"""
$result = @{}
foreach ($name in @('large.log', 'empty.log', 'long-line.log', 'unicode.log')) {
    $result[$name] = @(Get-BridgeDiagnosticLogTail (Join-Path $root $name))
}
$result | ConvertTo-Json -Compress
""")
            self.assertEqual(result["large.log"], [str(n) for n in range(15, 30)])
            self.assertEqual(result["empty.log"], [])
            self.assertEqual(result["long-line.log"], [])
            self.assertEqual(result["unicode.log"], ["测试-" + str(n) for n in range(5, 20)])

    def test_one_locked_log_does_not_hide_other_logs_or_expose_exception_details(self):
        with tempfile.TemporaryDirectory(prefix="devicebridge-log-failure-") as directory:
            root = Path(directory)
            logs = root / "logs"
            logs.mkdir()
            for name in ("sshd.log", "tunnel.log", "bridge.log"):
                (logs / name).write_text("fixture\n")
            result = self.run_powershell("$script:WdbRoot=" + literal(root) + r"""
$global:Headers = @(); $global:Warnings = @(); $global:ReadOrder = @()
function Write-Host { param($Message); $global:Headers += $Message }
function Write-Warning { param($Message); $global:Warnings += $Message }
function Get-BridgeDiagnosticLogTail {
    param($Path)
    $name = [IO.Path]::GetFileName($Path)
    $global:ReadOrder += $name
    if ($name -eq 'tunnel.log') { throw 'locked https://private.example/SECRET/private-key-data' }
    return ($name + ' contents')
}
$lines = @(Write-BridgeDiagnosticLogs)
@{ lines = $lines; warnings = $global:Warnings; order = $global:ReadOrder; headers = $global:Headers } | ConvertTo-Json -Compress
""")
            self.assertEqual(result["order"], ["sshd.log", "tunnel.log", "bridge.log"])
            self.assertEqual(result["lines"], ["sshd.log contents", "bridge.log contents"])
            self.assertEqual(len(result["warnings"]), 1)
            self.assertIn("tunnel.log could not be read", result["warnings"][0])
            self.assertIn("Continuing with the remaining logs", result["warnings"][0])
            self.assertNotIn("SECRET", json.dumps(result))
            self.assertNotIn("private.example", json.dumps(result))
            self.assertEqual(len(result["headers"]), 3)

    def test_unexpected_urls_and_key_material_are_redacted(self):
        with tempfile.TemporaryDirectory(prefix="devicebridge-private-log-") as directory:
            root = Path(directory)
            (root / "logs").mkdir()
            (root / "logs/sshd.log").write_text(
                "authentication failed\nhttps://example.test/PRIVATE-TOKEN/register\n"
                "-----BEGIN " + "OPENSSH PRIVATE KEY-----\n" + "A" * 64
                + "\n-----END OPENSSH PRIVATE KEY-----\nnormal log line\n")
            result = self.run_powershell("$script:WdbRoot=" + literal(root) + r"""
function Write-Host { param($Message) }
@(Write-BridgeDiagnosticLogs) | ConvertTo-Json -Compress
""")
            self.assertEqual(result, ["authentication failed", "[URL redacted]", "[key data redacted]",
                                      "[key data redacted]", "[key data redacted]", "normal log line"])

    def test_invalid_base_configuration_still_fails_diagnosis(self):
        with tempfile.TemporaryDirectory(prefix="devicebridge-invalid-diagnosis-") as directory:
            root = Path(directory)
            shutil.copy2(SOURCE, root / SOURCE.name)
            (root / "Common.ps1").write_text("""
$ErrorActionPreference = 'Stop'
function Invoke-ElevatedSelf { param($Path) }
function Assert-Administrator { }
function Get-ManagedState { throw 'Invalid managed state fixture' }
""", encoding="utf-8-sig")
            result = subprocess.run([POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(root / SOURCE.name)],
                                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
            self.assertEqual(result.returncode, 1)
            self.assertIn("Invalid managed state fixture", " ".join((result.stdout + result.stderr).split()))


if __name__ == "__main__":
    unittest.main()
