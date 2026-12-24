"""Local output safety is checked before touching the shared OAuth realm."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


MODULE_PATH = Path(__file__).resolve().parents[1] / "deploy" / "provision-mcp-auth.py"
SPEC = importlib.util.spec_from_file_location("device_mcp_provision", MODULE_PATH)
provision = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(provision)


@unittest.skipUnless(os.name == "posix", "Provisioning path safety uses POSIX directory descriptors")
class ProvisionOutputSafetyTests(unittest.TestCase):
    def setUp(self):
        # Use the trusted checkout rather than globally writable /tmp: the
        # provisioner deliberately refuses writable ancestors of secret output.
        temporary = tempfile.TemporaryDirectory(prefix=".mcp-output-test-", dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.output = self.root / "runtime" / "config.json"

    def test_preflight_creates_private_parent_and_atomic_write_keeps_secret_permissions(self):
        provision.validate_output_destination(self.output)
        self.assertEqual(self.output.parent.stat().st_mode & 0o777, 0o700)
        self.assertFalse(self.output.exists())
        provision.private_json(self.output, {"secret": "first-test-secret"})
        first_inode = self.output.stat().st_ino
        provision.private_json(self.output, {"secret": "replacement-test-secret"})
        self.assertEqual(json.loads(self.output.read_text()), {"secret": "replacement-test-secret"})
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.output.stat().st_uid, os.geteuid())
        self.assertNotEqual(self.output.stat().st_ino, first_inode)
        self.assertEqual(list(self.output.parent.glob(".config-*")), [])

    def test_relative_and_parent_traversal_paths_are_rejected(self):
        for path in ("relative/config.json", self.root / "missing" / ".." / "config.json", Path("/")):
            with self.subTest(path=path), self.assertRaises(ValueError):
                provision.validate_output_destination(path)
        self.assertFalse((self.root / "missing").exists())

    def test_every_ancestor_is_checked_for_symlinks(self):
        destination = self.root / "real" / "inside"
        destination.mkdir(mode=0o700, parents=True)
        link = self.root / "linked"
        link.symlink_to(destination.parent, target_is_directory=True)
        # The direct parent is not a symlink; only its ancestor is one.
        linked_output = link / "inside" / "config.json"
        self.assertFalse(linked_output.parent.is_symlink())
        for operation in (lambda: provision.validate_output_destination(linked_output),
                          lambda: provision.private_json(linked_output, {"secret": "never-written"})):
            with self.assertRaises((OSError, ValueError)):
                operation()
        self.assertFalse((destination / "config.json").exists())

    def test_symlink_destination_is_rejected_without_touching_target(self):
        target = self.root / "target.json"
        target.write_text("keep this original")
        target.chmod(0o600)
        self.output.parent.mkdir(mode=0o700)
        self.output.symlink_to(target)
        for operation in (lambda: provision.validate_output_destination(self.output),
                          lambda: provision.private_json(self.output, {"secret": "never-written"})):
            with self.assertRaises(ValueError):
                operation()
        self.assertEqual(target.read_text(), "keep this original")
        self.assertTrue(self.output.is_symlink())

    def test_writable_ancestor_and_parent_are_rejected(self):
        outer = self.root / "outer"
        inner = outer / "inner"
        inner.mkdir(mode=0o700, parents=True)
        for insecure in (outer, inner):
            for mode in (0o770, 0o777):
                with self.subTest(insecure=insecure, mode=mode):
                    insecure.chmod(mode)
                    try:
                        with self.assertRaises(ValueError):
                            provision.validate_output_destination(inner / "config.json")
                    finally:
                        insecure.chmod(0o700)

    def test_foreign_owned_parent_is_rejected(self):
        self.output.parent.mkdir(mode=0o700)
        target_inode = self.output.parent.stat().st_ino
        actual_fstat = os.fstat

        def foreign_owner(descriptor):
            info = actual_fstat(descriptor)
            if info.st_ino == target_inode:
                values = list(info)
                values[4] = os.geteuid() + 10000
                return os.stat_result(values)
            return info

        with patch.object(provision.os, "fstat", side_effect=foreign_owner), self.assertRaises(ValueError):
            provision.validate_output_destination(self.output)

    def test_unsafe_existing_file_or_special_file_is_rejected(self):
        self.output.parent.mkdir(mode=0o700)
        self.output.write_text("keep this original")
        for mode in (0o644, 0o640, 0o622):
            self.output.chmod(mode)
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                provision.validate_output_destination(self.output)
        self.assertEqual(self.output.read_text(), "keep this original")
        self.output.unlink()
        os.mkfifo(self.output, 0o600)
        with self.assertRaises(ValueError):
            provision.validate_output_destination(self.output)

    def test_failed_replacement_preserves_original_and_removes_only_own_temporary_file(self):
        provision.private_json(self.output, {"secret": "original"})
        with patch.object(provision.os, "replace", side_effect=OSError("simulated failure")):
            with self.assertRaises(OSError):
                provision.private_json(self.output, {"secret": "replacement"})
        self.assertEqual(json.loads(self.output.read_text()), {"secret": "original"})
        self.assertEqual(list(self.output.parent.glob(".config-*")), [])

    def test_unsafe_destination_fails_before_any_oauth_or_container_access(self):
        with patch.object(provision, "container_env") as environment, \
                patch.object(provision, "admin_token") as token, \
                patch.object(provision, "request") as request, self.assertRaises(ValueError):
            provision.provision("https://devices.example.test/device-bridge/mcp", "relative/config.json")
        environment.assert_not_called()
        token.assert_not_called()
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
