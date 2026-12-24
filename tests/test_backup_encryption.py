"""Offline encryption orchestration tests; no actual credentials or uploads."""
import hashlib
import json
import shlex
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import test_backup_integrity as common

backup = common.backup


class EncryptionTests(unittest.TestCase):
    qdrant = common.CloudTests.qdrant
    download = common.CloudTests.download
    upload = common.CloudTests.upload
    checksum = common.CloudTests.checksum
    move = common.CloudTests.move

    def setUp(self):
        common.CloudTests.setUp(self)
        self.crypto = []
        self.ciphertext = b'opaque test ciphertext, not real age'
        for name, value in [('ENCRYPTION', 'age'), ('age_recipient', lambda: 'age1' + 'a' * 58),
                            ('COLLECTIONS', ('memorybridge_raw', 'memorybridge_meta')),
                            ('bounded_file_command', self.file_command)]:
            p = patch.object(backup, name, value)
            p.start()
            self.addCleanup(p.stop)

        # Authorized synthetic raw fixture. The actual policy parser is used;
        # only the isolated Docker observation is mocked in this offline suite.
        self.configure_policy()
        module = types.SimpleNamespace(verify_snapshot_scope=lambda *args: {
            'ok': True, 'snapshot_sha256': self.metadata['checksum'],
            'policy_sha256': backup.UPLOAD_SCOPE_POLICY_SHA256})
        p = patch.dict(sys.modules, {'memorybridge.snapshot_scope': module})
        p.start()
        self.addCleanup(p.stop)

    def file_command(self, command, destination, *, limit, timeout):
        self.crypto.append((command, destination, limit, timeout))
        if command[0] == 'age' and '-r' in command:
            value = self.ciphertext
        elif command[0] == 'age':
            value = self.data
        else:
            remote = '/CloudDrive/' + shlex.split(command[-1])[-1].removeprefix('./')
            value = self.remote[remote]
        self.assertLessEqual(len(value), limit)
        destination.write_bytes(value)

    def test_only_ciphertext_payload_uploaded_and_readback_before_manifest(self):
        self.assertEqual(backup.main(), 0)
        pair = json.loads(self.remote['/CloudDrive/backups/latest-set.json'])
        for collection, manifest_path in pair['collection_manifests'].items():
            manifest = json.loads(self.remote[manifest_path])
            self.assertTrue(manifest_path.endswith('.snapshot.age.json'))
            self.assertEqual(manifest['snapshot_name'], 'archive.snapshot')
            self.assertEqual(manifest['artifact_name'], 'archive.snapshot.age')
            self.assertEqual(manifest['artifact_sha256'], hashlib.sha256(self.ciphertext).hexdigest())
            self.assertEqual(manifest['download_sha256'], self.metadata['checksum'])
            self.assertTrue(manifest['encryption']['readback_decrypted'])
            item = pair['collections'][collection]
            self.assertEqual(item['artifact'], 'archive.snapshot.age')
            self.assertTrue(item['decrypted_readback_verified'])
            self.assertNotIn(manifest['remote_path'].removesuffix('.age'), self.remote)
        self.assertEqual(sum('-d' in command for command, *_ in self.crypto), 2)
        self.assertNotIn(str(backup.AGE_IDENTITY), json.dumps(pair))
        self.assertTrue(list(self.stage.glob('*.decrypted')))

    def test_cipher_readback_corruption_keeps_plain_stage_and_no_success_pointer(self):
        original = self.file_command
        def corrupt(command, destination, **kwargs):
            original(command, destination, **kwargs)
            if command[0] == 'docker':
                destination.write_bytes(b'corrupt')
        with patch.object(backup, 'bounded_file_command', corrupt), self.assertRaises(backup.BackupError):
            backup.backup_collection('memorybridge_raw')
        self.assertFalse(any(path.endswith('.json') for path in self.remote))
        self.assertTrue(any(path.read_bytes() == self.data for path in self.stage.iterdir()))
        self.assertFalse(any(method == 'DELETE' for method, _ in self.qdrant_calls))

    def test_wrong_decrypted_plaintext_prevents_any_manifest(self):
        original = self.file_command
        def corrupt(command, destination, **kwargs):
            original(command, destination, **kwargs)
            if command[0] == 'age' and '-d' in command:
                destination.write_bytes(b'wrong decrypted bytes')
        with patch.object(backup, 'bounded_file_command', corrupt), self.assertRaises(backup.BackupError):
            backup.backup_collection('memorybridge_raw')
        self.assertFalse(any(path.endswith('.json') for path in self.remote))

    def test_crypto_error_never_falls_back_to_plaintext(self):
        with patch.object(backup, 'bounded_file_command', side_effect=backup.BackupError('crypto failed')):
            self.assertEqual(backup.main(), 1)
        self.assertFalse(self.remote)
        self.assertTrue(list(self.stage.iterdir()))
        self.assertFalse(any(method == 'DELETE' for method, _ in self.qdrant_calls))

    def test_invalid_encryption_evidence_cannot_qualify(self):
        result = backup.backup_collection('memorybridge_raw')
        manifest = json.loads(self.remote[result['manifest_path']])
        cases = [('artifact_name', '../escape.age'), ('artifact_size', True),
                 ('artifact_sha256', 'z' * 64), ('clouddrive2_sha256', '0' * 64),
                 ('encryption', None), ('schema', 2)]
        for key, value in cases:
            with self.subTest(key=key), self.assertRaises(ValueError):
                common.snapshot_evidence({**manifest, key: value}, 'memorybridge_raw')
        for key, value in [('readback_decrypted', 'true'), ('plaintext_sha256', '0' * 64),
                           ('plaintext_size', True), ('format', 'unknown')]:
            changed = {**manifest, 'encryption': {**manifest['encryption'], key: value}}
            with self.subTest(key=key), self.assertRaises(ValueError):
                common.snapshot_evidence(changed, 'memorybridge_raw')

    def configure_policy(self):
        path = self.root / 'scope-policy.json'
        path.write_text(json.dumps({'schema': 1, 'collection': 'memorybridge_raw',
                                    'allowed_transcript_points': {}}))
        for name, value in [('UPLOAD_SCOPE_POLICY', str(path)),
                            ('UPLOAD_SCOPE_POLICY_SHA256', hashlib.sha256(path.read_bytes()).hexdigest())]:
            p = patch.object(backup, name, value)
            p.start()
            self.addCleanup(p.stop)
        return path

    def test_scope_policy_requires_encryption_before_snapshot(self):
        self.configure_policy()
        with patch.object(backup, 'ENCRYPTION', 'none'), self.assertRaises(backup.BackupScopeBlocked):
            backup.backup_collection('memorybridge_raw')
        self.assertFalse(self.qdrant_calls)
        self.assertFalse(self.remote)

    def test_changed_scope_policy_fails_before_snapshot(self):
        path = self.configure_policy()
        path.write_text('{}')
        with self.assertRaises(backup.BackupScopeBlocked):
            backup.backup_collection('memorybridge_raw')
        self.assertFalse(self.qdrant_calls)

    def test_exact_snapshot_scope_gate_precedes_crypto_and_upload(self):
        self.configure_policy()
        def verify(snapshot, collection, policy, digest, evidence_dir):
            self.assertEqual(snapshot.read_bytes(), self.data)
            self.assertEqual(collection, 'memorybridge_raw')
            self.assertEqual(digest, backup.UPLOAD_SCOPE_POLICY_SHA256)
            self.assertFalse(self.remote)
            self.assertFalse(self.crypto)
            return {'ok': True, 'snapshot_sha256': self.metadata['checksum'],
                    'policy_sha256': backup.UPLOAD_SCOPE_POLICY_SHA256}
        module = types.SimpleNamespace(verify_snapshot_scope=verify)
        with patch.dict(sys.modules, {'memorybridge.snapshot_scope': module}):
            result = backup.backup_collection('memorybridge_raw')
        self.assertTrue(self.remote)
        manifest = json.loads(self.remote[result['manifest_path']])
        self.assertTrue(manifest['upload_scope']['check_passed'])
        self.assertEqual(manifest['upload_scope']['snapshot_sha256'], self.metadata['checksum'])

    def test_scope_false_or_unavailable_never_encrypts_or_uploads(self):
        self.configure_policy()
        for value in ({'ok': False}, {'ok': 'true'}, None):
            module = types.SimpleNamespace(verify_snapshot_scope=lambda *args: value)
            with patch.dict(sys.modules, {'memorybridge.snapshot_scope': module}):
                with self.assertRaises(backup.BackupScopeBlocked):
                    backup.backup_collection('memorybridge_raw')
        with patch.dict(sys.modules, {'memorybridge.snapshot_scope': None}):
            with self.assertRaises(backup.BackupScopeBlocked):
                backup.backup_collection('memorybridge_raw')
        self.assertFalse(self.remote)
        self.assertFalse(self.crypto)
        self.assertTrue(list(self.stage.iterdir()))
        self.assertFalse(any(method == 'DELETE' for method, _ in self.qdrant_calls))

    def test_scope_blocked_receipt_preserves_last_good_and_stays_red(self):
        self.configure_policy()
        common.publish('memorybridge', ok=True, evidence=common.evidence(), directory=backup.STATUS_DIR)
        module = types.SimpleNamespace(verify_snapshot_scope=lambda *args: {'ok': False})
        with patch.object(backup, 'COLLECTIONS', ('memorybridge_raw',)):
            with patch.dict(sys.modules, {'memorybridge.snapshot_scope': module}):
                self.assertEqual(backup.main(), backup.SCOPE_RECHECK_EXIT_STATUS)
        result = common.load_status(backup.STATUS_DIR, ('memorybridge',))['jobs']['memorybridge']
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['attempt_evidence']['failures']['memorybridge_raw'], 'upload_scope_blocked')
        self.assertTrue(result['last_success']['collections'])
        self.assertFalse(result['healthy'])
        self.assertFalse(self.remote)

    def test_scope_verifier_cannot_swap_snapshot_bytes_before_upload(self):
        self.configure_policy()
        def changed(snapshot, *args):
            snapshot.write_bytes(b'unapproved replacement')
            return {'ok': True, 'snapshot_sha256': self.metadata['checksum'],
                    'policy_sha256': backup.UPLOAD_SCOPE_POLICY_SHA256}
        module = types.SimpleNamespace(verify_snapshot_scope=changed)
        with patch.dict(sys.modules, {'memorybridge.snapshot_scope': module}):
            with self.assertRaises(backup.BackupScopeBlocked):
                backup.backup_collection('memorybridge_raw')
        self.assertFalse(self.remote)
        self.assertFalse(self.crypto)

    def test_stale_missing_or_wrong_scope_proof_cannot_qualify(self):
        self.configure_policy()
        valid = {'ok': True, 'snapshot_sha256': self.metadata['checksum'],
                 'policy_sha256': backup.UPLOAD_SCOPE_POLICY_SHA256}
        for proof in ({'ok': True}, {**valid, 'snapshot_sha256': '0'*64},
                      {**valid, 'policy_sha256': '0'*64}):
            module = types.SimpleNamespace(verify_snapshot_scope=lambda *args: proof)
            with patch.dict(sys.modules, {'memorybridge.snapshot_scope': module}):
                with self.assertRaises(backup.BackupScopeBlocked):
                    backup.backup_collection('memorybridge_raw')
        self.assertFalse(self.remote)
        self.assertFalse(self.crypto)


