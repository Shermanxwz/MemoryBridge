"""The optional discovery projection cannot expose keys or break device lifecycle operations."""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import bridge
import device_catalog as catalog


def record(name="windows-main", platform="windows", **changes):
    return {"name": name, "platform": platform, "enabled": True,
            "vault_alias": f"device-{name}-{platform}", "admin_access": True,
            "reverse_port": 23001, "private_key": "fixture-only", **changes}


class CatalogProjectionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="device-catalog-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.output = self.root / "catalog.json"

    def test_only_sanitized_projection_is_exported(self):
        source = [record(), record("linux-main", "linux", admin_access=False,
                                   host="private.example", known_hosts="PRIVATE-HOST-PIN")]
        result = catalog.build_catalog(source)
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["devices"], [
            {"device_name": "linux-main", "platform": "linux",
             "credential_alias": "device-linux-main-linux", "command_shell": "bash", "admin_access": False},
            {"device_name": "windows-main", "platform": "windows",
             "credential_alias": "device-windows-main-windows", "command_shell": "cmd.exe", "admin_access": True},
        ])
        serialized = json.dumps(result)
        for confidential in ("PRIVATE-KEY", "private.example", "PRIVATE-HOST-PIN", "reverse_port"):
            self.assertNotIn(confidential, serialized)
        catalog.write_catalog(self.output, result)
        self.assertEqual(catalog.read_catalog(self.output), result)
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o644)

    def test_disabled_unregistered_and_invalid_records_are_omitted(self):
        source = [record(enabled=False), record(enabled=1), record(vault_alias=None),
                  record(vault_alias="other-credential"), record(platform="darwin"),
                  record(admin_access=1), record(name="../escape"), record(name="a"),
                  record(name="x" * 33), record(name="UPPER"), None, []]
        self.assertEqual(catalog.build_catalog(source)["devices"], [])

    def test_duplicate_devices_fail_closed(self):
        with self.assertRaisesRegex(catalog.CatalogError, "catalog_invalid"):
            catalog.build_catalog([record(), record()])

    def test_reader_rejects_extra_fields_and_invalid_schema_values(self):
        original = catalog.build_catalog([record()])
        malformed = []
        for replacement in (None, [], {"schema_version": 1}):
            malformed.append(replacement)
        for key, value in (("schema_version", 2), ("schema_version", True),
                           ("generated_at", "2026-10-30T23:00:00"),
                           ("generated_at", "2026-10-30T23:00:00+08:00"),
                           ("generated_at", "not-a-date"), ("devices", {})):
            changed = copy.deepcopy(original)
            changed[key] = value
            malformed.append(changed)
        changed = copy.deepcopy(original)
        changed["private_key"] = "DO-NOT-ECHO"
        malformed.append(changed)
        for key, value in (("private_key", "DO-NOT-ECHO"), ("command_shell", "powershell"),
                           ("platform", "darwin"), ("credential_alias", "other-credential"),
                           ("admin_access", "true")):
            changed = copy.deepcopy(original)
            changed["devices"][0][key] = value
            malformed.append(changed)
        changed = copy.deepcopy(original)
        changed["devices"].append(changed["devices"][0])
        malformed.append(changed)
        for value in malformed:
            with self.subTest(value=value):
                self.output.write_text(json.dumps(value))
                with self.assertRaisesRegex(catalog.CatalogError, "^catalog_invalid$"):
                    catalog.read_catalog(self.output)

    def test_reader_rejects_bad_json_duplicate_fields_and_oversized_files(self):
        for raw in (b"not-json-SECRET", b"\xff", b'{"schema_version":1,"schema_version":1}'):
            self.output.write_bytes(raw)
            with self.assertRaisesRegex(catalog.CatalogError, "^catalog_invalid$"):
                catalog.read_catalog(self.output)
        self.output.write_bytes(b" " * (catalog.MAX_CATALOG_BYTES + 1))
        with self.assertRaisesRegex(catalog.CatalogError, "^catalog_too_large$"):
            catalog.read_catalog(self.output)

    def test_reader_and_writer_refuse_symlink_file_or_parent(self):
        target = self.root / "target.json"
        target.write_text("KEEP ORIGINAL")
        self.output.symlink_to(target)
        for operation in (lambda: catalog.read_catalog(self.output),
                          lambda: catalog.write_catalog(self.output, catalog.build_catalog([]))):
            with self.assertRaisesRegex(catalog.CatalogError, "^catalog_unavailable$"):
                operation()
        self.assertFalse(catalog.invalidate_catalog(self.output))
        self.assertEqual(target.read_text(), "KEEP ORIGINAL")
        link = self.root / "linked-parent"
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(catalog.CatalogError, "^catalog_unavailable$"):
            catalog.read_catalog(link / "target.json")
        with self.assertRaisesRegex(catalog.CatalogError, "^catalog_unavailable$"):
            catalog.write_catalog(link / "catalog.json", catalog.build_catalog([]))

    def test_reader_rejects_special_files_and_missing_catalog(self):
        with self.assertRaisesRegex(catalog.CatalogError, "^catalog_unavailable$"):
            catalog.read_catalog(self.output)
        os.mkfifo(self.output)
        with self.assertRaisesRegex(catalog.CatalogError, "^catalog_unavailable$"):
            catalog.read_catalog(self.output)

    def test_reader_sees_only_complete_snapshots_during_replacement(self):
        old = catalog.build_catalog([record()])
        new = catalog.build_catalog([record("linux-main", "linux")])
        catalog.write_catalog(self.output, old)
        errors = []
        completed = threading.Event()

        def read_repeatedly():
            while not completed.is_set():
                try:
                    if catalog.read_catalog(self.output) not in (old, new):
                        errors.append("partial snapshot")
                except Exception as error:
                    errors.append(type(error).__name__)

        reader = threading.Thread(target=read_repeatedly)
        reader.start()
        try:
            for count in range(12):
                catalog.write_catalog(self.output, new if count % 2 else old)
        finally:
            completed.set()
            reader.join(timeout=5)
        self.assertFalse(reader.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(list(self.root.glob(".device-catalog-*.tmp")), [])

    def test_failed_atomic_replacement_does_not_leave_temporary_files(self):
        old = catalog.build_catalog([record()])
        catalog.write_catalog(self.output, old)
        with patch.object(catalog.os, "replace", side_effect=OSError("PRIVATE FAILURE DETAIL")):
            with self.assertRaisesRegex(catalog.CatalogError, "^catalog_unavailable$"):
                catalog.write_catalog(self.output, catalog.build_catalog([]))
        self.assertEqual(catalog.read_catalog(self.output), old)
        self.assertEqual(list(self.root.glob(".device-catalog-*.tmp")), [])


class ControllerCatalogTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="device-controller-catalog-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.controller = bridge.Controller(self.root / "state")
        self.controller.state.mkdir()
        self.output_dir = self.root / "discovery"
        self.output_dir.mkdir(mode=0o750)
        self.output = self.output_dir / "catalog.json"
        bridge.write_private(self.controller.state / "mcp-export.json", json.dumps({"output": str(self.output)}))
        self.authorization = self.root / "authorized_keys"
        self.authorization.write_text("")
        self.pin = bridge.make_key(self.root / "relay.key")
        bridge.write_private(self.controller.state / "relay.json", json.dumps({
            "relay_host": "relay.example.test", "relay_port": 22, "relay_user": "wdb-relay",
            "relay_host_key": self.pin, "authorized_keys": str(self.authorization),
        }))

    def prepare(self):
        self.controller.prepare("windows-main", self.root / "onboarding.zip", None, True)

    def register(self):
        with patch.object(bridge, "run", return_value=""):
            self.controller.vault_register("windows-main")

    def test_prepare_register_unregister_and_forget_refresh_catalog(self):
        self.prepare()
        self.assertEqual(catalog.read_catalog(self.output)["devices"], [])
        self.register()
        self.assertEqual(catalog.read_catalog(self.output)["devices"][0]["device_name"], "windows-main")
        with patch.object(bridge.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            self.controller.vault_unregister("windows-main")
        self.assertEqual(catalog.read_catalog(self.output)["devices"], [])
        row = self.controller.record("windows-main")
        row["enabled"] = False
        self.controller.save(row)
        before = self.output.stat().st_ino
        with patch.object(bridge.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            self.controller.forget("windows-main")
        self.assertNotEqual(self.output.stat().st_ino, before)
        self.assertEqual(self.controller.records(), [])

    def test_revoke_updates_catalog_before_other_revocation_steps(self):
        self.prepare()
        self.register()
        with patch.object(self.controller, "grants", side_effect=bridge.BridgeError("test grant failure")):
            with self.assertRaises(bridge.BridgeError):
                self.controller.revoke("windows-main")
        self.assertFalse(self.controller.record("windows-main")["enabled"])
        self.assertEqual(catalog.read_catalog(self.output)["devices"], [])

    def test_export_failure_withdraws_stale_catalog_and_cannot_undo_revoke(self):
        self.prepare()
        self.register()
        stderr = io.StringIO()
        with patch.object(catalog, "write_catalog", side_effect=OSError("DO-NOT-ECHO-SECRET")), \
                patch.object(bridge, "run", return_value=""), \
                patch.object(bridge.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                contextlib.redirect_stderr(stderr):
            result = self.controller.revoke("windows-main")
        self.assertTrue(result["future_connections_revoked"])
        self.assertFalse(self.controller.record("windows-main")["enabled"])
        self.assertFalse(self.output.exists())
        self.assertIn("catalog export failed", stderr.getvalue())
        self.assertNotIn("DO-NOT-ECHO-SECRET", stderr.getvalue())

    def test_revoke_with_removed_config_withdraws_remembered_catalog(self):
        self.prepare()
        self.register()
        receipt = self.controller.state / "mcp-export-destination.json"
        self.assertEqual(json.loads(receipt.read_text()), {"output": str(self.output)})
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        (self.controller.state / "mcp-export.json").unlink()
        with patch.object(bridge, "run", return_value=""), \
                patch.object(bridge.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            self.controller.revoke("windows-main")
        self.assertFalse(self.output.exists())
        self.assertFalse(self.controller.record("windows-main")["enabled"])
        with patch.object(self.controller, "records", side_effect=AssertionError("export is disabled")):
            self.assertFalse(self.controller.publish_mcp_catalog()["catalog_enabled"])

    def test_revoke_with_corrupt_or_symlink_config_withdraws_remembered_catalog(self):
        self.prepare()
        self.register()
        config = self.controller.state / "mcp-export.json"
        for symlink in (False, True):
            with self.subTest(symlink=symlink):
                catalog.write_catalog(self.output, catalog.build_catalog([record()]))
                config.unlink()
                if symlink:
                    target = self.root / "secret-config"
                    target.write_text("DO-NOT-ECHO-SECRET")
                    config.symlink_to(target)
                else:
                    config.write_text("DO-NOT-ECHO-SECRET")
                stderr = io.StringIO()
                with patch.object(bridge, "run", return_value=""), \
                        patch.object(bridge.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
                        contextlib.redirect_stderr(stderr):
                    self.controller.revoke("windows-main")
                self.assertFalse(self.output.exists())
                self.assertFalse(self.controller.record("windows-main")["enabled"])
                self.assertIn("stale catalog withdrawn", stderr.getvalue())
                self.assertNotIn("DO-NOT-ECHO-SECRET", stderr.getvalue())
                if symlink:
                    self.assertEqual(target.read_text(), "DO-NOT-ECHO-SECRET")

    def test_destination_change_withdraws_old_catalog_and_remembers_new_one(self):
        self.prepare()
        self.register()
        other_directory = self.root / "other-discovery"
        other_directory.mkdir(mode=0o750)
        replacement = other_directory / "catalog.json"
        bridge.write_private(self.controller.state / "mcp-export.json", json.dumps({"output": str(replacement)}))
        self.assertTrue(self.controller.publish_mcp_catalog()["ok"])
        self.assertFalse(self.output.exists())
        self.assertEqual(len(catalog.read_catalog(replacement)["devices"]), 1)
        self.assertEqual(catalog.remembered_output(self.controller.state), replacement)
        (self.controller.state / "mcp-export.json").unlink()
        self.controller.publish_mcp_catalog()
        self.assertFalse(replacement.exists())

    def test_failed_destination_receipt_prevents_publication_without_breaking_prepare(self):
        original_write = catalog._write_atomic

        def fail_receipt(path, raw, mode):
            if path.name == "mcp-export-destination.json":
                raise OSError("PRIVATE RECEIPT FAILURE")
            original_write(path, raw, mode)

        stderr = io.StringIO()
        with patch.object(catalog, "_write_atomic", side_effect=fail_receipt), \
                contextlib.redirect_stderr(stderr):
            self.prepare()
        self.assertTrue(self.controller.record("windows-main")["enabled"])
        self.assertFalse(self.output.exists())
        self.assertNotIn("PRIVATE RECEIPT FAILURE", stderr.getvalue())

    def test_corrupt_receipt_still_withdraws_known_configured_catalog(self):
        self.prepare()
        self.register()
        (self.controller.state / "mcp-export-destination.json").write_text("DO-NOT-ECHO-SECRET")
        with contextlib.redirect_stderr(io.StringIO()):
            result = self.controller.publish_mcp_catalog()
        self.assertFalse(result["ok"])
        self.assertFalse(self.output.exists())

    def test_export_failure_does_not_disable_successful_prepare(self):
        with patch.object(catalog, "write_catalog", side_effect=OSError("disk failure")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.prepare()
        self.assertTrue(self.controller.record("windows-main")["enabled"])
        self.assertTrue((self.root / "onboarding.zip").exists())

    def test_prepare_failure_publishes_disabled_state(self):
        with patch.object(self.controller, "grants", side_effect=bridge.BridgeError("test grant failure")):
            with self.assertRaises(bridge.BridgeError):
                self.prepare()
        self.assertFalse(self.controller.record("windows-main")["enabled"])
        self.assertEqual(catalog.read_catalog(self.output)["devices"], [])

    def test_bad_source_record_withdraws_catalog_without_echoing_contents(self):
        self.prepare()
        self.register()
        (self.controller.state / "devices/windows-main/record.json").write_text("DO-NOT-ECHO-SECRET")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = self.controller.publish_mcp_catalog()
        self.assertFalse(result["ok"])
        self.assertFalse(self.output.exists())
        self.assertNotIn("DO-NOT-ECHO-SECRET", stderr.getvalue())

    def test_export_is_optional_and_unconfigured_cli_fails_clearly(self):
        (self.controller.state / "mcp-export.json").unlink()
        with patch.object(catalog, "write_catalog", side_effect=AssertionError("must not run")):
            self.prepare()
        self.assertFalse(self.output.exists())
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            status = bridge.main(["--state-dir", str(self.controller.state), "export-mcp-catalog"])
        self.assertEqual(status, 1)
        self.assertIn("not configured", stderr.getvalue())

    def test_explicit_cli_exports_initial_catalog(self):
        self.prepare()
        self.register()
        self.output.unlink()
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            status = bridge.main(["--state-dir", str(self.controller.state), "export-mcp-catalog"])
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(stdout.getvalue())["device_count"], 1)
        self.assertEqual(len(catalog.read_catalog(self.output)["devices"]), 1)

    def test_unsafe_export_configuration_is_rejected(self):
        config = self.controller.state / "mcp-export.json"
        for value in ({"output": "relative/catalog.json"}, {"output": "/etc/passwd"},
                      {"output": str(self.controller.state / "catalog.json")},
                      {"output": str(self.output), "extra": "invalid"}):
            with self.subTest(value=value):
                bridge.write_private(config, json.dumps(value))
                with self.assertRaisesRegex(catalog.CatalogError, "catalog_invalid"):
                    catalog.configured_output(self.controller.state)
        config.unlink()
        target = self.root / "private-config.json"
        target.write_text(json.dumps({"output": str(self.output)}))
        config.symlink_to(target)
        with self.assertRaisesRegex(catalog.CatalogError, "catalog_unavailable"):
            catalog.configured_output(self.controller.state)


if __name__ == "__main__":
    unittest.main()
