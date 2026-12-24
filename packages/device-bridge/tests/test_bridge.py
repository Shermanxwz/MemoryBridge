import base64
import datetime as dt
import importlib.util
import json
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("bridge", ROOT / "bridge.py")
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="wdb-test-")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.controller = bridge.Controller(self.directory / "state")
        self.controller.state.mkdir()
        self.pin = bridge.make_key(self.directory / "relay.key")
        self.authorized = self.directory / "authorized_keys"
        self.authorized.write_text("")
        bridge.write_private(self.controller.state / "relay.json", json.dumps({
            "relay_host": "relay.example.test", "relay_port": 22, "relay_user": "wdb-relay",
            "relay_host_key": self.pin, "authorized_keys": str(self.authorized),
        }))

    def prepare(self, name="windows-main", admin=False):
        return self.controller.prepare(name, self.directory / (name + ".zip"), None, admin)

    def test_rejects_path_traversal_names(self):
        for name in ("../root", "x", "a;id", "-option", "UPPER", "a/b", "a\n", "a" * 33):
            with self.subTest(name=name), self.assertRaises(bridge.BridgeError):
                bridge.safe_name(name)

    def test_rejects_shell_injection_hosts(self):
        for host in ("host;id", "-option", "host\ncommand", "a b", "x/path", "$(id)"):
            with self.assertRaises(bridge.BridgeError):
                bridge.safe_host(host)

    def test_rejects_public_key_options_injection(self):
        with self.assertRaises(bridge.BridgeError):
            bridge.relay_authorization('command="id" ' + self.pin, 23001, "test-device")

    def test_key_grant_is_per_port_and_nologin(self):
        line = bridge.relay_authorization(self.pin, 23001, "test-device")
        self.assertIn('permitlisten="127.0.0.1:23001"', line)
        self.assertNotIn('permitopen="none"', line)  # Invalid in authorized_keys; enforce in sshd policy.
        self.assertIn('PermitOpen none', bridge.RELAY_POLICY)
        self.assertIn('AllowTcpForwarding remote', bridge.RELAY_POLICY)
        self.assertIn('command="/usr/sbin/nologin"', line)
        self.assertTrue(line.startswith("restrict,port-forwarding,"))

    def test_bundle_has_no_controller_private_key(self):
        self.prepare()
        with zipfile.ZipFile(self.directory / "windows-main.zip") as archive:
            names = archive.namelist()
            self.assertNotIn("WindowsDeviceBridge/keys/manager.key", names)
            self.assertNotIn((self.controller.state / "devices/windows-main/manager.key").read_text(),
                             "\n".join(archive.read(name).decode() for name in names))
            self.assertIn("WindowsDeviceBridge/Setup-Windows.cmd", names)
            config = json.loads(archive.read("WindowsDeviceBridge/device.json"))
            self.assertFalse(config["AdminAccess"])
            self.assertGreater(dt.datetime.fromisoformat(config["InstallBeforeUtc"]), dt.datetime.now(dt.timezone.utc))

    def test_manifest_covers_all_payload_files(self):
        import hashlib
        self.prepare()
        with zipfile.ZipFile(self.directory / "windows-main.zip") as archive:
            manifest = json.loads(archive.read("WindowsDeviceBridge/manifest.json"))
            actual = {name.removeprefix("WindowsDeviceBridge/") for name in archive.namelist()} - {"manifest.json"}
            self.assertEqual(actual, set(manifest["Files"]))
            for name, digest in manifest["Files"].items():
                self.assertEqual(hashlib.sha256(archive.read("WindowsDeviceBridge/" + name)).hexdigest(), digest)

    def test_batch_launchers_use_crlf(self):
        self.prepare()
        with zipfile.ZipFile(self.directory / "windows-main.zip") as archive:
            for name in ("Setup-Windows.cmd", "Uninstall-Windows.cmd", "Diagnose-Windows.cmd"):
                data = archive.read("WindowsDeviceBridge/" + name)
                self.assertEqual(data.count(b"\n"), data.count(b"\r\n"), name)
                self.assertIn(b"-Verb RunAs", data)

    def test_private_state_and_bundle_permissions(self):
        self.prepare()
        for path in (self.directory / "windows-main.zip", self.controller.state / "devices/windows-main/manager.key"):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_admin_requires_explicit_prepare_option(self):
        self.prepare(admin=True)
        self.assertTrue(self.controller.record("windows-main")["admin_access"])

    def test_no_reuse_existing_identity(self):
        self.prepare()
        with self.assertRaises(bridge.BridgeError):
            self.prepare()

    def test_separate_devices_have_separate_keys_and_ports(self):
        self.prepare("windows-one")
        self.prepare("windows-two")
        first, second = self.controller.records()
        self.assertNotEqual(first["reverse_port"], second["reverse_port"])
        self.assertNotEqual(first["tunnel_public_key"], second["tunnel_public_key"])
        self.assertNotEqual(first["host_public_key"], second["host_public_key"])

    def test_refuses_unowned_relay_authorizations(self):
        self.authorized.write_text(self.pin + " other-project\n")
        with self.assertRaises(bridge.BridgeError):
            self.prepare()
        self.assertEqual(self.authorized.read_text(), self.pin + " other-project\n")
        self.assertFalse(self.controller.record("windows-main")["enabled"])

    def test_revocation_removes_only_target_grant(self):
        self.prepare("windows-one")
        self.prepare("windows-two")
        with patch.object(bridge, "run", return_value=""):
            result = self.controller.revoke("windows-one")
        self.assertTrue(result["future_connections_revoked"])
        grants = self.authorized.read_text()
        self.assertNotIn("DeviceBridge:v1:windows-one", grants)
        self.assertIn("DeviceBridge:v1:windows-two", grants)
        with self.assertRaises(bridge.BridgeError):
            self.controller.ssh_options("windows-one")

    def test_windows_script_encoding_handles_chinese_and_quotes(self):
        script = "Write-Output '你好'; Write-Output \"$env:USERNAME\""
        command = bridge.powershell_command(script)
        wrapped = base64.b64decode(command.split()[-1]).decode("utf-16le")
        self.assertIn(script, wrapped)
        self.assertIn("$ErrorActionPreference='Stop'", wrapped)
        self.assertIn("$ProgressPreference='SilentlyContinue'", wrapped)
        # An explicit -OutputFormat keeps warnings/progress out of stderr as #< CLIXML.
        self.assertEqual(command.split()[1:-1],
                         ["-NoLogo", "-NoProfile", "-NonInteractive", "-OutputFormat", "Text", "-EncodedCommand"])

    def test_large_encoded_script_refused_before_ssh(self):
        with self.assertRaises(bridge.BridgeError):
            bridge.powershell_command("x" * 10000)

    def test_output_limit_kills_process_and_reports_truncation(self):
        result = bridge.bounded_process([sys.executable, "-c", "import sys;sys.stdout.write('x'*1500000)"], timeout=10)
        self.assertEqual(result["exit_code"], 125)
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(result["stdout"]), bridge.MAX_OUTPUT)

    def test_timeout_is_not_reported_as_success(self):
        result = bridge.bounded_process([sys.executable, "-c", "import time;time.sleep(10)"], timeout=1)
        self.assertEqual(result["exit_code"], 124)
        self.assertTrue(result["timed_out"])

    def test_exit_code_and_stderr_preserved(self):
        result = bridge.bounded_process([sys.executable, "-c", "import sys;print('oops',file=sys.stderr);sys.exit(7)"], timeout=5)
        self.assertEqual(result["exit_code"], 7)
        self.assertIn("oops", result["stderr"])

    def test_timeout_after_child_closes_output_pipes(self):
        result = bridge.bounded_process([sys.executable, "-c",
            "import os,time;os.close(1);os.close(2);time.sleep(10)"], timeout=1)
        self.assertEqual(result["exit_code"], 124)
        self.assertTrue(result["timed_out"])

    def test_status_verified_command_skips_unauthenticated_connection(self):
        self.prepare()
        result = {"exit_code": 0, "stdout": bridge.PROBE + "\n"}
        with patch.object(bridge, "bounded_process", return_value=result) as execute, \
                patch.object(bridge.socket, "create_connection") as connect:
            state = self.controller.status("windows-main")
        self.assertTrue(state["tunnel_listening"])
        self.assertTrue(state["ssh_banner_seen"])
        self.assertTrue(state["command_verified"])
        self.assertEqual(state["exit_code"], 0)
        self.assertNotIn("reason", state)
        connect.assert_not_called()
        execute.assert_called_once()
        self.assertIn("StrictHostKeyChecking=yes", execute.call_args.args[0])
        self.assertEqual(execute.call_args.kwargs["timeout"], 20)

    def test_status_requires_both_marker_and_successful_exit(self):
        self.prepare()
        for result in ({"exit_code": 0, "stdout": "unrelated output\n"},
                       {"exit_code": 1, "stdout": bridge.PROBE + "\n"}):
            with self.subTest(result=result), \
                    patch.object(self.controller, "execute", return_value=result) as execute, \
                    patch.object(bridge.socket, "create_connection") as connect:
                connect.return_value.__enter__.return_value.recv.return_value = b"SSH-2.0-test\r\n"
                state = self.controller.status("windows-main")
            self.assertTrue(state["tunnel_listening"])
            self.assertTrue(state["ssh_banner_seen"])
            self.assertFalse(state["command_verified"])
            self.assertEqual(state["exit_code"], result["exit_code"])
            self.assertIn("not classified as device offline", state["reason"])
            execute.assert_called_once_with("windows-main", f"Write-Output '{bridge.PROBE}'", timeout=20)

    def test_status_distinguishes_absent_tunnel_from_auth_failure(self):
        self.prepare()
        result = {"exit_code": 255, "stdout": "", "stderr": "Permission denied (publickey)."}
        for listening in (False, True):
            with self.subTest(listening=listening), \
                    patch.object(self.controller, "execute", return_value=result) as execute, \
                    patch.object(bridge.socket, "create_connection") as connect:
                if listening:
                    connect.return_value.__enter__.return_value.recv.return_value = b"SSH-2.0-test\r\n"
                else:
                    connect.side_effect = OSError("Connection refused")
                state = self.controller.status("windows-main")
            self.assertEqual(state["tunnel_listening"], listening)
            self.assertEqual(state["ssh_banner_seen"], listening)
            self.assertFalse(state["command_verified"])
            self.assertEqual(state["exit_code"], 255)
            self.assertIn("not classified as device offline", state["reason"])
            execute.assert_called_once()

    def test_status_keeps_listener_and_probe_failure_if_banner_times_out(self):
        self.prepare()
        with patch.object(self.controller, "execute", return_value={"exit_code": 124, "stdout": ""}) as execute, \
                patch.object(bridge.socket, "create_connection") as connect:
            connect.return_value.__enter__.return_value.recv.side_effect = TimeoutError("slow banner")
            state = self.controller.status("windows-main")
        self.assertTrue(state["tunnel_listening"])
        self.assertFalse(state["ssh_banner_seen"])
        self.assertFalse(state["command_verified"])
        self.assertEqual(state["exit_code"], 124)
        self.assertIn("reason", state)
        execute.assert_called_once()

    def test_status_disabled_device_does_not_connect(self):
        self.prepare()
        row = self.controller.record("windows-main")
        row["enabled"] = False
        with patch.object(self.controller, "record", return_value=row), \
                patch.object(self.controller, "execute") as execute, \
                patch.object(bridge.socket, "create_connection") as connect:
            state = self.controller.status("windows-main")
        self.assertFalse(state["enabled"])
        self.assertFalse(state["tunnel_listening"])
        self.assertFalse(state["ssh_banner_seen"])
        self.assertFalse(state["command_verified"])
        execute.assert_not_called()
        connect.assert_not_called()

    def test_pins_host_and_disables_local_ssh_configuration(self):
        self.prepare()
        options = self.controller.ssh_options("windows-main")
        self.assertIn("StrictHostKeyChecking=yes", options)
        self.assertIn("BatchMode=yes", options)
        self.assertEqual(options[:2], ["-F", "/dev/null"])

    def test_transfer_rejects_batch_command_injection(self):
        self.prepare()
        with self.assertRaises(bridge.BridgeError):
            self.controller.transfer("windows-main", "file.txt", 'C:/file\n!id')

    def test_windows_transfer_sends_absolute_sftp_drive_paths(self):
        # Stock OpenSSH sftp prefixes the remote home to C:/... (relative to it); Win32-OpenSSH
        # expects /C:/... for absolute paths. Local controller paths are never rewritten.
        self.prepare()
        local = str(Path("local\\name.txt").resolve()).replace("\\", "\\\\")
        cases = {"C:/ProgramData/WindowsDeviceBridge/workspaces/a.txt": "/C:/ProgramData/WindowsDeviceBridge/workspaces/a.txt",
                 "C:\\Users\\Public\\a.txt": "/C:/Users/Public/a.txt",
                 "/D:/already/absolute.txt": "/D:/already/absolute.txt",
                 "e:": "/e:",
                 "workspaces/relative.txt": "workspaces/relative.txt"}
        for remote, expected in cases.items():
            for download in (False, True):
                with self.subTest(remote=remote, download=download), \
                        patch.object(bridge, "bounded_process", return_value={"exit_code": 0}) as run:
                    self.controller.transfer("windows-main", "local\\name.txt", remote, download=download)
                    self.assertEqual(run.call_args.kwargs["stdin"].decode(),
                                     f'get "{expected}" "{local}"\n' if download else f'put "{local}" "{expected}"\n')

    def test_linux_transfer_paths_are_not_rewritten(self):
        self.assertEqual(bridge.sftp_batch("/tmp/a\\b", "C:/x", download=False, windows=False),
                         b'put "/tmp/a\\\\b" "C:/x"\n')