class CryptoCommandTests(unittest.TestCase):
    def test_public_recipient_failures_are_closed_and_silent(self):
        with patch.object(backup, 'ENCRYPTION', 'age'):
            for result in [subprocess.CompletedProcess([], 1, ''),
                           subprocess.CompletedProcess([], 0, 'AGE-SECRET-KEY-not-valid')]:
                with patch.object(backup.subprocess, 'run', return_value=result) as run:
                    with self.assertRaises(backup.BackupError) as error:
                        backup.age_recipient()
                    self.assertNotIn('SECRET', str(error.exception))
                    self.assertEqual(run.call_args.kwargs['stderr'], subprocess.DEVNULL)
                    self.assertEqual(run.call_args.args[0][:2], ['age-keygen', '-y'])
            with patch.object(backup.subprocess, 'run', side_effect=subprocess.TimeoutExpired('age-keygen', 30)):
                with self.assertRaises(backup.BackupError):
                    backup.age_recipient()
        with patch.object(backup, 'ENCRYPTION', 'unknown'), self.assertRaises(backup.BackupError):
            backup.age_recipient()

    def test_real_output_limit_timeout_exclusive_creation_and_private_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good = root / 'good'
            backup.bounded_file_command([sys.executable, '-c', 'print("ok")'], good, limit=10, timeout=2)
            self.assertEqual(good.read_bytes(), b'ok\n')
            self.assertEqual(good.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(backup.BackupError):
                backup.bounded_file_command([sys.executable, '-c', 'print("overwrite")'], good, limit=10, timeout=2)
            huge = root / 'huge'
            with self.assertRaises(backup.BackupError):
                backup.bounded_file_command([sys.executable, '-c', 'import sys; sys.stdout.write("x"*1000)'], huge, limit=10, timeout=2)
            self.assertLessEqual(huge.stat().st_size, 10)
            slow = root / 'slow'
            with self.assertRaises(backup.BackupError):
                backup.bounded_file_command([sys.executable, '-c', 'import time; time.sleep(1)'], slow, limit=10, timeout=0.02)
            self.assertTrue(slow.exists())


class EncryptedRetentionTests(unittest.TestCase):
    setUp = common.RetentionTests.setUp
    list_sets = common.RetentionTests.list_sets
    read_json = common.RetentionTests.read_json
    checksum = common.RetentionTests.checksum
    remove = common.RetentionTests.remove
    components = common.RetentionTests.components

    def add_set(self, number, encrypted=True):
        path = common.RetentionTests.add_set(self, number)
        if not encrypted:
            return path
        value, _ = self.read_json(path)
        for collection, plain_manifest_path in list(value['collection_manifests'].items()):
            manifest, _ = self.read_json(plain_manifest_path)
            plain = plain_manifest_path[:-5]
            artifact = plain + '.age'
            payload = b'cipher:' + self.remote.pop(plain)
            sha = hashlib.sha256(payload).hexdigest()
            self.remote[artifact] = payload
            del self.remote[plain_manifest_path]
            del self.remote[plain + '.sha256']
            manifest.update(schema=3, remote_path=artifact, artifact_name=manifest['snapshot_name']+'.age',
                            artifact_sha256=sha, artifact_size=len(payload), clouddrive2_sha256=sha,
                            encryption={'format':'age','readback_decrypted':True,
                                        'recipient_fingerprint':'c'*64,
                                        'plaintext_sha256':manifest['download_sha256'],
                                        'plaintext_size':manifest['actual_size']})
            self.remote[artifact+'.json'] = json.dumps(manifest).encode()
            self.remote[artifact+'.sha256'] = f'{sha}  {manifest["artifact_name"]}\n'.encode()
            value['collection_manifests'][collection] = artifact+'.json'
            value['collections'][collection] = common.snapshot_evidence(manifest,collection)
        self.remote[path] = json.dumps(value).encode()
        self.remote[self.root+'/latest-set.json'] = self.remote[path]
        return path

    def test_mixed_plain_and_age_complete_sets_retain_correct_artifacts(self):
        old = self.add_set(1, encrypted=False)
        second, current = self.add_set(2), self.add_set(3)
        protected = self.components(second) | self.components(current)
        backup.prune_complete_sets(current)
        self.assertNotIn(old, self.remote)
        self.assertTrue(all(path in self.remote for path in protected))
        self.assertTrue(all(path.endswith('.age') for path in protected))

    def test_encrypted_expired_payload_deleted_but_not_retained(self):
        old, second, current = [self.add_set(i) for i in range(1,4)]
        expired = self.components(old)
        backup.prune_complete_sets(current)
        self.assertTrue(all(path not in self.remote for path in expired))
        self.assertTrue(all(path in self.remote for path in self.components(current)))

    def test_missing_cipher_verification_and_corruption_refuse_retention(self):
        paths = [self.add_set(i) for i in range(1,4)]
        original = dict(self.remote)
        manifest_path = next(iter(self.components(paths[-1]))) + '.json'
        manifest, _ = self.read_json(manifest_path)
        manifest['encryption']['readback_decrypted'] = False
        self.remote[manifest_path] = json.dumps(manifest).encode()
        with self.assertRaises(backup.BackupError):
            backup.prune_complete_sets(paths[-1])
        self.assertFalse(self.removals)
        self.remote = original
        self.remote[manifest_path[:-5]] = b'corrupted cipher'
        with self.assertRaises(backup.BackupError):
            backup.prune_complete_sets(paths[-1])
        self.assertFalse(self.removals)


if __name__ == '__main__':
    unittest.main()
