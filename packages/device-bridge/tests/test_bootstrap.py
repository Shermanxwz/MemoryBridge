"""Bootstrap registration behavior using isolated state and loopback HTTP only."""

import base64
from concurrent.futures import ThreadPoolExecutor
import http.client
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit
import zipfile

import bootstrap
import bridge


class BootstrapFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="device-bridge-bootstrap-test-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.controller = bridge.Controller(self.directory / "state")
        self.controller.state.mkdir()
        self.authorized = self.directory / "authorized_keys"
        self.authorized.write_text("")
        relay_pin = bridge.make_key(self.directory / "relay.key")
        bridge.write_private(self.controller.state / "relay.json", json.dumps({
            "relay_host": "relay.example.test", "relay_port": 22,
            "relay_user": "wdb-relay", "relay_host_key": relay_pin,
            "authorized_keys": str(self.authorized),
        }))
        self.settings = bootstrap.configure(
            self.controller.state, "https://bridge.example.test/device-bridge")
        self.vault = patch.object(self.controller, "vault_register", side_effect=self.register_vault).start()
        self.addCleanup(patch.stopall)

    def register_vault(self, name):
        row = self.controller.record(name)
        row["vault_alias"] = f"device-{name}-{bridge.platform_of(row)}"
        self.controller.save(row)
        return {"ok": True, "vault_alias": row["vault_alias"]}

    @staticmethod
    def payload(installer):
        match = re.search(rb"<<'__DEVICE_BRIDGE_PAYLOAD__'\n(.*?)\n__DEVICE_BRIDGE_PAYLOAD__\n",
                          installer, re.S)
        if match is None:
            raise AssertionError("Registration did not return a Linux onboarding installer")
        with tarfile.open(fileobj=io.BytesIO(base64.b64decode(match.group(1)))) as archive:
            return {member.name: archive.extractfile(member).read()
                    for member in archive.getmembers() if member.isfile()}

    @staticmethod
    def windows_payload(bundle):
        with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
            return {name: archive.read(name) for name in archive.namelist()}


