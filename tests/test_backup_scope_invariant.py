"""Protected raw upload authorization cannot be disabled by missing settings."""
import hashlib
import json
import os
import unittest
from contextlib import ExitStack
from unittest.mock import patch

import test_backup_integrity as common

backup = common.backup


class ScopeInvariantTests(unittest.TestCase):
    setUp = common.CloudTests.setUp
    qdrant = common.CloudTests.qdrant
    download = common.CloudTests.download
    upload = common.CloudTests.upload
    checksum = common.CloudTests.checksum
    move = common.CloudTests.move

    def policy(self):
        path = self.root / 'scope-policy.json'
        path.write_text(json.dumps({'schema': 1, 'collection': 'memorybridge_raw',
                                    'allowed_transcript_points': {}}))
        return str(path), hashlib.sha256(path.read_bytes()).hexdigest()

    def assert_raw_preflight_blocked(self, module=backup):
        existing = self.stage / 'earlier-failed.snapshot'
        existing.write_bytes(b'previous evidence')
        before = {p: p.read_bytes() for p in self.stage.iterdir()}
        with ExitStack() as stack:
            calls = [stack.enter_context(patch.object(module, name)) for name in (
                'age_recipient', 'ensure_remote_dir', 'qdrant_json', 'qdrant_download',
                'verify_upload_scope', 'encrypt_snapshot', 'publish_file', 'publish_bytes')]
            with self.assertRaises(module.BackupScopeBlocked):
                module.backup_collection('memorybridge_raw')
            for call in calls:
                call.assert_not_called()
        self.assertEqual({p: p.read_bytes() for p in self.stage.iterdir()}, before)
        self.assertFalse(self.remote)

    def test_missing_path_hash_or_both_cannot_opt_out_of_protected_raw(self):
        path, digest = self.policy()
        for configured_path, configured_hash in (('', digest), (path, ''), ('', '')):
            with self.subTest(path=bool(configured_path), digest=bool(configured_hash)), \
                 patch.object(backup, 'UPLOAD_SCOPE_POLICY', configured_path), \
                 patch.object(backup, 'UPLOAD_SCOPE_POLICY_SHA256', configured_hash), \
                 patch.object(backup, 'ENCRYPTION', 'age'):
                self.assert_raw_preflight_blocked()

    def test_explicit_or_empty_encryption_downgrade_is_blocked_before_any_io(self):
        path, digest = self.policy()
        for encryption in ('none', '', 'unknown'):
            with self.subTest(encryption=encryption), \
                 patch.object(backup, 'UPLOAD_SCOPE_POLICY', path), \
                 patch.object(backup, 'UPLOAD_SCOPE_POLICY_SHA256', digest), \
                 patch.object(backup, 'ENCRYPTION', encryption):
                self.assert_raw_preflight_blocked()

    def test_wrong_hash_missing_file_or_malformed_policy_is_blocked(self):
        path, digest = self.policy()
        invalid = self.root / 'invalid-policy.json'
        invalid.write_text('{}')
        invalid_digest = hashlib.sha256(invalid.read_bytes()).hexdigest()
        for configured_path, configured_hash in ((path, '0' * 64), (path, 'invalid'),
                                                 (path + '.missing', digest),
                                                 (str(invalid), invalid_digest)):
            with self.subTest(path=configured_path, digest=configured_hash), \
                 patch.object(backup, 'UPLOAD_SCOPE_POLICY', configured_path), \
                 patch.object(backup, 'UPLOAD_SCOPE_POLICY_SHA256', configured_hash), \
                 patch.object(backup, 'ENCRYPTION', 'age'):
                self.assert_raw_preflight_blocked()

    def test_omitting_actual_environment_settings_does_not_disable_guard(self):
        path, digest = self.policy()
        # Reload module defaults, not only patched globals, to catch regressions
        # where an unset encryption/policy environment field silently opts out.
        for env in ({}, {'MEMORYBRIDGE_BACKUP_UPLOAD_SCOPE_POLICY': path,
                         'MEMORYBRIDGE_BACKUP_UPLOAD_SCOPE_POLICY_SHA256': digest}):
            with self.subTest(keys=sorted(env)), patch.dict(os.environ, env, clear=True):
                module = common.load_script('memorybridge_cloud_backup')
                self.assert_raw_preflight_blocked(module)

    def test_valid_pinned_policy_and_age_are_required_and_sufficient_for_preflight(self):
        path, digest = self.policy()
        with patch.object(backup, 'UPLOAD_SCOPE_POLICY', path), \
             patch.object(backup, 'UPLOAD_SCOPE_POLICY_SHA256', digest), \
             patch.object(backup, 'ENCRYPTION', 'age'):
            self.assertEqual(str(backup.prepare_upload_scope('memorybridge_raw')), path)

    def test_protected_raw_direct_verifier_call_cannot_skip_policy(self):
        with self.assertRaises(backup.BackupScopeBlocked):
            backup.verify_upload_scope(self.stage / 'unused.snapshot', 'memorybridge_raw', None, 'a' * 64)
        self.assertIsNone(backup.verify_upload_scope(self.stage / 'unused.snapshot', 'fixture_raw', None,
                                                     'a' * 64))

    def test_generic_meta_and_legacy_collections_keep_legacy_behavior(self):
        with patch.object(backup, 'UPLOAD_SCOPE_POLICY', ''), \
             patch.object(backup, 'UPLOAD_SCOPE_POLICY_SHA256', ''), \
             patch.object(backup, 'ENCRYPTION', 'none'):
            for collection in ('fixture_raw', 'memorybridge_meta', 'legacy_memory'):
                with self.subTest(collection=collection):
                    self.assertIsNone(backup.prepare_upload_scope(collection))
                    result = backup.backup_collection(collection)
                    manifest = json.loads(self.remote[result['manifest_path']])
                    self.assertEqual(manifest['schema'], 2)
                    self.assertNotIn('encryption', manifest)
                    self.assertEqual(self.remote[result['remote_path']], self.data)

    def test_missing_raw_configuration_is_failed_scope_review_not_retry_or_success(self):
        common.publish('memorybridge', ok=True, evidence=common.evidence(), directory=backup.STATUS_DIR)
        before = json.loads((backup.STATUS_DIR / 'memorybridge.json').read_text())['last_success']
        with patch.object(backup, 'UPLOAD_SCOPE_POLICY', ''), \
             patch.object(backup, 'UPLOAD_SCOPE_POLICY_SHA256', ''), \
             patch.object(backup, 'ENCRYPTION', 'none'), \
             patch.object(backup, 'COLLECTIONS', ('memorybridge_raw',)):
            self.assertEqual(backup.main(), 78)
        current = json.loads((backup.STATUS_DIR / 'memorybridge.json').read_text())
        self.assertEqual(current['status'], 'failed')
        self.assertEqual(current['last_success'], before)
        self.assertEqual(current['attempt_evidence']['failures']['memorybridge_raw'], 'upload_scope_blocked')
        self.assertEqual(current['attempt_evidence']['retry_policy']['state'], 'scope_requires_review_or_recheck')
        self.assertFalse(any(method in ('POST', 'DELETE') for method, _ in self.qdrant_calls))
        self.assertFalse(self.remote)