class LinuxBundleTests(BridgeTests.__base__):
    setUp = BridgeTests.setUp

    def prepare(self, name="linux-main", admin=False):
        return self.controller.prepare(name, None, None, admin, "linux")

    def unpack(self, name="linux-main"):
        import io
        import re
        import tarfile
        installer = (self.controller.state / "bundles" / f"{name}-linux-onboarding.sh").read_text()
        payload = re.search(r"<<'__DEVICE_BRIDGE_PAYLOAD__'\n(.*?)\n__DEVICE_BRIDGE_PAYLOAD__\n", installer, re.S).group(1)
        import hashlib
        self.assertIn(hashlib.sha256((payload + "\n").encode()).hexdigest(), installer)
        archive = tarfile.open(fileobj=io.BytesIO(base64.b64decode(payload)))
        return installer, {m.name: (m, archive.extractfile(m).read() if m.isfile() else None) for m in archive.getmembers()}

    def test_installer_is_private_and_self_verifying(self):
        result = self.prepare()
        path = Path(result["bundle"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        installer, members = self.unpack()
        self.assertTrue(installer.startswith("#!/bin/bash\n"))
        self.assertTrue(installer.rstrip().endswith('main "$@"'))
        self.assertIn("< /dev/null", installer)  # curl | bash must not leak the script into install.sh stdin
        for name, (member, _data) in members.items():
            self.assertTrue(name == "DeviceBridge" or name.startswith("DeviceBridge/"), name)
            self.assertNotIn("..", name)
            self.assertEqual((member.uid, member.gid), (0, 0))
            self.assertFalse(member.issym() or member.islnk())

    def test_linux_payload_contents_and_manifest(self):
        import hashlib
        self.prepare(admin=True)
        _installer, members = self.unpack()
        files = {name.removeprefix("DeviceBridge/"): data for name, (m, data) in members.items() if m.isfile()}
        self.assertEqual(set(files), {"install.sh", "uninstall.sh", "diagnose.sh", "device.json", "manifest.json",
                                      "keys/tunnel.key", "keys/host.key", "keys/authorized_keys", "keys/relay_known_hosts"})
        manifest = json.loads(files["manifest.json"])
        self.assertEqual(set(manifest["Files"]), set(files) - {"manifest.json"})
        for name, digest in manifest["Files"].items():
            self.assertEqual(hashlib.sha256(files[name]).hexdigest(), digest)
        config = json.loads(files["device.json"])
        self.assertEqual((config["Platform"], config["DeviceUser"], config["AdminAccess"], config["LocalPort"]),
                         ("linux", self.controller.record("linux-main")["device_user"], True, 22122))
        self.assertNotIn("WindowsUser", config)
        self.assertNotIn(b"PRIVATE KEY", files["keys/authorized_keys"])
        manager = (self.controller.state / "devices/linux-main/manager.key").read_bytes()
        self.assertFalse(any(manager in data for data in files.values()))
        self.assertEqual(members["DeviceBridge/keys/tunnel.key"][0].mode, 0o600)

    def test_linux_exec_uses_stdin_not_argv(self):
        self.prepare()
        with patch.object(bridge, "bounded_process", return_value={"exit_code": 0, "stdout": "", "stderr": ""}) as run:
            self.controller.execute("linux-main", "echo '你好' \"$HOME\"")
        argv, kwargs = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(argv[-1], bridge.LINUX_SHELL)
        self.assertEqual(argv[-2], self.controller.record("linux-main")["device_user"] + "@127.0.0.1")
        self.assertEqual(kwargs["stdin"], "echo '你好' \"$HOME\"\n".encode())

    def test_forget_requires_revoke_then_allows_reuse_with_new_keys(self):
        self.prepare()
        old = self.controller.record("linux-main")["tunnel_public_key"]
        with self.assertRaises(bridge.BridgeError):
            self.controller.forget("linux-main")
        with patch.object(bridge, "run", return_value=""):
            self.controller.revoke("linux-main")
        with patch.object(bridge.subprocess, "run"):
            self.controller.forget("linux-main")
        self.assertFalse((self.controller.state / "devices" / "linux-main").exists())
        self.assertFalse((self.controller.state / "bundles" / "linux-main-linux-onboarding.sh").exists())
        self.prepare()
        self.assertNotEqual(self.controller.record("linux-main")["tunnel_public_key"], old)

    def test_vault_registration_pins_host_and_revoke_removes_it(self):
        self.prepare()
        calls = []
        with patch.object(bridge, "run", side_effect=lambda argv, **kw: calls.append((argv, kw)) or ""):
            result = self.controller.vault_register("linux-main")
        self.assertEqual(result["vault_alias"], "device-linux-main-linux")
        argv, kw = calls[0]
        self.assertIn("vault-put", argv)
        self.assertNotIn("PRIVATE KEY", " ".join(argv))
        value = json.loads(kw["input_text"])
        row = self.controller.record("linux-main")
        self.assertEqual((value["host"], value["port"]), ("127.0.0.1", row["reverse_port"]))
        self.assertTrue(value["known_hosts"].startswith(f"[127.0.0.1]:{row['reverse_port']} ssh-ed25519 "))
        self.assertIn("PRIVATE KEY", value["private_key"])
        removed = []
        with patch.object(bridge, "run", return_value=""), \
             patch.object(bridge.subprocess, "run", side_effect=lambda argv, **kw: removed.append(argv)
                          or subprocess.CompletedProcess(argv, 0, "", "")):
            result = self.controller.revoke("linux-main")
        self.assertEqual(result["vault_alias_removed"], "device-linux-main-linux")
        self.assertIn("vault-remove", removed[0])
        self.assertNotIn("vault_alias", self.controller.record("linux-main"))

    def test_list_reports_platform(self):
        self.prepare()
        self.assertEqual(bridge.platform_of(self.controller.record("linux-main")), "linux")

    def test_large_stdin_does_not_deadlock(self):
        data = b"x" * (4 * 1024 * 1024)
        result = bridge.bounded_process([sys.executable, "-c",
            "import sys;d=sys.stdin.buffer.read();print(len(d))"], timeout=20, stdin=data)
        self.assertEqual(result["stdout"].strip(), str(len(data)))
        echo = bridge.bounded_process(["cat"], timeout=20, stdin=b"y" * 500000)
        self.assertEqual(len(echo["stdout"]), 500000)


class WindowsContractTests(unittest.TestCase):
    def read(self, name):
        return (ROOT / "windows/scripts" / name).read_text()

    def test_sshd_loopback_only_and_no_password(self):
        script = self.read("Install-Bridge.ps1")
        for setting in ("ListenAddress 127.0.0.1", "PasswordAuthentication no", "AllowTcpForwarding no"):
            self.assertIn(setting, script)
        self.assertNotIn("Set-NetFirewallProfile", script)
        self.assertNotIn("Set-ExecutionPolicy", script)

    def test_no_global_ssh_config_or_shell_replacement(self):
        installer = self.read("Install-Bridge.ps1")
        self.assertNotIn("HKLM:", installer)
        self.assertNotIn("Restart-Service sshd", installer)
        self.assertNotIn("Start-Service sshd", installer)
        self.assertNotIn("netsh", installer.lower())

    def test_uninstaller_preserves_workspaces_and_profiles(self):
        script = self.read("Uninstall-Bridge.ps1")
        self.assertIn("Workspaces will be preserved", script)
        self.assertNotIn("Remove-WindowsCapability", script)
        self.assertNotIn("Remove-Item -LiteralPath $script:WdbRoot -Recurse", script)
        self.assertIn("$account.SID.Value -ne $state.AccountSid", script)

    def test_task_runs_at_normal_priority(self):
        # Task Scheduler's default priority 7 is BELOW_NORMAL and sshd's children inherit it.
        self.assertRegex(self.read("Install-Bridge.ps1"), r"New-ScheduledTaskSettingsSet [^\n]*-Priority 4\b")

    def test_group_membership_never_enumerates_group_members(self):
        # Get-LocalGroupMember throws on groups with unresolvable members (Entra ID/domain joined).
        installer, common = self.read("Install-Bridge.ps1"), self.read("Common.ps1")
        code = "\n".join(line for line in (installer + common).splitlines() if not line.lstrip().startswith("#"))
        self.assertFalse("Get-LocalGroupMember" in code, "local group members must never be enumerated")
        self.assertIn("Add-ManagedGroupMember -GroupSid 'S-1-5-32-545' -Account $account", installer)
        self.assertIn("Add-ManagedGroupMember -GroupSid 'S-1-5-32-544' -Account $account", installer)

    def test_tunnel_never_bypasses_host_key_verification(self):
        script = self.read("Run-Bridge.ps1")
        self.assertIn("StrictHostKeyChecking=yes", script)
        self.assertIn("ExitOnForwardFailure=yes", script)
        self.assertIn("ServerAliveInterval=20", script)
        self.assertNotIn("StrictHostKeyChecking=no", script)


if __name__ == "__main__":
    unittest.main()