class BootstrapConfigurationTests(BootstrapFixture):
    def test_unpasteable_windows_url_does_not_change_existing_configuration(self):
        path = self.controller.state / "bootstrap" / "config.json"
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            bootstrap.configure(self.controller.state, "https://bridge.example.test/" + "x" * 5000,
                                admin=True, rotate=True)
        self.assertEqual(path.read_bytes(), before)

    def test_commands_provide_windows_entry_without_requiring_curl(self):
        windows_url = self.settings["windows_install_url"]
        self.assertEqual(windows_url, self.settings["install_url"].removesuffix("install.sh") + "install.ps1")
        self.assertEqual(self.settings["windows_setup_cmd_url"],
                         self.settings["install_url"].removesuffix("install.sh") + "install.cmd")
        command = self.settings["windows_admin_powershell"]
        self.assertIn("powershell.exe", command)
        self.assertIn("-EncodedCommand", command)
        self.assertNotIn("curl", command.lower())
        self.assertLessEqual(len(command), bridge.WINDOWS_COMMAND_LINE_LIMIT)

    def test_default_configuration_is_private_and_unprivileged(self):
        self.assertTrue(self.settings["ok"])
        self.assertFalse(self.settings["admin_access"])
        path = self.controller.state / "bootstrap" / "config.json"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(urlsplit(self.settings["install_url"]).scheme, "https")

    def test_reconfigure_preserves_token_unless_explicitly_rotated(self):
        same = bootstrap.configure(self.controller.state, "https://bridge.example.test/device-bridge")
        self.assertEqual(same["install_url"], self.settings["install_url"])
        rotated = bootstrap.configure(self.controller.state, "https://bridge.example.test/device-bridge", rotate=True)
        self.assertNotEqual(rotated["install_url"], same["install_url"])

    def test_administrator_mode_requires_explicit_configuration(self):
        configured = bootstrap.configure(
            self.controller.state, "https://bridge.example.test/device-bridge", admin=True)
        self.assertTrue(configured["admin_access"])
        installer = bootstrap.BootstrapService(self.controller).register("a" * 32, "admin-laptop")
        config = json.loads(self.payload(installer)["DeviceBridge/device.json"])
        self.assertTrue(config["AdminAccess"])

    def test_permission_mode_changes_rotate_token_and_repeated_mode_keeps_it(self):
        administrator = bootstrap.configure(
            self.controller.state, "https://bridge.example.test/device-bridge", admin=True)
        self.assertNotEqual(administrator["install_url"], self.settings["install_url"])
        same_administrator = bootstrap.configure(
            self.controller.state, "https://bridge.example.test/device-bridge", admin=True)
        self.assertEqual(same_administrator["install_url"], administrator["install_url"])
        ordinary = bootstrap.configure(
            self.controller.state, "https://bridge.example.test/device-bridge", admin=False)
        self.assertNotEqual(ordinary["install_url"], administrator["install_url"])

    def test_bootstrap_script_is_valid_bash_without_device_credentials(self):
        script = bootstrap.bootstrap_script(bootstrap.load_config(self.controller.state))
        result = subprocess.run(["bash", "-n"], input=script, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        self.assertNotIn(b"PRIVATE KEY", script)
        self.assertEqual(self.controller.records(), [])
        self.vault.assert_not_called()


class BootstrapRegistrationTests(BootstrapFixture):
    def setUp(self):
        super().setUp()
        self.service = bootstrap.BootstrapService(self.controller)

    def test_registration_returns_private_device_bundle_and_registers_vault(self):
        installer = self.service.register("a" * 32, "my-laptop")
        rows = self.controller.records()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(bridge.platform_of(row), "linux")
        self.assertFalse(row["admin_access"])
        self.assertTrue(row["enabled"])
        self.vault.assert_called_once_with(row["name"])
        files = self.payload(installer)
        config = json.loads(files["DeviceBridge/device.json"])
        self.assertEqual(config["DeviceId"], row["name"])
        self.assertFalse(config["AdminAccess"])
        manager_key = (self.controller.state / "devices" / row["name"] / "manager.key").read_bytes()
        self.assertFalse(any(manager_key in data for data in files.values()))
        self.assertIn(f'DeviceBridge:v1:{row["name"]}', self.authorized.read_text())

    def test_windows_registration_returns_independent_zip_identity_and_vault(self):
        bundle = self.service.register("ab" * 16, "Windows-Laptop", platform="windows")
        self.assertTrue(bundle.startswith(b"PK\x03\x04"))
        rows = self.controller.records()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(bridge.platform_of(row), "windows")
        self.assertTrue(row["enabled"])
        self.assertFalse(row["admin_access"])
        self.assertLessEqual(len(row["name"]), 32)
        bridge.safe_name(row["name"])
        self.vault.assert_called_once_with(row["name"])
        self.assertEqual(row["vault_alias"], f'device-{row["name"]}-windows')
        files = self.windows_payload(bundle)
        config = json.loads(files["WindowsDeviceBridge/device.json"])
        self.assertEqual(config["DeviceId"], row["name"])
        self.assertFalse(config["AdminAccess"])
        self.assertIn("WindowsDeviceBridge/Setup-Windows.cmd", files)
        self.assertIn("WindowsDeviceBridge/keys/tunnel.key", files)
        self.assertNotIn("WindowsDeviceBridge/keys/manager.key", files)
        manager = (self.controller.state / "devices" / row["name"] / "manager.key").read_bytes()
        self.assertFalse(any(manager in value for value in files.values()))
        self.assertIn(f'DeviceBridge:v1:{row["name"]}', self.authorized.read_text())

    def test_windows_admin_access_follows_explicit_controller_configuration(self):
        bootstrap.configure(self.controller.state, "https://bridge.example.test/device-bridge", admin=True)
        bundle = self.service.register("ac" * 16, "Administrator-PC", platform="windows")
        row = self.controller.records()[0]
        self.assertTrue(row["admin_access"])
        self.assertTrue(json.loads(self.windows_payload(bundle)["WindowsDeviceBridge/device.json"])["AdminAccess"])

    def test_windows_retry_survives_restart_without_replacing_zip_or_keys(self):
        first = self.service.register("ad" * 16, "same-windows-pc", platform="windows")
        row = self.controller.records()[0]
        repeated = bootstrap.BootstrapService(self.controller).register(
            "ad" * 16, "renamed-windows-pc", platform="windows")
        self.assertEqual(repeated, first)
        self.assertEqual(self.controller.records(), [row])
        self.vault.assert_called_once()

    def test_windows_vault_failure_returns_no_zip_and_retry_reuses_identity(self):
        with patch.object(self.controller, "vault_register", side_effect=bridge.BridgeError("TOP_SECRET")):
            with self.assertRaises(bootstrap.BootstrapError) as raised:
                self.service.register("cc" * 16, "vault-pending-windows", platform="windows")
        self.assertEqual(raised.exception.status, 503)
        self.assertNotIn("TOP_SECRET", str(raised.exception))
        row = self.controller.records()[0]
        self.assertNotIn("vault_alias", row)
        original_bundle = bridge.bundle_path(self.controller.state, row).read_bytes()
        retried = bootstrap.BootstrapService(self.controller).register(
            "cc" * 16, "vault-pending-windows", platform="windows")
        self.assertEqual(retried, original_bundle)
        self.assertEqual(len(self.controller.records()), 1)
        self.assertEqual(self.controller.records()[0]["tunnel_public_key"], row["tunnel_public_key"])
        self.assertTrue(self.controller.records()[0].get("vault_alias"))
        self.vault.assert_called_once_with(row["name"])

    def test_platform_cannot_change_for_an_existing_request_id(self):
        for request_id, original_platform, changed_platform in (
                ("ae" * 16, "linux", "windows"), ("af" * 16, "windows", "linux")):
            with self.subTest(original_platform=original_platform):
                first = self.service.register(request_id, "same-host", platform=original_platform)
                rows = self.controller.records()
                with self.assertRaises(bootstrap.BootstrapError) as raised:
                    self.service.register(request_id, "same-host", platform=changed_platform)
                self.assertEqual(raised.exception.status, 409)
                self.assertEqual(self.controller.records(), rows)
                self.assertEqual(self.service.register(request_id, "same-host", platform=original_platform), first)

    def test_pending_identity_cannot_cross_current_capability_permission_mode(self):
        for request_id, original_admin, updated_admin in (
                ("ce" * 16, False, True), ("cf" * 16, True, False)):
            with self.subTest(original_admin=original_admin):
                bootstrap.configure(self.controller.state, "https://bridge.example.test/device-bridge", admin=original_admin)
                self.service.register(request_id, "permission-pending-pc", platform="windows")
                rows = self.controller.records()
                bootstrap.configure(self.controller.state, "https://bridge.example.test/device-bridge", admin=updated_admin)
                with self.assertRaises(bootstrap.BootstrapError) as raised:
                    self.service.register(request_id, "permission-pending-pc", platform="windows")
                self.assertEqual(raised.exception.status, 409)
                self.assertEqual(self.controller.records(), rows)

    def test_legacy_linux_receipt_remains_retryable_but_cannot_become_windows(self):
        first = self.service.register("ba" * 16, "legacy-linux")
        receipt_path = self.controller.state / "bootstrap/requests" / ("ba" * 16 + ".json")
        receipt = json.loads(receipt_path.read_text())
        receipt.pop("platform", None)
        bridge.write_private(receipt_path, json.dumps(receipt) + "\n")
        self.assertEqual(self.service.register("ba" * 16, "legacy-linux"), first)
        with self.assertRaises(bootstrap.BootstrapError) as raised:
            self.service.register("ba" * 16, "legacy-linux", platform="windows")
        self.assertEqual(raised.exception.status, 409)
        self.assertEqual(len(self.controller.records()), 1)

    def test_invalid_platform_never_allocates_receipts_or_devices(self):
        for platform in ("", "Windows", "darwin", "../windows", None):
            with self.subTest(platform=platform), self.assertRaises(bridge.BridgeError):
                self.service.register("bb" * 16, "invalid-platform", platform=platform)
        self.assertEqual(self.controller.records(), [])
        self.vault.assert_not_called()
        receipts = self.controller.state / "bootstrap/requests"
        self.assertFalse(receipts.exists() and list(receipts.iterdir()))

    def test_windows_and_linux_devices_share_no_keys_or_ports(self):
        self.service.register("bc" * 16, "shared-hostname", platform="windows")
        self.service.register("bd" * 16, "shared-hostname", platform="linux")
        rows = self.controller.records()
        self.assertEqual({bridge.platform_of(row) for row in rows}, {"windows", "linux"})
        for key in ("name", "reverse_port", "host_public_key", "tunnel_public_key"):
            self.assertNotEqual(rows[0][key], rows[1][key])

    def test_network_retry_survives_service_restart_without_new_identity(self):
        first = self.service.register("b" * 32, "same-laptop")
        initial = self.controller.records()[0]
        replay = bootstrap.BootstrapService(self.controller).register("b" * 32, "changed-hostname")
        self.assertEqual(replay, first)
        self.assertEqual(self.controller.records(), [initial])
        self.vault.assert_called_once()

    def test_distinct_devices_have_distinct_keys_and_ports(self):
        self.service.register("c" * 32, "same-hostname")
        self.service.register("d" * 32, "same-hostname")
        first, second = self.controller.records()
        self.assertNotEqual(first["name"], second["name"])
        self.assertNotEqual(first["reverse_port"], second["reverse_port"])
        self.assertNotEqual(first["host_public_key"], second["host_public_key"])
        self.assertNotEqual(first["tunnel_public_key"], second["tunnel_public_key"])

    def test_concurrent_retry_creates_only_one_device(self):
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: self.service.register("e" * 32, "shared-host"), range(4)))
        self.assertEqual(len(self.controller.records()), 1)
        self.assertTrue(all(result == results[0] for result in results))
        self.vault.assert_called_once()

    def test_vault_failure_can_be_retried_without_replacing_device_keys(self):
        with patch.object(self.controller, "vault_register", side_effect=bridge.BridgeError("TOP_SECRET")):
            first = self.service.register("a1" * 16, "vault-pending-host")
        first_row = self.controller.records()[0]
        self.assertNotIn(b"TOP_SECRET", first)
        self.assertIn(b"MemoryBridge registration pending", first)
        bundle = bridge.bundle_path(self.controller.state, first_row).read_bytes()
        self.assertTrue(first.endswith(bundle))
        warning_script = first[:-len(bundle)] + b"\nexit 0\n"
        syntax = subprocess.run(["bash", "-n"], input=warning_script, capture_output=True, timeout=10)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        warning = subprocess.run(["bash"], input=warning_script, capture_output=True, timeout=10)
        self.assertEqual(warning.returncode, 0, warning.stderr)
        self.assertIn(b"MemoryBridge registration pending", warning.stderr)
        self.assertIn(f'device-bridge vault-register {first_row["name"]}'.encode(), warning.stderr)
        self.assertNotIn(b"TOP_SECRET", warning.stderr + warning.stdout)
        retried = bootstrap.BootstrapService(self.controller).register("a1" * 16, "vault-pending-host")
        self.assertEqual(self.payload(first), self.payload(retried))
        self.assertEqual(len(self.controller.records()), 1)
        self.assertEqual(self.controller.records()[0]["tunnel_public_key"], first_row["tunnel_public_key"])
        self.assertTrue(self.controller.records()[0].get("vault_alias"))
        self.vault.assert_called_once()

    def test_malformed_request_ids_never_create_devices(self):
        for request_id in ("", "a" * 31, "a" * 33, "A" * 32, "../" + "a" * 29, "g" * 32):
            with self.subTest(request_id=request_id), self.assertRaises(bridge.BridgeError):
                self.service.register(request_id, "my-laptop")
        self.assertEqual(self.controller.records(), [])
        self.assertEqual(self.authorized.read_text(), "")
        self.vault.assert_not_called()

    def test_revoked_request_cannot_reactivate_device(self):
        self.service.register("f" * 32, "revoked-host")
        row = self.controller.records()[0]
        row["enabled"] = False
        self.controller.save(row)
        self.controller.grants()
        with self.assertRaises(bridge.BridgeError):
            bootstrap.BootstrapService(self.controller).register("f" * 32, "revoked-host")
        self.assertFalse(self.controller.record(row["name"])["enabled"])
        self.assertEqual(self.authorized.read_text(), "")

    def test_forgotten_request_cannot_recreate_identity(self):
        self.service.register("1" * 32, "forgotten-host")
        row = self.controller.records()[0]
        row["enabled"] = False
        self.controller.save(row)
        self.controller.grants()
        with patch.object(bridge.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            self.controller.forget(row["name"])
        with self.assertRaises(bridge.BridgeError):
            bootstrap.BootstrapService(self.controller).register("1" * 32, "forgotten-host")
        self.assertEqual(self.controller.records(), [])

    def test_forgotten_identity_cannot_be_recreated_after_registration_crash(self):
        original_grants = self.controller.grants
        calls = []

        def interrupted_grants():
            calls.append(None)
            if len(calls) == 2:
                raise bridge.BridgeError("simulated crash after preparation")
            return original_grants()

        with patch.object(self.controller, "grants", side_effect=interrupted_grants):
            with self.assertRaises(bridge.BridgeError):
                self.service.register("b1" * 16, "interrupted-host")
        row = self.controller.records()[0]
        row["enabled"] = False
        self.controller.save(row)
        self.controller.grants()
        with patch.object(bridge.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            self.controller.forget(row["name"])
        with self.assertRaises(bridge.BridgeError):
            bootstrap.BootstrapService(self.controller).register("b1" * 16, "interrupted-host")
        self.assertEqual(self.controller.records(), [])

    def test_device_limit_blocks_new_identity_but_allows_retry(self):
        bootstrap.configure(self.controller.state, "https://bridge.example.test/device-bridge", max_devices=1)
        first = self.service.register("2" * 32, "first-host")
        with self.assertRaises(bridge.BridgeError):
            self.service.register("3" * 32, "second-host")
        self.assertEqual(self.service.register("2" * 32, "first-host"), first)
        self.assertEqual(len(self.controller.records()), 1)

    def test_rate_limit_blocks_new_registration_without_blocking_retry(self):
        with patch.object(bootstrap, "RATE_LIMIT", 2):
            service = bootstrap.BootstrapService(self.controller)
            first = service.register("5" * 32, "first-host")
            service.register("6" * 32, "second-host")
            with self.assertRaises(bridge.BridgeError):
                service.register("7" * 32, "third-host")
            self.assertEqual(service.register("5" * 32, "first-host"), first)
        self.assertEqual(len(self.controller.records()), 2)


class BootstrapHTTPTests(BootstrapFixture):
    def setUp(self):
        super().setUp()
        self.server = bootstrap.make_server(self.controller, host="127.0.0.1", port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.install_path = urlsplit(self.settings["install_url"]).path
        self.register_path = self.install_path.removesuffix("install.sh") + "register"

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, method, path, data=None, headers=None):
        status, body, _ = self.request_with_headers(method, path, data, headers)
        return status, body

    def request_with_headers(self, method, path, data=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            connection.request(method, path, body=data, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            connection.close()

    def register(self, request_id="4" * 32, hostname="http-laptop", path=None, extra=None):
        values = {"request_id": request_id, "hostname": hostname}
        values.update(extra or {})
        return self.request("POST", path or self.register_path, urlencode(values),
                            {"Content-Type": "application/x-www-form-urlencoded"})

    def test_download_is_repeatable_and_does_not_register_device(self):
        first_status, first = self.request("GET", self.install_path)
        second_status, second = self.request("GET", self.install_path)
        self.assertEqual((first_status, second_status), (200, 200))
        self.assertEqual(first, second)
        self.assertEqual(self.controller.records(), [])
        self.vault.assert_not_called()

    def test_linux_command_download_is_copyable_and_has_no_registration_side_effect(self):
        path = urlsplit(self.settings["linux_command_url"]).path
        status, body, headers = self.request_with_headers("GET", path)
        self.assertEqual(status, 200)
        self.assertEqual(body.count(b"\n"), 1)
        self.assertEqual(headers["Cache-Control"], "no-store")
        parsed = subprocess.run(["bash", "-n"], input=body, capture_output=True)
        self.assertEqual(parsed.returncode, 0, parsed.stderr.decode())
        self.assertIn(b"ca-certificates", body)
        self.assertEqual(self.controller.records(), [])
        self.vault.assert_not_called()

    def test_windows_download_is_repeatable_without_allocating_device_or_keys(self):
        path = urlsplit(self.settings["windows_install_url"]).path
        first_status, first, headers = self.request_with_headers("GET", path)
        second_status, second = self.request("GET", path)
        self.assertEqual((first_status, second_status), (200, 200))
        self.assertEqual(first, second)
        self.assertIn(b"request_id", first)
        self.assertNotIn(b"PRIVATE KEY", first)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.controller.records(), [])
        self.vault.assert_not_called()

    def test_windows_batch_download_uses_crlf_and_does_not_allocate_identity(self):
        path = urlsplit(self.settings["windows_setup_cmd_url"]).path
        status, batch, headers = self.request_with_headers("GET", path)
        self.assertEqual(status, 200)
        self.assertIn(b"@echo off\r\n", batch.lower())
        self.assertEqual(batch.count(b"\n"), batch.count(b"\r\n"))
        self.assertIn(b"powershell.exe", batch.lower())
        self.assertIn(b"-encodedcommand", batch.lower())
        self.assertEqual(headers["Content-Disposition"], 'attachment; filename="DeviceBridge-Setup.cmd"')
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.controller.records(), [])
        self.vault.assert_not_called()

    def test_windows_http_registration_returns_zip_and_reuses_identity(self):
        body = urlencode({"request_id": "be" * 16, "hostname": "Windows-HTTP-PC", "platform": "windows"})
        status, bundle, headers = self.request_with_headers(
            "POST", self.register_path, body, {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/zip")
        self.assertEqual(headers["Cache-Control"], "no-store")
        config = json.loads(self.windows_payload(bundle)["WindowsDeviceBridge/device.json"])
        self.assertFalse(config["AdminAccess"])
        repeated_status, repeated = self.register(
            request_id="be" * 16, hostname="Windows-HTTP-PC", extra={"platform": "windows"})
        self.assertEqual(repeated_status, 200)
        self.assertEqual(bundle, repeated)
        self.assertEqual(len(self.controller.records()), 1)
        self.assertEqual(bridge.platform_of(self.controller.records()[0]), "windows")

    def test_windows_http_vault_failure_does_not_disclose_zip_or_raw_error(self):
        with patch.object(self.controller, "vault_register", side_effect=bridge.BridgeError("TOP_SECRET")):
            status, body, headers = self.request_with_headers(
                "POST", self.register_path,
                urlencode({"request_id": "cd" * 16, "hostname": "vault-pc", "platform": "windows"}),
                {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 503)
        self.assertNotEqual(headers["Content-Type"], "application/zip")
        self.assertNotIn(b"TOP_SECRET", body)
        self.assertNotIn(b"PRIVATE KEY", body)
        row = self.controller.records()[0]
        status, bundle = self.register(request_id="cd" * 16, hostname="vault-pc", extra={"platform": "windows"})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.controller.records()), 1)
        self.assertEqual(row["name"], self.controller.records()[0]["name"])
        self.assertEqual(json.loads(self.windows_payload(bundle)["WindowsDeviceBridge/device.json"])["DeviceId"], row["name"])

    def test_http_request_cannot_switch_registered_platform(self):
        first_status, _ = self.register(request_id="bf" * 16, extra={"platform": "windows"})
        self.assertEqual(first_status, 200)
        changed_status, _ = self.register(request_id="bf" * 16, extra={"platform": "linux"})
        self.assertEqual(changed_status, 409)
        self.assertEqual(len(self.controller.records()), 1)
        self.assertEqual(bridge.platform_of(self.controller.records()[0]), "windows")

    def test_invalid_or_duplicate_platform_is_rejected_before_prepare(self):
        status, _ = self.register(extra={"platform": "darwin"})
        self.assertEqual(status, 400)
        body = urlencode({"request_id": "ca" * 16, "hostname": "http-pc", "platform": "windows"}) + "&platform=linux"
        status, _ = self.request("POST", self.register_path, body,
                                 {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 400)
        self.assertEqual(self.controller.records(), [])
        self.vault.assert_not_called()

    def test_empty_platform_is_rejected_before_prepare(self):
        status, _ = self.register(extra={"platform": ""})
        self.assertEqual(status, 400)
        self.assertEqual(self.controller.records(), [])
        self.vault.assert_not_called()

    def test_new_ordinary_capability_cannot_download_existing_admin_package(self):
        admin = bootstrap.configure(self.controller.state, "https://bridge.example.test/device-bridge", admin=True)
        admin_register = urlsplit(admin["windows_install_url"]).path.removesuffix("install.ps1") + "register"
        status, _ = self.register(request_id="da" * 16, path=admin_register, extra={"platform": "windows"})
        self.assertEqual(status, 200)
        rows = self.controller.records()
        self.assertTrue(rows[0]["admin_access"])
        ordinary = bootstrap.configure(self.controller.state, "https://bridge.example.test/device-bridge", admin=False)
        ordinary_register = urlsplit(ordinary["windows_install_url"]).path.removesuffix("install.ps1") + "register"
        status, body = self.register(request_id="da" * 16, path=ordinary_register, extra={"platform": "windows"})
        self.assertEqual(status, 409)
        self.assertFalse(body.startswith(b"PK\x03\x04"))
        self.assertNotIn(b"PRIVATE KEY", body)
        self.assertEqual(self.controller.records(), rows)

    def test_windows_capability_is_invalidated_by_rotation(self):
        old_windows_path = urlsplit(self.settings["windows_install_url"]).path
        changed = bootstrap.configure(self.controller.state, "https://bridge.example.test/device-bridge", rotate=True)
        old_status, _ = self.request("GET", old_windows_path)
        new_status, _ = self.request("GET", urlsplit(changed["windows_install_url"]).path)
        self.assertEqual(old_status, 404)
        self.assertEqual(new_status, 200)
        self.assertEqual(self.controller.records(), [])

    def test_wrong_credentials_have_no_registration_side_effect(self):
        wrong = self.register_path.replace(self.register_path.split("/")[-2], "invalid-credential")
        status, _ = self.register(path=wrong)
        self.assertGreaterEqual(status, 400)
        self.assertEqual(self.controller.records(), [])
        self.vault.assert_not_called()

    def test_unauthorized_requests_do_not_exhaust_registration_rate_limit(self):
        wrong = self.register_path.replace(self.register_path.split("/")[-2], "invalid-credential")
        for _ in range(bootstrap.RATE_LIMIT + 1):
            status, _ = self.register(path=wrong)
            self.assertGreaterEqual(status, 400)
        valid_status, _ = self.register()
        self.assertEqual(valid_status, 200)
        self.assertEqual(len(self.controller.records()), 1)

    def test_valid_http_registration_is_idempotent(self):
        first_status, first = self.register()
        second_status, second = self.register()
        self.assertEqual((first_status, second_status), (200, 200))
        self.assertEqual(first, second)
        self.assertEqual(len(self.controller.records()), 1)

    def test_token_rotation_invalidates_previous_get_and_post_urls(self):
        updated = bootstrap.configure(self.controller.state, "https://bridge.example.test/device-bridge", rotate=True)
        old_get, _ = self.request("GET", self.install_path)
        old_post, _ = self.register()
        new_get, _ = self.request("GET", urlsplit(updated["install_url"]).path)
        self.assertGreaterEqual(old_get, 400)
        self.assertGreaterEqual(old_post, 400)
        self.assertEqual(new_get, 200)
        self.assertEqual(self.controller.records(), [])

    def test_ordinary_install_command_cannot_enroll_admin_after_mode_change(self):
        ordinary_status, _ = self.request("GET", self.install_path)
        self.assertEqual(ordinary_status, 200)
        administrator = bootstrap.configure(
            self.controller.state, "https://bridge.example.test/device-bridge", admin=True)
        old_get, _ = self.request("GET", self.install_path)
        old_post, _ = self.register()
        self.assertGreaterEqual(old_get, 400)
        self.assertGreaterEqual(old_post, 400)
        self.assertEqual(self.controller.records(), [])
        new_register = urlsplit(administrator["install_url"]).path.removesuffix("install.sh") + "register"
        new_post, _ = self.register(path=new_register)
        self.assertEqual(new_post, 200)
        self.assertTrue(self.controller.records()[0]["admin_access"])

    def test_oversized_body_is_rejected_before_prepare(self):
        status, _ = self.request("POST", self.register_path, "x" * 4097,
                                 {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 413)
        self.assertEqual(self.controller.records(), [])

    def test_extra_fields_cannot_request_administrator_privileges(self):
        status, _ = self.register(extra={"admin": "true"})
        self.assertGreaterEqual(status, 400)
        self.assertEqual(self.controller.records(), [])

    def test_duplicate_fields_are_rejected_before_prepare(self):
        body = urlencode({"request_id": "8" * 32, "hostname": "http-laptop"}) + "&request_id=" + "9" * 32
        status, _ = self.request("POST", self.register_path, body,
                                 {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertGreaterEqual(status, 400)
        self.assertEqual(self.controller.records(), [])


class BootstrapShellTests(BootstrapFixture):
    """Exercise the actual bootstrap with only filesystem paths/network stubbed."""

    def setUp(self):
        super().setUp()
        self.pending = self.directory / "device-bootstrap"
        self.device_config = self.directory / "device-config"
        self.device_program = self.directory / "device-program"
        self.systemd = self.directory / "systemd"
        self.systemd.mkdir()
        self.installer = self.directory / "fake-onboarding.sh"
        self.log = self.directory / "registration.log"
        self.script = bootstrap.bootstrap_script(bootstrap.load_config(self.controller.state)).decode()
        for original, replacement in (
                ("/var/lib/device-bridge-bootstrap", self.pending),
                ("/etc/device-bridge", self.device_config),
                ("/opt/device-bridge", self.device_program),
                ("/run/systemd/system", self.systemd)):
            self.script = self.script.replace(original, str(replacement))

    def write_success_installer(self):
        self.installer.write_text(
            '#!/bin/bash\nset -eu\nmkdir -p -- "$BOOTSTRAP_TEST_CONFIG"\n'
            'printf "MANAGED_BY=DeviceBridge:v1\\n" > "$BOOTSTRAP_TEST_CONFIG/installed.env"\n'
            'printf "{}\\n" > "$BOOTSTRAP_TEST_CONFIG/device.json"\n')

    def run_bootstrap(self, uid="0", script=None):
        # Shell functions work even on a runner whose temporary storage is noexec.
        # stat ownership is simulated, allowing these isolated tests without root.
        prelude = r'''
id() { printf '%s\n' "$BOOTSTRAP_TEST_UID"; }
stat() {
    if [[ $1 == -c && $2 == %u ]]; then printf '0\n'; else command stat "$@"; fi
}
curl() {
    local output= request_id=
    while (( $# )); do
        case $1 in
            --output) output=$2; shift 2 ;;
            --data-urlencode)
                if [[ $2 == request_id=* ]]; then request_id=${2#request_id=}; fi
                shift 2 ;;
            *) shift ;;
        esac
    done
    printf '%s\n' "$request_id" >> "$BOOTSTRAP_TEST_LOG"
    command cat -- "$BOOTSTRAP_TEST_INSTALLER" > "$output"
}
'''
        env = dict(os.environ, BOOTSTRAP_TEST_UID=uid, BOOTSTRAP_TEST_CONFIG=str(self.device_config),
                   BOOTSTRAP_TEST_INSTALLER=str(self.installer), BOOTSTRAP_TEST_LOG=str(self.log))
        return subprocess.run(["bash", "-c", prelude + (self.script if script is None else script)],
                              capture_output=True, text=True, timeout=10, env=env)

    def test_unprivileged_execution_does_not_register_or_write_state(self):
        self.write_success_installer()
        result = self.run_bootstrap(uid="1000")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.pending.exists())

    def test_failed_installation_retains_identity_and_retry_cleans_private_download(self):
        self.installer.write_text("#!/bin/bash\nexit 17\n")
        failed = self.run_bootstrap()
        self.assertNotEqual(failed.returncode, 0, failed.stdout)
        request_id = (self.pending / "request-id").read_text().strip()
        self.assertRegex(request_id, r"^[a-f0-9]{32}$")
        self.assertEqual(list(self.pending.glob("onboarding.*.sh")), [])
        self.write_success_installer()
        successful = self.run_bootstrap()
        self.assertEqual(successful.returncode, 0, successful.stderr)
        self.assertEqual(self.log.read_text().splitlines(), [request_id, request_id])
        self.assertFalse(self.pending.exists())

    def test_download_that_exits_zero_without_installing_is_not_success(self):
        self.installer.write_text('#!/bin/bash\nmain() { :; }\n')
        result = self.run_bootstrap()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertTrue((self.pending / "request-id").is_file())
        self.assertEqual(list(self.pending.glob("onboarding.*.sh")), [])
        self.assertNotIn("DeviceBridge installed.", result.stdout)

    def test_partial_configuration_is_not_reported_as_completed_installation(self):
        self.device_config.mkdir()
        (self.device_config / "device.json").write_text("{}\n")
        self.installer.write_text("#!/bin/bash\nexit 17\n")
        result = self.run_bootstrap()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("already configured", result.stdout)

    def test_successful_installation_can_be_rerun_without_new_registration(self):
        self.write_success_installer()
        installed = self.run_bootstrap()
        self.assertEqual(installed.returncode, 0, installed.stderr)
        registrations = self.log.read_bytes()
        repeated = self.run_bootstrap()
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(self.log.read_bytes(), registrations)
        self.assertFalse(self.pending.exists())

    def test_truncated_bootstrap_does_not_register_or_change_device(self):
        self.write_success_installer()
        truncated = self.script.rsplit('\nmain "$@"', 1)[0]
        self.run_bootstrap(script=truncated)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.pending.exists())
        self.assertFalse(self.device_config.exists())

    def test_termination_cleans_private_download_and_preserves_retry_identity(self):
        self.installer.write_text('#!/bin/bash\nkill -TERM "$PPID"\nexit 1\n')
        result = self.run_bootstrap()
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertTrue((self.pending / "request-id").is_file())
        self.assertEqual(list(self.pending.glob("onboarding.*.sh")), [])


if __name__ == "__main__":
    unittest.main()
