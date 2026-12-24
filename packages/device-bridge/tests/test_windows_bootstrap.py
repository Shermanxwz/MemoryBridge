"""Windows launcher contracts and real PowerShell execution with OS operations mocked."""
import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
import zipfile

import windows_bootstrap

ROOT = Path(__file__).resolve().parents[1]
LOCAL_PWSH = ROOT.parent / ".tools" / "pwsh" / "pwsh"
POWERSHELL = os.environ.get("DEVICE_BRIDGE_TEST_PWSH") or shutil.which("powershell") or shutil.which("pwsh") or (
    str(LOCAL_PWSH) if LOCAL_PWSH.is_file() else None)
CONFIG = {"public_url": "https://bridge.example.test/device-bridge", "token": "a" * 43, "admin": True}


def ps_literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def decode_command(command):
    return base64.b64decode(command.split()[-1]).decode("utf-16le")


def downloader_source():
    outer = windows_bootstrap.windows_launcher_script("https://bridge.example.test/install.ps1")
    match = re.search(r"\$s='((?:[^']|'')*)';\$b=", outer)
    if not match:
        raise AssertionError("Launcher has no literal elevated downloader")
    return match.group(1).replace("''", "'")


class WindowsCommandTests(unittest.TestCase):
    def test_command_uses_native_windows_powershell_and_fits_cmd(self):
        command = windows_bootstrap.windows_command(
            "https://bridge.example/device-bridge/" + "x" * 43 + "/install.ps1")
        self.assertTrue(command.startswith("powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -EncodedCommand "))
        self.assertLessEqual(len(command), 8000)
        decoded = decode_command(command)
        self.assertIn("Sysnative\\WindowsPowerShell", decoded)
        self.assertIn("-Verb RunAs -Wait -PassThru", decoded)
        self.assertNotIn("Invoke-Expression", decoded)
        self.assertNotIn("ServerCertificateValidationCallback", decoded)
        self.assertNotIn("curl", decoded)

    def test_rejects_insecure_or_credential_bearing_urls(self):
        for url in ("http://bridge.test/install.ps1", "file:///tmp/install.ps1",
                    "https://user@bridge.test/install.ps1"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                windows_bootstrap.windows_command(url)

    def test_refuses_command_that_cannot_be_pasted_into_cmd(self):
        with self.assertRaises(ValueError):
            windows_bootstrap.windows_command("https://example.test/" + "x" * 5000)

    def test_longest_dns_hostname_still_fits_cmd_with_normal_bootstrap_path(self):
        hostname = ".".join(("a" * 63, "b" * 63, "c" * 63, "d" * 61))
        self.assertEqual(len(hostname), 253)
        command = windows_bootstrap.windows_command("https://" + hostname + "/device-bridge/" + "x" * 43 + "/install.ps1")
        self.assertLessEqual(len(command), 8000)

    def test_script_is_utf8_and_registers_windows_without_private_keys(self):
        script = windows_bootstrap.windows_script(CONFIG)
        self.assertTrue(script.startswith(b"\xef\xbb\xbf"))
        text = script.decode("utf-8-sig")
        self.assertIn("$values.Add('platform', 'windows')", text)
        self.assertIn(CONFIG["public_url"] + "/" + CONFIG["token"] + "/register", text)
        self.assertNotIn("@REGISTER_URL@", text)
        self.assertNotIn("@ADMIN_ACCESS@", text)
        self.assertNotIn("PRIVATE KEY", text)
        self.assertTrue(text.rstrip().endswith(windows_bootstrap.SCRIPT_END))


@unittest.skipUnless(POWERSHELL, "PowerShell is required for Windows bootstrap parse/mocked execution")
class WindowsPowerShellBootstrapTests(unittest.TestCase):
    def run_powershell(self, script, timeout=20):
        # Parser fixtures contain several complete scripts and can exceed the
        # Windows CreateProcess command-line limit when encoded into an argument.
        with tempfile.TemporaryDirectory(prefix="device-bridge-powershell-fixture-") as directory:
            path = Path(directory) / "fixture.ps1"
            path.write_text(script, encoding="utf-8-sig")
            result = subprocess.run([POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(path)],
                                    capture_output=True, text=True, timeout=timeout)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_registration_reports_sanitized_http_errors_and_local_write_failures(self):
        secret = "PRIVATE-URL-TOKEN-AND-KEY"
        responses = {
            "/pending": (503, b"MemoryBridge registration is pending; retry the same installation command\n"),
            "/revoked": (409, b"This device is revoked; its old registration cannot be reused\n"),
            "/unknown": (503, ("<html>" + secret + "</html>").encode()),
            "/oversized": (429, ("Device limit reached; contact the controller administrator" + " " * 2000).encode()),
            "/ok": (200, b"test zip bytes"),
        }

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                status, body = responses[self.path]
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with tempfile.TemporaryDirectory(prefix="device-bridge-download-errors-") as directory:
                root = Path(directory)
                source = root / "bootstrap.ps1"
                source.write_bytes(windows_bootstrap.windows_script(CONFIG))
                harness = "$ErrorActionPreference='Stop';. " + ps_literal(source) + ";$results=@();"
                for endpoint in responses:
                    harness += (
                        "$script:RegisterUrl=" + ps_literal(f"http://127.0.0.1:{server.server_port}{endpoint}") + ";"
                        "try { Receive-BridgeBundle -RequestId 'abcdef0123456789abcdef0123456789' -ZipPath "
                        + ps_literal(root / ("missing/out.zip" if endpoint == "/ok" else "out.zip"))
                        + "; $results+='unexpected success' } catch { $results+=$_.Exception.Message };"
                    )
                harness += "ConvertTo-Json -InputObject $results -Compress"
                messages = self.run_powershell(harness)
                self.assertIn("HTTP 503; WebExceptionStatus=ProtocolError", messages[0])
                self.assertIn("credential registration is pending", messages[0])
                self.assertIn("HTTP 409; WebExceptionStatus=ProtocolError", messages[1])
                self.assertIn("registration was revoked", messages[1])
                self.assertIn("temporarily unavailable", messages[2])
                self.assertIn("HTTP 429", messages[3])
                self.assertNotIn("controller device limit was reached", messages[3])
                self.assertIn("downloaded its installation package but could not save", messages[4])
                self.assertNotIn("registration/download failed", messages[4])
                for message in messages:
                    self.assertNotIn(secret, message)
                    self.assertNotIn("http://", message)
                    self.assertNotIn(str(root), message)
                    self.assertIn("pending device identity was retained", message)
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=5)

    def test_download_diagnostics_find_wrapped_network_errors_without_disclosing_messages(self):
        with tempfile.TemporaryDirectory(prefix="device-bridge-download-errors-") as directory:
            source = Path(directory) / "bootstrap.ps1"
            source.write_bytes(windows_bootstrap.windows_script(CONFIG))
            harness = "$ErrorActionPreference='Stop';. " + ps_literal(source) + r""";
$secret='https://private.example/TOKEN/register?private_key=SECRET'
$network=New-Object Net.WebException($secret,[Net.WebExceptionStatus]::ConnectFailure)
$wrapped=New-Object Exception($secret,$network)
$unknown=New-Object Exception($secret)
$timeout=New-Object Net.WebException($secret,[Net.WebExceptionStatus]::Timeout)
$results=@((Get-BridgeDownloadFailure $wrapped),(Get-BridgeDownloadFailure $unknown),(Get-BridgeDownloadFailure $timeout))
ConvertTo-Json -InputObject $results -Compress
"""
            messages = self.run_powershell(harness)
            for message, status in zip(messages, ("ConnectFailure", "Unknown", "Timeout")):
                self.assertIn("HTTP unavailable; WebExceptionStatus=" + status, message)
                self.assertIn("network, proxy and security software", message)
                self.assertNotIn("private.example", message)
                self.assertNotIn("TOKEN", message)
                self.assertNotIn("SECRET", message)

    def test_actual_powershell_parser_accepts_launcher_and_both_templates(self):
        sources = [windows_bootstrap.windows_launcher_script("https://bridge.test/a'b/install.ps1"),
                   downloader_source(), windows_bootstrap.windows_script(CONFIG).decode("utf-8-sig"),
                   (ROOT / "windows/Bootstrap-Windows.ps1").read_text()]
        script = "$ErrorActionPreference='Stop';$counts=@();"
        for source in sources:
            script += ("$t=$null;$e=$null;[Management.Automation.Language.Parser]::ParseInput("
                       + ps_literal(source) + ",[ref]$t,[ref]$e)|Out-Null;$counts+=@($e).Count;")
        script += "ConvertTo-Json -Compress -InputObject $counts"
        self.assertEqual(self.run_powershell(script), [0, 0, 0, 0])

    def test_launcher_rejects_empty_and_truncated_successful_download(self):
        with tempfile.TemporaryDirectory(prefix="device-bridge-win-check-") as directory:
            path = Path(directory) / "download.ps1"
            body = downloader_source()
            script = ("$ErrorActionPreference='Stop';$t=$null;$e=$null;$ast=[Management.Automation.Language.Parser]::ParseInput("
                      + ps_literal(body) + ",[ref]$t,[ref]$e);"
                      "$function=$ast.Find({param($n)$n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Assert-BridgeBootstrapComplete'},$true);"
                      ". ([ScriptBlock]::Create($function.Extent.Text));$results=@();")
            for content in ("", "function main {}", "# valid script\n" + windows_bootstrap.SCRIPT_END + "\n"):
                script += ("[IO.File]::WriteAllText(" + ps_literal(path) + "," + ps_literal(content) + ");"
                           "try{Assert-BridgeBootstrapComplete " + ps_literal(path) + ";$results+=$true}catch{$results+=$false};")
            script += "ConvertTo-Json -Compress -InputObject $results"
            self.assertEqual(self.run_powershell(script), [False, False, True])

    def test_actual_archive_extraction_rejects_traversal_and_accepts_controller_layout(self):
        with tempfile.TemporaryDirectory(prefix="device-bridge-win-zip-") as directory:
            root = Path(directory)
            source = root / "bootstrap.ps1"
            source.write_bytes(windows_bootstrap.windows_script(CONFIG))
            good, bad = root / "good.zip", root / "bad.zip"
            with zipfile.ZipFile(good, "w") as archive:
                archive.writestr("WindowsDeviceBridge/Setup-Windows.cmd", "@echo off\r\n")
            with zipfile.ZipFile(bad, "w") as archive:
                archive.writestr("WindowsDeviceBridge/../../escaped.txt", "must not escape")
            harness = ("$ErrorActionPreference='Stop';. " + ps_literal(source) + ";"
                       "Expand-BridgeBundle -ZipPath " + ps_literal(good) + " -Destination " + ps_literal(root / "good") + ";"
                       "$rejected=$false;try{Expand-BridgeBundle -ZipPath " + ps_literal(bad)
                       + " -Destination " + ps_literal(root / "bad") + "}catch{$rejected=$true};"
                       "@{accepted=(Test-Path -LiteralPath " + ps_literal(root / "good/WindowsDeviceBridge/Setup-Windows.cmd")
                       + ");rejected=$rejected;escaped=(Test-Path -LiteralPath " + ps_literal(root / "escaped.txt")
                       + ")}|ConvertTo-Json -Compress")
            self.assertEqual(self.run_powershell(harness), {"accepted": True, "rejected": True, "escaped": False})

    def fixture(self, scenario, second=None):
        with tempfile.TemporaryDirectory(prefix="device-bridge-win-bootstrap-") as directory:
            root = Path(directory)
            script_path = root / "bootstrap.ps1"
            script_path.write_bytes(windows_bootstrap.windows_script(CONFIG))
            harness = r'''
$ErrorActionPreference='Stop'
$env:ProgramData=__ROOT__
$env:WINDIR=__ROOT__
$env:OS='Windows_NT'
. __SCRIPT__
$script:PendingRoot=Join-Path $env:ProgramData 'DeviceBridgeBootstrap'
$script:ManagedRoot=Join-Path $env:ProgramData 'WindowsDeviceBridge'
function Get-BridgePowerShell {return (Join-Path $env:ProgramData 'powershell.exe')}
function Write-Host { param([Parameter(ValueFromRemainingArguments=$true)]$Value) }
function Test-BridgeAdministrator { return ($global:Scenario -ne 'uac') }
function Assert-BridgeTrustedPath { param($Path) }
function Assert-BridgeNotReparsePoint { param($Path) }
function New-BridgePrivateDirectory { param($Path);New-Item -ItemType Directory -Path $Path -Force|Out-Null }
$global:Installed=$false
$global:Requests=New-Object Collections.Generic.List[string]
$global:Scenario=__SCENARIO__
$global:Uac=$null
function Start-Process {
 param($FilePath,$ArgumentList,$Verb,[switch]$Wait,[switch]$PassThru)
 $global:Uac=[ordered]@{verb=$Verb;wait=[bool]$Wait;pass_thru=[bool]$PassThru;arguments=$ArgumentList}
 return [pscustomobject]@{ExitCode=17}
}
function Get-BridgeInstallation {
 $complete=$global:Installed -or $global:Scenario -eq 'already'
 $partial=$global:Scenario -in @('partial','partial-retry') -and -not $complete
 return [pscustomobject]@{Complete=$complete;Partial=$partial;State=[pscustomobject]@{DeviceId='windows-test'}}
}
function Receive-BridgeBundle {
 param($RequestId,$ZipPath)
 $global:Requests.Add($RequestId)
 if($global:Scenario -eq 'download-failure'){throw 'download failed'}
 [IO.File]::WriteAllText($ZipPath,'private onboarding zip')
}
function Expand-BridgeBundle {
 param($ZipPath,$Destination)
 $keys=Join-Path $Destination 'WindowsDeviceBridge/keys'
 New-Item -ItemType Directory -Path $keys -Force|Out-Null
 [IO.File]::WriteAllText((Join-Path $keys 'tunnel.key'),'private device key')
}
function Invoke-BridgeSetup {
 param($Directory)
 if($global:Scenario -eq 'install-failure'){throw 'installer failed'}
 if($global:Scenario -ne 'false-success'){$global:Installed=$true}
}
if($global:Scenario -eq 'partial-retry'){
 New-BridgePrivateDirectory $script:PendingRoot
 [IO.File]::WriteAllText((Join-Path $script:PendingRoot 'request-id'),'abcdef0123456789abcdef0123456789')
}
function Invoke-TestRun {
 $message='';$code=-1
 try{$code=Invoke-BridgeBootstrap}catch{$code=1;$message=$_.Exception.Message}
 $requestFile=Join-Path $script:PendingRoot 'request-id'
 $pending=Test-Path -LiteralPath $requestFile
 $saved=if($pending){[IO.File]::ReadAllText($requestFile)}else{''}
 $privateFiles=@(Get-ChildItem -LiteralPath $env:ProgramData -Recurse -File -ErrorAction SilentlyContinue|Where-Object{$_.Extension -in @('.zip','.key')}).Count
 return [ordered]@{code=$code;message=$message;pending=$pending;request=$saved;private_files=$privateFiles;requests=@($global:Requests);uac=$global:Uac}
}
$first=Invoke-TestRun
$second=$null
if(__SECOND__){$global:Scenario=__SECOND_SCENARIO__;$second=Invoke-TestRun}
[Console]::Out.WriteLine((@{first=$first;second=$second}|ConvertTo-Json -Depth 8 -Compress))
'''
            harness = (harness.replace("__ROOT__", ps_literal(root)).replace("__SCRIPT__", ps_literal(script_path))
                       .replace("__SCENARIO__", ps_literal(scenario)).replace("__SECOND__", "$true" if second else "$false")
                       .replace("__SECOND_SCENARIO__", ps_literal(second or "")))
            return self.run_powershell(harness)

    def test_failed_installation_retries_same_identity_and_cleans_private_download(self):
        result = self.fixture("install-failure", "success")
        first, second = result["first"], result["second"]
        self.assertEqual(first["code"], 1)
        self.assertTrue(first["pending"])
        self.assertEqual(first["private_files"], 0)
        self.assertEqual(second["code"], 0)
        self.assertFalse(second["pending"])
        self.assertEqual(second["private_files"], 0)
        self.assertEqual(second["requests"], [first["request"], first["request"]])

    def test_failed_download_keeps_retry_identity_and_no_private_files(self):
        first = self.fixture("download-failure")["first"]
        self.assertEqual(first["code"], 1)
        self.assertTrue(first["pending"])
        self.assertEqual(first["private_files"], 0)

    def test_installer_exit_zero_without_startup_task_is_not_success(self):
        first = self.fixture("false-success")["first"]
        self.assertEqual(first["code"], 1)
        self.assertTrue(first["pending"])
        self.assertIn("startup task", first["message"])

    def test_existing_installation_does_not_register_again(self):
        first = self.fixture("already")["first"]
        self.assertEqual(first["code"], 0)
        self.assertFalse(first["pending"])
        self.assertEqual(first["requests"], [])

    def test_partial_installation_without_request_does_not_create_identity(self):
        first = self.fixture("partial")["first"]
        self.assertEqual(first["code"], 1)
        self.assertFalse(first["pending"])
        self.assertEqual(first["requests"], [])

    def test_partial_installation_with_pending_request_repairs_same_identity(self):
        first = self.fixture("partial-retry")["first"]
        self.assertEqual(first["code"], 0)
        self.assertFalse(first["pending"])
        self.assertEqual(first["requests"], ["abcdef0123456789abcdef0123456789"])

    def test_unprivileged_invocation_waits_for_uac_and_preserves_failure(self):
        first = self.fixture("uac")["first"]
        self.assertEqual(first["code"], 17)
        self.assertEqual(first["requests"], [])
        self.assertFalse(first["pending"])
        self.assertEqual(first["uac"]["verb"], "RunAs")
        self.assertTrue(first["uac"]["wait"])
        self.assertTrue(first["uac"]["pass_thru"])

    def test_actual_completion_probe_requires_owned_system_startup_task(self):
        with tempfile.TemporaryDirectory(prefix="device-bridge-win-state-") as directory:
            root = Path(directory)
            source = root / "bootstrap.ps1"
            source.write_bytes(windows_bootstrap.windows_script(CONFIG))
            harness = r'''
$ErrorActionPreference='Stop';$env:ProgramData=__ROOT__;$env:WINDIR=__ROOT__
. __SCRIPT__
$script:ManagedRoot=Join-Path $env:ProgramData 'WindowsDeviceBridge'
function Get-BridgePowerShell {return (Join-Path $env:ProgramData 'powershell.exe')}
function Assert-BridgeTrustedPath {param($Path)}
$scripts=Join-Path $script:ManagedRoot 'scripts'
New-Item -ItemType Directory -Path $scripts -Force|Out-Null
$runner=Join-Path $scripts 'Run-Bridge.ps1'
[IO.File]::WriteAllText($runner,'# protected runner')
[IO.File]::WriteAllText((Join-Path $script:ManagedRoot 'installed.json'),'\{"ManagedBy":"WindowsDeviceBridge:v1","DeviceId":"windows-test","WindowsUser":"wdb0123456789"\}'.Replace('\',''))
$global:Task=$null
function Get-ScheduledTask {param($TaskName,$TaskPath,$ErrorAction);return $global:Task}
$result=@((Get-BridgeInstallation).Complete)
$global:Task=[pscustomobject]@{Description='WindowsDeviceBridge:v1:windows-test';State='Ready';Principal=[pscustomobject]@{UserId='SYSTEM'};Actions=@([pscustomobject]@{Execute=(Get-BridgePowerShell);Arguments=('-File "'+$runner+'"')})}
$result+=(Get-BridgeInstallation).Complete
$global:Task.Description='other-device';$result+=(Get-BridgeInstallation).Complete
$global:Task.Description='WindowsDeviceBridge:v1:windows-test';$global:Task.State='Disabled';$result+=(Get-BridgeInstallation).Complete
$global:Task.State='Ready';$global:Task.Principal.UserId='ordinary-user';$result+=(Get-BridgeInstallation).Complete
$global:Task.Principal.UserId='SYSTEM';$global:Task.Actions[0].Execute='wrong.exe';$result+=(Get-BridgeInstallation).Complete
$global:Task.Actions[0].Execute=Get-BridgePowerShell;$global:Task.Actions[0].Arguments='-File unrelated.ps1';$result+=(Get-BridgeInstallation).Complete
$stateFile=Join-Path $script:ManagedRoot 'installed.json';Remove-Item -LiteralPath $stateFile -Force
$result+=(Get-BridgeInstallation).Partial
ConvertTo-Json -Compress -InputObject $result
'''
            harness = harness.replace("__ROOT__", ps_literal(root)).replace("__SCRIPT__", ps_literal(source))
            self.assertEqual(self.run_powershell(harness), [False, True, False, False, False, False, False, True])
