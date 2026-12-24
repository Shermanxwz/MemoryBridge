"""Offline retry-policy regressions: no Docker, production, network or model use."""
import configparser
import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import test_backup_encryption as encrypted
import test_backup_integrity as common

backup = common.backup
status_script = common.status_script


class RetryPolicyTests(unittest.TestCase):
    setUp = encrypted.EncryptionTests.setUp
    qdrant = encrypted.EncryptionTests.qdrant
    download = encrypted.EncryptionTests.download
    upload = encrypted.EncryptionTests.upload
    checksum = encrypted.EncryptionTests.checksum
    move = encrypted.EncryptionTests.move
    file_command = encrypted.EncryptionTests.file_command
    configure_policy = encrypted.EncryptionTests.configure_policy

    def seed_last_good(self):
        common.publish('memorybridge', ok=True, evidence=common.evidence(), directory=backup.STATUS_DIR)
        return self.receipt()['last_success']

    def receipt(self):
        return json.loads((backup.STATUS_DIR / 'memorybridge.json').read_text())

    def test_scope_block_dominates_mixed_failures_in_both_orders(self):
        for failures in ({'raw': 'upload_scope_blocked', 'meta': 'backup_failed'},
                         {'meta': 'backup_failed', 'raw': 'upload_scope_blocked'},
                         {'raw': 'upload_scope_blocked', 'meta': 'collection_missing'}):
            policy = backup.failure_retry_policy(failures)
            self.assertEqual(policy['exit_status'], 78)
            self.assertFalse(policy['automatic_retry_allowed'])
            self.assertEqual(policy['state'], 'scope_requires_review_or_recheck')

    def test_pure_non_scope_failures_keep_normal_retry(self):
        for failures in ({}, {'raw': 'backup_failed'}, {'meta': 'collection_missing'}):
            policy = backup.failure_retry_policy(failures)
            self.assertEqual(policy['exit_status'], 1)
            self.assertTrue(policy['automatic_retry_allowed'])

    def test_mixed_run_preserves_last_good_and_all_failed_local_evidence(self):
        self.configure_policy()
        previous = self.seed_last_good()
        module = types.SimpleNamespace(verify_snapshot_scope=lambda *args: {'ok': False})
        original = self.download
        def interrupted(collection, name, path, **kwargs):
            original(collection, name, path, **kwargs)
            if collection == 'memorybridge_meta':
                raise backup.BackupError('transient download failure')
        with patch.dict(sys.modules, {'memorybridge.snapshot_scope': module}), \
             patch.object(backup, 'qdrant_download', interrupted), \
             patch.object(backup, 'CLEANUP_VERIFIED', True), \
             patch.object(backup, 'PRUNE_REMOTE', True), \
             patch.object(backup, 'cleanup_completed_set') as cleanup:
            for order in (('memorybridge_raw', 'memorybridge_meta'),
                          ('memorybridge_meta', 'memorybridge_raw')):
                with patch.object(backup, 'COLLECTIONS', order):
                    self.assertEqual(backup.main(), 78)
            cleanup.assert_not_called()
        current = self.receipt()
        self.assertEqual(current['status'], 'failed')
        self.assertEqual(current['last_success'], previous)
        attempt = current['attempt_evidence']
        self.assertEqual(attempt['failures'], {'memorybridge_raw': 'upload_scope_blocked',
                                              'memorybridge_meta': 'backup_failed'})
        self.assertEqual(attempt['retry_policy']['exit_status'], 78)
        self.assertFalse(self.remote)
        self.assertFalse(self.crypto)
        self.assertEqual(len(list(self.stage.glob('memorybridge_raw--*'))), 2)
        self.assertEqual(len(list(self.stage.glob('memorybridge_meta--*'))), 2)
        self.assertFalse(any(method == 'DELETE' for method, _ in self.qdrant_calls))

    def test_transient_run_returns_one_without_erasing_last_good(self):
        previous = self.seed_last_good()
        def fail(*args, **kwargs):
            raise backup.BackupError('transient network failure')
        with patch.object(backup, 'backup_collection', fail):
            self.assertEqual(backup.main(), 1)
        self.assertEqual(self.receipt()['last_success'], previous)
        self.assertTrue(self.receipt()['attempt_evidence']['retry_policy']['automatic_retry_allowed'])

    def test_scope_unknown_is_conservatively_rechecked_later(self):
        self.configure_policy()
        def unavailable(*args):
            raise TimeoutError('isolated verifier unavailable')
        module = types.SimpleNamespace(verify_snapshot_scope=unavailable)
        with patch.dict(sys.modules, {'memorybridge.snapshot_scope': module}), \
             patch.object(backup, 'COLLECTIONS', ('memorybridge_raw',)):
            self.assertEqual(backup.main(), 78)
        self.assertEqual(self.receipt()['attempt_evidence']['retry_policy']['state'],
                         'scope_requires_review_or_recheck')
        self.assertFalse(self.remote)
        self.assertTrue(list(self.stage.glob('memorybridge_raw--*')))

    def test_scope_receipt_io_failure_cannot_reenable_fast_retry(self):
        self.configure_policy()
        module = types.SimpleNamespace(verify_snapshot_scope=lambda *args: {'ok': False})
        with patch.dict(sys.modules, {'memorybridge.snapshot_scope': module}), \
             patch.object(backup, 'COLLECTIONS', ('memorybridge_raw',)), \
             patch.object(backup, 'publish', side_effect=OSError('no space for receipt')):
            self.assertEqual(backup.main(), 78)
        self.assertTrue(list(self.stage.glob('memorybridge_raw--*')))
        self.assertFalse(self.remote)

    def test_later_invocation_rechecks_without_latch_and_preserves_earlier_snapshot(self):
        self.configure_policy()
        module = types.SimpleNamespace(verify_snapshot_scope=lambda *args: {'ok': False})
        with patch.dict(sys.modules, {'memorybridge.snapshot_scope': module}), \
             patch.object(backup, 'COLLECTIONS', ('memorybridge_raw',)):
            self.assertEqual(backup.main(), 78)
            old_files = {path: path.read_bytes() for path in self.stage.iterdir() if path.is_file()}
            module.verify_snapshot_scope = lambda *args: {
                'ok': True, 'snapshot_sha256': self.metadata['checksum'],
                'policy_sha256': backup.UPLOAD_SCOPE_POLICY_SHA256}
            self.metadata['name'] = 'fresh-daily.snapshot'
            self.assertEqual(backup.main(), 0)
        self.assertTrue(self.remote)
        for path, value in old_files.items():
            self.assertEqual(path.read_bytes(), value)
        self.assertEqual(self.receipt()['status'], 'success')
        self.assertFalse(any(method == 'DELETE' for method, _ in self.qdrant_calls))

    def test_service_stop_preserves_only_same_invocation_scope_receipt(self):
        self.configure_policy()
        previous = self.seed_last_good()
        module = types.SimpleNamespace(verify_snapshot_scope=lambda *args: {'ok': False})
        env = {'SERVICE_RESULT': 'exit-code', 'EXIT_CODE': 'exited', 'EXIT_STATUS': '78',
               'INVOCATION_ID': 'exact-current-service-invocation'}
        with patch.dict(os.environ, env), \
             patch.dict(sys.modules, {'memorybridge.snapshot_scope': module}), \
             patch.object(backup, 'COLLECTIONS', ('memorybridge_raw',)):
            self.assertEqual(backup.main(), 78)
            before = (backup.STATUS_DIR / 'memorybridge.json').read_bytes()
            status_script.mark_if_failed('memorybridge', backup.STATUS_DIR)
            self.assertEqual((backup.STATUS_DIR / 'memorybridge.json').read_bytes(), before)
        self.assertEqual(self.receipt()['last_success'], previous)

    def test_service_stop_with_stale_receipt_marks_scope_without_copying_stale_details(self):
        previous = self.seed_last_good()
        common.publish('memorybridge', ok=False, directory=backup.STATUS_DIR,
                       evidence={'service_invocation_id': 'old-invocation',
                                 'retry_policy': {'exit_status': 78}, 'failures': {'stale': 'old'}})
        env = {'SERVICE_RESULT': 'exit-code', 'EXIT_CODE': 'exited', 'EXIT_STATUS': '78',
               'INVOCATION_ID': 'new-invocation'}
        with patch.dict(os.environ, env):
            status_script.mark_if_failed('memorybridge', backup.STATUS_DIR)
        current = self.receipt()
        self.assertEqual(current['status'], 'failed')
        self.assertEqual(current['last_success'], previous)
        self.assertNotIn('failures', current['attempt_evidence'])
        self.assertEqual(current['attempt_evidence']['retry_policy']['exit_status'], 78)

    def test_other_jobs_exit_78_is_not_misclassified_as_scope_failure(self):
        env = {'SERVICE_RESULT': 'exit-code', 'EXIT_CODE': 'exited', 'EXIT_STATUS': '78'}
        with patch.dict(os.environ, env):
            status_script.mark_if_failed('legacy', backup.STATUS_DIR)
        value = json.loads((backup.STATUS_DIR / 'legacy.json').read_text())
        self.assertEqual(value['status'], 'failed')
        self.assertNotIn('attempt_evidence', value)

    def test_service_stop_rejects_unsafe_job_before_receipt_read(self):
        with patch.object(status_script, 'read_receipt') as read:
            with self.assertRaises(ValueError):
                status_script.mark_if_failed('../outside', backup.STATUS_DIR)
            read.assert_not_called()

    def test_service_stop_transient_and_success_paths_unchanged(self):
        previous = self.seed_last_good()
        env = {'SERVICE_RESULT': 'success', 'EXIT_CODE': 'exited', 'EXIT_STATUS': '0'}
        with patch.dict(os.environ, env):
            status_script.mark_if_failed('memorybridge', backup.STATUS_DIR)
        self.assertEqual(self.receipt()['status'], 'success')
        env.update(SERVICE_RESULT='exit-code', EXIT_STATUS='1')
        with patch.dict(os.environ, env):
            status_script.mark_if_failed('memorybridge', backup.STATUS_DIR)
        self.assertEqual(self.receipt()['status'], 'failed')
        self.assertEqual(self.receipt()['last_success'], previous)

    def test_two_gib_admission_is_configurable_not_destructive(self):
        reserve = 2 * 1024**3
        existing = self.stage / 'preserved.snapshot'
        existing.write_bytes(b'preserve')
        usage = types.SimpleNamespace(free=reserve-1)
        with patch.object(backup, 'MIN_FREE_BYTES', reserve), \
             patch.object(backup.shutil, 'disk_usage', return_value=usage):
            with self.assertRaises(backup.BackupError):
                backup.backup_collection('memorybridge_raw')
            self.assertFalse(any(method == 'POST' for method, _ in self.qdrant_calls))
            usage.free = reserve + 100
            backup.check_staging_capacity(100)
            with self.assertRaises(backup.BackupError):
                backup.check_staging_capacity(101)
        self.assertEqual(existing.read_bytes(), b'preserve')
        self.assertFalse(self.remote)

    def test_drop_in_only_suppresses_78_without_masking_failure_or_disabling_timer(self):
        path = Path(__file__).resolve().parents[1] / 'deploy' / 'systemd' / 'memorybridge-cloud-backup.service.d' / 'authorization-scope-retry.conf'
        config = configparser.ConfigParser()
        config.read(path)
        self.assertEqual(config.sections(), ['Service'])
        self.assertEqual(dict(config['Service']), {'restartpreventexitstatus': '78'})
        self.assertNotIn('SuccessExitStatus', path.read_text())
        self.assertFalse(list(path.parent.glob('*.timer')))
