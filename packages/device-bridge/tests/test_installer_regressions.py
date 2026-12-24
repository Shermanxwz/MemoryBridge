"""Isolated installer regressions: no real apt, UAC, accounts or SSH changes."""
import base64
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("installer_bridge", ROOT / "bridge.py")
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)
POWERSHELL = os.environ.get("DEVICE_BRIDGE_TEST_PWSH") or shutil.which("pwsh") or shutil.which("powershell")


def windows_bootstrap(host="127.0.0.1", port=24400, token="token", pin="A" * 64, name="test-windows"):
    """Return (enrollment command, the script decoded from its -EncodedCommand argument)."""
    command = bridge.enrollment_commands({"name": name, "platform": "windows"},
                                         host, port, token, "spki", pin)["windows_admin_powershell"]
    return command, base64.b64decode(command.split()[-1]).decode("utf-16le")


class AptPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="device-bridge-apt-test-")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.policy = self.directory / "policy-rc.d"

    def run_fixture(self, apt_body, setup=""):
        script = r'''
source "$1"
trap on_exit EXIT
trap 'exit 130' INT TERM HUP
''' + setup + "\napt-get() {\n" + apt_body + '\n}\napt_install_openssh "$2"\n'
        return subprocess.run(["bash", "-c", script, "fixture", str(ROOT / "linux/install.sh"), str(self.policy)],
                              capture_output=True, text=True, timeout=10)

    def test_new_temporary_policy_removed_after_success(self):
        result = self.run_fixture('''
# The CI runner deliberately mounts temporary storage with noexec. The
# executable mode must be checked independently of that mount restriction.
[[ $(stat -c %a -- "$APT_POLICY_PATH") == 755 ]] || return 2
local policy_rc=0
sh "$APT_POLICY_PATH" || policy_rc=$?
[[ $policy_rc == 101 ]]
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.policy.exists())
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_new_temporary_policy_removed_after_apt_failure(self):
        result = self.run_fixture("return 17")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.policy.exists())
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_new_temporary_policy_removed_after_termination(self):
        result = self.run_fixture('kill -TERM "$BASHPID"')
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertFalse(self.policy.exists())
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_preexisting_policy_preserved_on_success_and_failure(self):
        original = "#!/bin/sh\n# administrator policy\nexit 0\n"
        for apt_body in ("return 0", "return 17"):
            with self.subTest(apt_body=apt_body):
                self.policy.write_text(original)
                inode = self.policy.stat().st_ino
                self.run_fixture(apt_body)
                self.assertEqual(self.policy.read_text(), original)
                self.assertEqual(self.policy.stat().st_ino, inode)

    def test_preexisting_symlink_and_target_preserved(self):
        target = self.directory / "admin-policy"
        target.write_text("administrator-owned")
        self.policy.symlink_to(target)
        result = self.run_fixture("return 0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.policy.is_symlink())
        self.assertEqual(target.read_text(), "administrator-owned")

    def test_concurrent_replacement_is_not_deleted(self):
        result = self.run_fixture(r'''
if [[ $1 == install ]]; then
    printf '#!/bin/sh\n# replacement\nexit 0\n' > "$APT_POLICY_PATH.new"
    mv -f -- "$APT_POLICY_PATH.new" "$APT_POLICY_PATH"
fi
return 0
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("replacement", self.policy.read_text())
        self.assertIn("leaving the new file untouched", result.stderr)


class WindowsBootstrapContractTests(unittest.TestCase):
    def test_all_launchers_wait_and_preserve_child_exit_code(self):
        for name in ("Setup-Windows.cmd", "Diagnose-Windows.cmd", "Uninstall-Windows.cmd"):
            with self.subTest(name=name):
                text = (ROOT / "windows" / name).read_text()
                self.assertIn("-Verb RunAs -Wait -PassThru", text)
                self.assertIn("exit $child.ExitCode", text)
                self.assertIn("exit /b %ERRORLEVEL%", text)
                self.assertIn("WindowsBuiltInRole]::Administrator", text)
                self.assertNotIn("net session >", text)
                self.assertIn('if "%WDB_NO_PAUSE%"=="0" pause', text)

    def test_enrollment_command_runs_in_windows_powershell_from_any_shell(self):
        # PowerShell 7 cannot run the script-block pin callback (no runspace on its TLS thread), so
        # the line always starts Windows PowerShell 5.1 and must fit cmd.exe's 8191-character limit
        # even with the longest valid relay name, device name and token.
        host = ".".join(["a" * 63] * 3) + "." + "b" * 61
        self.assertEqual(len(host), 253)
        command, script = windows_bootstrap(host, 24499, "t" * 32, "F" * 64, "w" * 32)
        self.assertRegex(command, r"\Apowershell\.exe -NoLogo -NoProfile -OutputFormat Text -EncodedCommand [A-Za-z0-9+/=]+\Z")
        self.assertLessEqual(len(command), 8000)
        self.assertIn(f"https://{host}:24499/{'t' * 32}", script)

    def test_enrollment_checks_installer_exit_before_removing_payload(self):
        _command, script = windows_bootstrap()
        self.assertIn("[Guid]::NewGuid()", script)
        self.assertIn("--no-pause", script)
        self.assertLess(script.index("if($LASTEXITCODE -ne 0)"), script.index("Remove-Item -LiteralPath $d -Recurse"))
        self.assertIn("finally{[Net.ServicePointManager]::ServerCertificateValidationCallback=$previousCallback}", script)
        self.assertIn("retained for diagnosis", script)


@unittest.skipUnless(POWERSHELL, "PowerShell is required to execute the Windows exec wrapper")
class WindowsExecWrapperTests(unittest.TestCase):
    """Runs the exact controller command (powershell.exe swapped for the local PowerShell) with
    redirected stdio, as an SSH exec session does."""

    def run_wrapped(self, script):
        argv = bridge.powershell_command(script).split()
        self.assertEqual(argv[0], "powershell.exe")
        result = subprocess.run([POWERSHELL, *argv[1:]], capture_output=True, stdin=subprocess.DEVNULL,
                                timeout=60, check=False)
        return result.returncode, result.stdout.decode("utf-8"), result.stderr.decode("utf-8")

    def test_warnings_and_progress_never_reach_stderr_as_clixml(self):
        code, stdout, stderr = self.run_wrapped(
            "Write-Warning 'careful'; Write-Progress -Activity copy -Status half -PercentComplete 50; Write-Output '你好'")
        self.assertEqual(code, 0, stderr)
        self.assertIn("careful", stdout)
        self.assertIn("你好", stdout)
        self.assertNotIn("CLIXML", stderr)

    def test_exit_codes_and_plain_text_errors(self):
        self.assertEqual(self.run_wrapped("exit 7")[0], 7)
        code, _stdout, stderr = self.run_wrapped("throw 'boom'")
        self.assertEqual(code, 1)
        self.assertEqual(stderr.strip(), "boom")


@unittest.skipUnless(POWERSHELL, "PowerShell is required for mocked Windows group membership")
class MockedGroupMembershipTests(unittest.TestCase):
    def run_scenario(self, scenario):
        with tempfile.TemporaryDirectory(prefix="device-bridge-group-test-") as temporary:
            fixture = r'''
$ErrorActionPreference = 'Stop'
$env:ProgramData = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__DIRECTORY__'))
. ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__COMMON__')))
class MemberExistsException : System.Exception { MemberExistsException([string]$m) : base($m) {} }
$global:Calls = @()
function Get-LocalGroup { param([string]$SID) [pscustomobject]@{ Name = 'Group-' + $SID } }
function Add-LocalGroupMember {
    [CmdletBinding()] param([string]$Group, $Member)
    $global:Calls += ($Group + '<-' + $Member.Name)
    if ('__SCENARIO__' -eq 'exists') { throw [MemberExistsException]::new('already a member') }
    if ('__SCENARIO__' -eq 'denied') { throw [UnauthorizedAccessException]::new('denied') }
}
$failed = ''
try { Add-ManagedGroupMember -GroupSid 'S-1-5-32-544' -Account ([pscustomobject]@{ Name = 'wdb0123456789' }) }
catch { $failed = $_.Exception.GetType().Name }
[ordered]@{ calls = @($global:Calls); failed = $failed } | ConvertTo-Json -Compress
'''
            def encode(value):
                return base64.b64encode(str(value).encode()).decode()
            fixture = (fixture.replace("__DIRECTORY__", encode(temporary))
                       .replace("__COMMON__", encode(ROOT / "windows/scripts/Common.ps1"))
                       .replace("__SCENARIO__", scenario))
            encoded = base64.b64encode(fixture.encode("utf-16le")).decode()
            result = subprocess.run([POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                                    capture_output=True, text=True, timeout=30, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

    def test_adds_member_without_enumerating_the_group(self):
        self.assertEqual(self.run_scenario("added"), {"calls": ["Group-S-1-5-32-544<-wdb0123456789"], "failed": ""})

    def test_existing_membership_is_success(self):
        self.assertEqual(self.run_scenario("exists")["failed"], "")

    def test_other_failures_still_stop_the_installer(self):
        self.assertEqual(self.run_scenario("denied")["failed"], "UnauthorizedAccessException")


@unittest.skipUnless(POWERSHELL, "PowerShell is required for mocked Windows bootstrap execution")
class MockedWindowsBootstrapTests(unittest.TestCase):
    def test_actual_elevation_command_waits_and_propagates_failure_or_cancellation(self):
        command = next(line.split('-Command "', 1)[1][:-1]
                       for line in (ROOT / "windows/Setup-Windows.cmd").read_text().splitlines()
                       if "-Verb RunAs -Wait -PassThru" in line)
        for scenario, expected in (("success", 0), ("failure", 23), ("cancelled", 1)):
            for no_pause in ("0", "1"):
                with self.subTest(scenario=scenario, no_pause=no_pause):
                    fixture = r'''
$env:WDB_SELF='fixture.cmd'
$env:WDB_NO_PAUSE='__NO_PAUSE__'
function Start-Process {
    param($FilePath,$ArgumentList,$Verb,[switch]$Wait,[switch]$PassThru)
    if(-not $Wait -or -not $PassThru -or $Verb -ne 'RunAs'){throw 'Missing elevation/wait flags'}
    if($env:WDB_NO_PAUSE -eq '1' -and $ArgumentList -ne '--no-pause'){throw 'Missing forwarded flag'}
    if('__SCENARIO__' -eq 'cancelled'){throw 'User cancelled UAC'}
    return [pscustomobject]@{ExitCode=__EXIT_CODE__}
}
__COMMAND__
'''.replace("__NO_PAUSE__", no_pause).replace("__SCENARIO__", scenario).replace(
                        "__EXIT_CODE__", str(expected)).replace("__COMMAND__", command)
                    encoded = base64.b64encode(fixture.encode("utf-16le")).decode()
                    result = subprocess.run([POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                                            capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, expected, result.stderr)

    def run_scenario(self, scenario):
        with tempfile.TemporaryDirectory(prefix="device-bridge-ps-test-") as temporary:
            directory_b64 = base64.b64encode(temporary.encode()).decode()
            _command, bootstrap = windows_bootstrap(token="not-a-real-token")
            fixture = r'''
$ErrorActionPreference='Stop'
$env:TEMP=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__DIRECTORY__'))
$global:Scenario='__SCENARIO__'
$global:SeenArguments=@()
$before=[Net.Security.RemoteCertificateValidationCallback]{return $false}
[Net.ServicePointManager]::ServerCertificateValidationCallback=$before
function New-Object {
    param([string]$TypeName)
    if($TypeName -ne 'Net.WebClient'){throw 'Unexpected fixture object'}
    $client=[pscustomobject]@{}
    $client | Add-Member ScriptMethod DownloadFile {
        param($url,$destination)
        if($global:Scenario -eq 'download-failure'){throw 'fixture download failed'}
        [IO.File]::WriteAllText($destination,'fake ZIP')
    }
    $client | Add-Member ScriptMethod Dispose {}
    return $client
}
function Join-Path {
    param([string]$Path,[string]$ChildPath)
    if($ChildPath -eq 'WindowsDeviceBridge\Setup-Windows.cmd'){$ChildPath='fixture-installer.ps1'}
    Microsoft.PowerShell.Management\Join-Path -Path $Path -ChildPath $ChildPath
}
function Expand-Archive {
    param([string]$LiteralPath,[string]$DestinationPath,[switch]$Force)
    [IO.Directory]::CreateDirectory($DestinationPath) | Out-Null
    $code=if($global:Scenario -eq 'install-failure'){23}else{0}
    [IO.File]::WriteAllText((Join-Path $DestinationPath 'fixture-installer.ps1'),
        ('$global:LASTEXITCODE='+$code+'; $global:SeenArguments=@($args)'))
}
$failed=$false
$message=''
try { & { __BOOTSTRAP__ } } catch { $failed=$true; $message=$_.Exception.Message }
[ordered]@{
    failed=$failed
    payloads=@(Get-ChildItem -LiteralPath $env:TEMP -Directory).Count
    callback_restored=[object]::ReferenceEquals($before,[Net.ServicePointManager]::ServerCertificateValidationCallback)
    installer_arguments=$global:SeenArguments
    message=$message
} | ConvertTo-Json -Compress
'''.replace("__DIRECTORY__", directory_b64).replace("__SCENARIO__", scenario).replace("__BOOTSTRAP__", bootstrap)
            encoded = base64.b64encode(fixture.encode("utf-16le")).decode()
            result = subprocess.run([POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

    def test_success_cleans_payload_after_installer(self):
        result = self.run_scenario("success")
        self.assertFalse(result["failed"])
        self.assertEqual(result["payloads"], 0)
        self.assertTrue(result["callback_restored"])
        self.assertIn("--no-pause", result["installer_arguments"])

    def test_failed_install_keeps_payload_and_reports_failure(self):
        result = self.run_scenario("install-failure")
        self.assertTrue(result["failed"])
        self.assertEqual(result["payloads"], 1)
        self.assertTrue(result["callback_restored"])
        self.assertIn("retained for diagnosis", result["message"])

    def test_failed_download_restores_previous_tls_callback(self):
        result = self.run_scenario("download-failure")
        self.assertTrue(result["failed"])
        self.assertTrue(result["callback_restored"])
        self.assertEqual(result["payloads"], 0)


if __name__ == "__main__":
    unittest.main()
