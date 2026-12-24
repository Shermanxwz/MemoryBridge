import importlib.util
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("policy_bridge", ROOT / "bridge.py")
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


class RelayPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="wdb-policy-test-")
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        self.configuration = self.state / "sshd_config"
        self.original = "Port 22\nUsePAM yes\nGatewayPorts no\n"
        self.configuration.write_text(self.original)
        self.patch = patch.object(bridge, "SSHD_CONFIGURATION", self.configuration)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def effective(self, secure=False):
        return ("gatewayports no\npubkeyauthentication yes\ndisableforwarding no\nusepam yes\n" +
            ("".join(f"{k} {v}\n" for k, v in bridge.SECURE_POLICY.items()) if secure else
             "allowtcpforwarding yes\npermitopen any\nauthenticationmethods any\n"))

    def fake_run(self, argv):
        if argv[0] == "systemctl" or "-t" in argv:
            return ""
        connection = argv[-1]
        return self.effective(secure="-f" in argv and "user=wdb-relay," in connection)

    def test_missing_policy_requires_explicit_flag_and_does_not_write(self):
        with patch.object(bridge, "run", side_effect=self.fake_run), self.assertRaises(bridge.BridgeError):
            bridge.ensure_relay_policy(self.state, False)
        self.assertEqual(self.configuration.read_text(), self.original)
        self.assertFalse((self.state / "sshd_config.before-device-bridge").exists())

    def test_safe_existing_policy_is_idempotent(self):
        with patch.object(bridge, "run", return_value=self.effective(True)):
            self.assertFalse(bridge.ensure_relay_policy(self.state, True))
        self.assertEqual(self.configuration.read_text(), self.original)

    def test_explicit_policy_validates_backs_up_and_reloads(self):
        with patch.object(bridge, "run", side_effect=self.fake_run) as run, \
                patch.object(bridge.subprocess, "run", return_value=SimpleNamespace(returncode=0)):
            self.assertTrue(bridge.ensure_relay_policy(self.state, True))
        self.assertEqual((self.state / "sshd_config.before-device-bridge").read_text(), self.original)
        self.assertEqual((self.state / "sshd_config.before-device-bridge").stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.configuration.read_text().endswith(bridge.RELAY_POLICY))
        self.assertIn(["systemctl", "reload", "ssh.service"], [call.args[0] for call in run.call_args_list])

    def test_failed_reload_restores_previous_configuration(self):
        reloads = []
        def fail_reload_once(argv):
            if argv[:2] == ["systemctl", "reload"]:
                reloads.append(argv)
                if len(reloads) == 1:
                    raise bridge.BridgeError("fixture reload failed")
            return self.fake_run(argv)
        with patch.object(bridge, "run", side_effect=fail_reload_once), \
                patch.object(bridge.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
                self.assertRaises(bridge.BridgeError):
            bridge.ensure_relay_policy(self.state, True)
        self.assertEqual(self.configuration.read_text(), self.original)
        self.assertEqual(len(reloads), 2)

    def test_conflicting_match_policy_does_not_write(self):
        with patch.object(bridge, "run", return_value=self.effective()), \
                patch.object(bridge.subprocess, "run", return_value=SimpleNamespace(returncode=0)), \
                self.assertRaises(bridge.BridgeError):
            bridge.ensure_relay_policy(self.state, True)
        self.assertEqual(self.configuration.read_text(), self.original)

    def test_gatewayports_is_not_silently_relaxed(self):
        with patch.object(bridge, "run", return_value=self.effective().replace("gatewayports no", "gatewayports yes")), \
                self.assertRaises(bridge.BridgeError):
            bridge.ensure_relay_policy(self.state, True)
        self.assertEqual(self.configuration.read_text(), self.original)


if __name__ == "__main__":
    unittest.main()
