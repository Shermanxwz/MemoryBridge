"""Real, isolated loopback SSH tests. Never edits the machine's sshd or keys."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ssh_fixture_bridge", ROOT / "bridge.py")
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


@unittest.skipUnless(os.geteuid() == 0 and Path("/usr/sbin/sshd").exists() and shutil.which("ss"),
                     "Isolated sshd integration tests require Linux root, sshd and ss")
class IsolatedSSHTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="wdb-ssh-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.controller = bridge.Controller(self.root / "state")
        self.relay_key = self.root / "relay.key"
        relay_public = bridge.make_key(self.relay_key)
        self.authorization = self.root / "relay.authorized_keys"
        self.authorization.write_text("")
        self.relay_port = free_port()
        bridge.write_private(self.controller.state / "relay.json", json.dumps({
            "relay_host": "127.0.0.1", "relay_port": self.relay_port,
            "relay_user": "wdb-relay", "relay_host_key": relay_public,
            "authorized_keys": str(self.authorization),
        }))
        self.controller.prepare("test-windows", self.root / "device.zip", None, False)
        self.device = self.controller.state / "devices/test-windows"
        self.reverse_port = self.controller.record("test-windows")["reverse_port"]
        self.target_port = free_port()
        self.target_authorization = self.root / "target.authorized_keys"
        self.target_authorization.write_text((self.device / "manager.key.pub").read_text())
        self.start_sshd("target", self.target_port, self.device / "host.key", self.target_authorization)
        self.start_sshd("relay", self.relay_port, self.relay_key, self.authorization)
        self.relay_options = ["-F", "/dev/null", "-i", str(self.device / "tunnel.key"),
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=2",
            "-o", "StrictHostKeyChecking=yes", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", f"UserKnownHostsFile={self.root / 'relay.known_hosts'}", "-p", str(self.relay_port)]
        (self.root / "relay.known_hosts").write_text(f"[127.0.0.1]:{self.relay_port} {relay_public}\n")

    def stop_process(self, process):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)

    def start_sshd(self, name, port, key, authorization):
        configuration = self.root / (name + ".conf")
        configuration.write_text(
            f"Port {port}\nListenAddress 127.0.0.1\nHostKey {key}\n"
            f"PidFile {self.root / (name + '.pid')}\nAuthorizedKeysFile {authorization}\n"
            "StrictModes no\nUsePAM yes\nPermitRootLogin prohibit-password\nAllowUsers root\n"
            "PasswordAuthentication no\nKbdInteractiveAuthentication no\nPubkeyAuthentication yes\n"
            "GatewayPorts no\nAllowTcpForwarding yes\nPermitTunnel no\nLogLevel VERBOSE\n"
            "Subsystem sftp internal-sftp\n" + (bridge.RELAY_POLICY.replace("Match User wdb-relay", "Match User root") if name == "relay" else ""))
        log = self.root / (name + ".log")
        process = subprocess.Popen(["/usr/sbin/sshd", "-D", "-f", str(configuration), "-E", str(log)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_process, process)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if listening(port):
                return
            if process.poll() is not None:
                self.fail(log.read_text() if log.exists() else "Fixture sshd exited")
            time.sleep(0.05)
        self.fail("Fixture sshd did not listen")

    def open_tunnel(self):
        process = subprocess.Popen(["ssh", *self.relay_options, "-NT", "-o", "ExitOnForwardFailure=yes",
            "-R", f"127.0.0.1:{self.reverse_port}:127.0.0.1:{self.target_port}", "root@127.0.0.1"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_process, process)
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if listening(self.reverse_port):
                return process
            if process.poll() is not None:
                self.fail("Fixture reverse tunnel failed: " + (self.root / "relay.log").read_text())
            time.sleep(0.05)
        self.fail("Reverse port did not appear")

    def test_reverse_tunnel_and_pinned_management_authentication(self):
        self.open_tunnel()
        result = bridge.bounded_process(["ssh", *self.controller.ssh_options("test-windows"),
            "-p", str(self.reverse_port), "root@127.0.0.1", "printf WDB_REAL_SSH_OK"], timeout=5)
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        self.assertEqual(result["stdout"], "WDB_REAL_SSH_OK")

    def test_tunnel_key_cannot_execute_shell_or_open_other_reverse_port(self):
        shell = bridge.bounded_process(["ssh", *self.relay_options, "root@127.0.0.1", "id"], timeout=5)
        self.assertNotEqual(shell["exit_code"], 0)
        self.assertNotIn("uid=", shell["stdout"])
        wrong = bridge.bounded_process(["ssh", *self.relay_options, "-NT", "-o", "ExitOnForwardFailure=yes",
            "-R", f"127.0.0.1:{free_port()}:127.0.0.1:{self.target_port}", "root@127.0.0.1"], timeout=5)
        self.assertEqual(wrong["exit_code"], 255)
        self.assertIn("forwarding failed", wrong["stderr"])

    def test_tunnel_key_cannot_open_local_forward(self):
        result = bridge.bounded_process(["ssh", *self.relay_options, "-W",
            f"127.0.0.1:{self.target_port}", "root@127.0.0.1"], timeout=5)
        self.assertEqual(result["exit_code"], 255)
        self.assertIn("administratively prohibited", result["stderr"])

    def test_windows_drive_path_reaches_sftp_server_unprefixed(self):
        # The real OpenSSH sftp client must send C:/... as the absolute /C:/... form that
        # Win32-OpenSSH understands, not "<remote home>/C:/...". The Linux fixture has no
        # C: drive, so the failing open shows exactly which path the server received.
        self.open_tunnel()
        upload = self.root / "upload.txt"
        upload.write_text("payload")
        batch = bridge.sftp_batch(str(upload), "C:/ProgramData/WindowsDeviceBridge/workspaces/upload.txt",
                                  download=False, windows=True)
        result = bridge.bounded_process(["sftp", *self.controller.ssh_options("test-windows"),
            "-P", str(self.reverse_port), "-b", "-", "root@127.0.0.1"], timeout=10, stdin=batch)
        output = result["stdout"] + result["stderr"]
        self.assertNotEqual(result["exit_code"], 0)
        self.assertRegex(output, r'open[( ]"/C:/ProgramData/WindowsDeviceBridge/workspaces/upload\.txt"')
        self.assertNotIn(str(Path.home() / "C:"), output)

    def test_wrong_host_pin_is_rejected(self):
        self.open_tunnel()
        fake_pin = bridge.make_key(self.root / "wrong.key")
        (self.device / "known_hosts").write_text(f"[127.0.0.1]:{self.reverse_port} {fake_pin}\n")
        result = bridge.bounded_process(["ssh", *self.controller.ssh_options("test-windows"),
            "-p", str(self.reverse_port), "root@127.0.0.1", "true"], timeout=5)
        self.assertEqual(result["exit_code"], 255)
        self.assertIn("HOST IDENTIFICATION HAS CHANGED", result["stderr"])

    def test_revoke_closes_existing_listener_and_rejects_reconnection(self):
        process = self.open_tunnel()
        revoked = self.controller.revoke("test-windows")
        self.assertTrue(revoked["future_connections_revoked"])
        self.assertGreaterEqual(revoked["closed_listener_processes"], 1)
        process.wait(timeout=4)
        self.assertFalse(listening(self.reverse_port))
        result = bridge.bounded_process(["ssh", *self.relay_options, "-NT", "-o", "ExitOnForwardFailure=yes",
            "-R", f"127.0.0.1:{self.reverse_port}:127.0.0.1:{self.target_port}", "root@127.0.0.1"], timeout=5)
        self.assertEqual(result["exit_code"], 255)
        self.assertIn("Permission denied", result["stderr"])


if __name__ == "__main__":
    unittest.main()
