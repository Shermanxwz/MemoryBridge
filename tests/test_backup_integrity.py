"""Offline regression suite. No Qdrant, Docker, network, or model calls."""
import datetime as dt
import hashlib
import http.server
import importlib.util
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from memorybridge.backup_status import load_status, observe_capture, publish, snapshot_evidence

BASE = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, BASE / 'scripts' / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backup = load_script('memorybridge_cloud_backup')
status_script = load_script('memorybridge_backup_status')


def evidence(age=0):
    stamp = (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=age)).isoformat()
    return {'collections': {'memorybridge_raw': {'verified_at': stamp,
            'checksum_verified': True, 'sha256': 'a' * 64}},
            'capture': {'verified_at': stamp, 'check_passed': True,
                        'capture_complete': False}}


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def make_spool(self):
        root = self.root / 'spool'
        for folder in ('pending', 'transcript-jobs', 'failed'):
            (root / folder).mkdir(parents=True)
        return root

    def test_last_good_preserved_failed_attempt_is_red(self):
        publish('memorybridge', ok=True, evidence=evidence(), directory=self.root)
        self.assertTrue(load_status(self.root, ('memorybridge',))['healthy'])
        publish('memorybridge', ok=False, evidence={'capture': {'state': 'backlog'}}, directory=self.root)
        result = load_status(self.root, ('memorybridge',))['jobs']['memorybridge']
        self.assertFalse(result['healthy'])
        self.assertTrue(result['last_success']['collections'])
        self.assertEqual(result['attempt_evidence']['capture']['state'], 'backlog')

    def test_source_success_does_not_mask_backlog(self):
        value = evidence()
        value['capture']['check_passed'] = False
        publish('memorybridge', ok=True, evidence=value, directory=self.root)
        result = load_status(self.root, ('memorybridge',))['jobs']['memorybridge']
        self.assertTrue(result['source_backup_healthy'])
        self.assertFalse(result['capture_healthy'])
        self.assertFalse(result['healthy'])
        self.assertFalse(result['capture_complete'])

    def test_legacy_source_receipt_is_not_capture_proof(self):
        value = evidence()
        value.pop('capture')
        publish('memorybridge', ok=True, evidence=value, directory=self.root)
        result = load_status(self.root, ('memorybridge',))['jobs']['memorybridge']
        self.assertTrue(result['source_backup_healthy'])
        self.assertFalse(result['healthy'])

    def test_stale_future_malformed_and_unknown_fail_closed(self):
        for age in (200000, -600):
            publish('memorybridge', ok=True, evidence=evidence(age), directory=self.root)
            self.assertFalse(load_status(self.root, ('memorybridge',))['healthy'])
        self.assertIsNone(load_status(self.root, ())['healthy'])
        self.assertFalse(load_status(self.root, ('unknown',))['healthy'])
        (self.root / 'memorybridge.json').write_text('{')
        self.assertFalse(load_status(self.root, ('memorybridge',))['healthy'])
        with self.assertRaises(ValueError):
            publish('../escape', ok=False, directory=self.root)

    def test_string_true_cannot_qualify_evidence(self):
        value = evidence()
        value['collections']['memorybridge_raw']['checksum_verified'] = 'false'
        publish('memorybridge', ok=True, evidence=value, directory=self.root)
        self.assertFalse(load_status(self.root, ('memorybridge',))['healthy'])

    def test_capture_observation_never_claims_complete(self):
        root = self.make_spool()
        empty = observe_capture(root)
        self.assertTrue(empty['check_passed'])
        self.assertFalse(empty['capture_complete'])
        (root / 'transcript-jobs' / 'unavailable.json').write_text('{"path":"/missing/source"}')
        (root / 'failed' / 'quarantined.json').write_text('{}')
        value = observe_capture(root)
        self.assertFalse(value['check_passed'])
        self.assertEqual(value['counts']['transcript-jobs'], 1)
        self.assertEqual(value['counts']['failed'], 1)
        self.assertNotIn('/missing/source', json.dumps(value))
        self.assertFalse(value['unresolved_queue_protected'])

    def test_missing_or_symlink_spool_is_unknown(self):
        self.assertFalse(observe_capture(self.root / 'missing')['check_passed'])
        root = self.make_spool()
        (root / 'failed').rmdir()
        (root / 'failed').symlink_to(root / 'pending', target_is_directory=True)
        self.assertEqual(observe_capture(root)['state'], 'unknown')

    def test_capture_status_is_nonblocking_and_preserves_queue(self):
        root = self.make_spool()
        job = root / 'transcript-jobs' / 'job.json'
        job.write_bytes(b'reference only, never inspected')
        publish('memorybridge', ok=True, evidence=evidence(), directory=self.root / 'receipts')
        result = status_script.capture_status(root, self.root / 'receipts')
        self.assertFalse(result['check_passed'])
        self.assertFalse(load_status(self.root / 'receipts', ('memorybridge',))['healthy'])
        receipt = json.loads((self.root / 'receipts' / 'capture.json').read_text())
        self.assertEqual(receipt['status'], 'failed')
        self.assertEqual(receipt['attempt_evidence']['checks']['local_queue']['counts']['transcript-jobs'], 1)
        self.assertEqual(job.read_bytes(), b'reference only, never inspected')
        with self.assertRaises(RuntimeError):
            status_script.wait_spool(root, timeout=0)

    def test_snapshot_evidence_requires_strong_matching_values(self):
        valid = {'collection': 'raw', 'snapshot_name': 'raw.snapshot', 'actual_size': 10,
                 'qdrant_reported_size': 10, 'download_sha256': 'a' * 64,
                 'clouddrive2_sha256': 'a' * 64, 'qdrant_checksum': 'a' * 64,
                 'verified_at_beijing': dt.datetime.now(dt.UTC).isoformat()}
        result = snapshot_evidence(valid, 'raw')
        self.assertTrue(result['checksum_verified'])
        self.assertFalse(result['provider_persistence_verified'])
        for key, value in [('snapshot_name', '../raw.snapshot'), ('actual_size', 0),
                           ('qdrant_reported_size', 11), ('qdrant_checksum', 'b' * 64),
                           ('actual_size', True), ('collection', 'other')]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                snapshot_evidence({**valid, key: value}, 'raw')


class CloudTests(unittest.TestCase):
    # These transport/retention fixtures are deliberately generic collections.
    # Protected production raw authorization is exercised by encryption/scope tests.
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.stage = self.root / 'stage'
        self.stage.mkdir()
        self.spool = self.root / 'spool'
        for folder in ('pending', 'transcript-jobs', 'failed'):
            (self.spool / folder).mkdir(parents=True)
        self.remote = {}
        self.events = []
        self.qdrant_calls = []
        self.data = b'qdrant snapshot test bytes'
        self.metadata = {'name': 'archive.snapshot', 'checksum': hashlib.sha256(self.data).hexdigest(),
                         'size': len(self.data), 'creation_time': '2026-10-17T18:00:00+00:00'}
        values = {'STAGE_DIR': self.stage, 'STATUS_DIR': self.root / 'receipts',
                  'LOCK_PATH': self.root / 'backup.lock', 'SPOOL_DIR': self.spool,
                  'CLEANUP_VERIFIED': False, 'PRUNE_REMOTE': False,
                  'REMOTE_ROOT': '/CloudDrive/backups', 'CLOUD_MOUNT': '/CloudDrive',
                  'COLLECTIONS': ('fixture_raw', 'fixture_meta'),
                  'ENCRYPTION': 'none', 'UPLOAD_SCOPE_POLICY': '', 'UPLOAD_SCOPE_POLICY_SHA256': ''}
        for name, value in values.items():
            p = patch.object(backup, name, value)
            p.start()
            self.addCleanup(p.stop)
        funcs = {'qdrant_json': self.qdrant, 'qdrant_download': self.download,
                 'upload_file': self.upload, 'cloud_sha256': self.checksum,
                 'cloud_move': self.move, 'ensure_remote_dir': lambda *_: None,
                 'wait_for_cloud_mount': lambda: None, 'cloud_mount_ready': lambda: True, 'setup_logging': lambda: None}
        for name, value in funcs.items():
            p = patch.object(backup, name, value)
            p.start()
            self.addCleanup(p.stop)

    def qdrant(self, method, path, body=None):
        self.qdrant_calls.append((method, path))
        if method == 'POST':
            return {'result': dict(self.metadata)}
        if '/snapshots' in path:
            return {'result': []}
        return {'result': {'status': 'green'}}

    def download(self, collection, name, path, *, expected_size):
        path.write_bytes(self.data)

    def upload(self, local, remote):
        self.events.append(('upload', remote))
        self.remote[remote] = local.read_bytes()

    def checksum(self, path):
        self.events.append(('checksum', path))
        return hashlib.sha256(self.remote[path]).hexdigest()

    def move(self, source, target, replace=True):
        self.events.append(('move', source, target, replace))
        if target in self.remote and not replace:
            raise backup.BackupError('collision retained')
        self.remote[target] = self.remote.pop(source)

    def test_source_backup_succeeds_with_unresolved_capture_but_health_stays_red(self):
        queue = self.spool / 'transcript-jobs' / 'job.json'
        queue.write_text('not uploaded')
        self.assertEqual(backup.main(), 0)
        result = load_status(backup.STATUS_DIR, ('memorybridge',))['jobs']['memorybridge']
        self.assertTrue(result['source_backup_healthy'])
        self.assertFalse(result['healthy'])
        self.assertEqual(result['status'], 'success')
        # The deployed reader is intentionally tested unchanged. It predates
        # capture/source separation but must never go green on this receipt.
        legacy_path = BASE / 'tests' / 'fixtures' / 'legacy_backup_status.py'
        spec = importlib.util.spec_from_file_location('legacy_backup_status', legacy_path)
        legacy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(legacy)
        self.assertFalse(legacy.load_status(backup.STATUS_DIR, ('memorybridge',))['healthy'])
        self.assertFalse(result['last_success']['checks']['capture']['check_passed'])
        self.assertFalse(any(method == 'DELETE' for method, path in self.qdrant_calls))
        self.assertTrue(list(self.stage.glob('fixture_raw--*')))
        self.assertEqual(queue.read_text(), 'not uploaded')
        self.assertFalse(any(b'not uploaded' in data for data in self.remote.values()))
        pair = json.loads(self.remote['/CloudDrive/backups/latest-set.json'])
        self.assertEqual(set(pair['collection_manifests']), set(backup.COLLECTIONS))
        self.assertFalse(pair['cross_collection_atomic'])
        self.assertFalse(pair['restore']['cursor_bound_verified'])
        self.assertTrue(pair['restore']['ignore_saved_consumer_cursors'])
        for collection in backup.COLLECTIONS:
            manifest = json.loads(self.remote[pair['collection_manifests'][collection]])
            self.assertEqual(manifest['run_id'], pair['run_id'])
            self.assertFalse(manifest['capture_complete'])

    def test_partial_checksum_failure_never_publishes_pointer_and_keeps_staging(self):
        with patch.object(backup, 'cloud_sha256', return_value='0' * 64):
            with self.assertRaises(backup.BackupError):
                backup.backup_collection('fixture_raw')
        self.assertTrue(list(self.stage.glob('fixture_raw--*')))
        self.assertTrue(self.remote)
        self.assertTrue(all(name.endswith('.part') for name in self.remote))
        self.assertFalse(any(e[0] == 'move' for e in self.events))
        self.assertFalse(any(method == 'DELETE' for method, path in self.qdrant_calls))

    def test_each_artifact_checked_before_and_after_rename(self):
        backup.backup_collection('fixture_raw')
        for index, event in enumerate(self.events):
            if event[0] == 'move':
                self.assertEqual(self.events[index - 1], ('checksum', event[1]))
                self.assertEqual(self.events[index + 1], ('checksum', event[2]))
        moves = [event for event in self.events if event[0] == 'move']
        self.assertTrue(moves[-1][2].endswith('/latest.json'))
        self.assertTrue(moves[-1][3])
        self.assertTrue(all(not event[3] for event in moves[:-1]))

    def test_download_mismatch_and_unsafe_name_never_upload(self):
        self.metadata['checksum'] = 'b' * 64
        with self.assertRaises(backup.BackupError):
            backup.backup_collection('fixture_raw')
        self.assertFalse(self.remote)
        self.assertTrue(list(self.stage.iterdir()))
        self.metadata['name'] = '../escaped.snapshot'
        with self.assertRaises(backup.BackupError):
            backup.backup_collection('fixture_raw')
        self.assertFalse(self.remote)

    def test_metadata_verifiability_required_before_upload(self):
        for key, value in [('checksum', None), ('size', None), ('size', 0), ('size', True)]:
            metadata = {**self.metadata, key: value}
            with patch.object(self, 'metadata', metadata), self.assertRaises(backup.BackupError):
                backup.backup_collection('fixture_raw')
        self.assertFalse(self.remote)

    def test_failed_second_collection_never_publishes_pair(self):
        def fail_second(collection, name, path, *, expected_size):
            path.write_bytes(self.data)
            if collection.endswith('meta'):
                raise backup.BackupError('download interrupted')
        with patch.object(backup, 'qdrant_download', fail_second):
            self.assertEqual(backup.main(), 1)
        self.assertNotIn('/CloudDrive/backups/latest-set.json', self.remote)
        self.assertFalse(load_status(backup.STATUS_DIR, ('memorybridge',))['healthy'])
        self.assertTrue(list(self.stage.glob('fixture_meta--*')))

    def test_set_failure_preserves_old_pointer(self):
        self.remote['/CloudDrive/backups/latest-set.json'] = b'old verified set'
        old_upload = self.upload
        def fail_set(local, remote):
            if '/sets/' in remote:
                raise backup.BackupError('set upload interrupted')
            old_upload(local, remote)
        with patch.object(backup, 'upload_file', fail_set):
            self.assertEqual(backup.main(), 1)
        self.assertEqual(self.remote['/CloudDrive/backups/latest-set.json'], b'old verified set')
        self.assertFalse(load_status(backup.STATUS_DIR, ('memorybridge',))['healthy'])

    def test_retry_collision_preserves_original_generation(self):
        backup.backup_collection('fixture_raw')
        original = dict(self.remote)
        with self.assertRaises(backup.BackupError):
            backup.backup_collection('fixture_raw')
        for name, data in original.items():
            self.assertEqual(self.remote[name], data)
        self.assertTrue(any(name.endswith('.part') for name in self.remote))


    def test_repeated_partial_runs_never_cleanup_even_when_scheduled_flags_on(self):
        counter = [0]
        old_qdrant = self.qdrant
        def create_unique(method, path, body=None):
            value = old_qdrant(method, path, body)
            if method == 'POST':
                counter[0] += 1
                value['result']['name'] = f'archive-{counter[0]}.snapshot'
            return value
        def fail_meta(collection, name, path, *, expected_size):
            path.write_bytes(self.data)
            if collection.endswith('meta'):
                raise backup.BackupError('meta remains unavailable')
        with patch.object(backup, 'CLEANUP_VERIFIED', True), patch.object(backup, 'PRUNE_REMOTE', True), \
             patch.object(backup, 'qdrant_json', create_unique), patch.object(backup, 'qdrant_download', fail_meta), \
             patch.object(backup, 'prune_complete_sets') as prune:
            for _ in range(3):
                self.assertEqual(backup.main(), 1)
            prune.assert_not_called()
        self.assertFalse(any(method == 'DELETE' for method, path in self.qdrant_calls))
        self.assertEqual(len(list(self.stage.glob('fixture_raw--*'))), 3)

    def test_cleanup_only_after_complete_set_and_protects_every_current_component(self):
        old_qdrant = self.qdrant
        def cleanup_qdrant(method, path, body=None):
            if method == 'DELETE':
                self.assertIn('/CloudDrive/backups/latest-set.json', self.remote)
                return {'result': True}
            return old_qdrant(method, path, body)
        def check_prune(current_set_path):
            self.assertIn('/CloudDrive/backups/latest-set.json', self.remote)
            self.assertEqual(self.remote[current_set_path], self.remote['/CloudDrive/backups/latest-set.json'])
            return []
        with patch.object(backup, 'CLEANUP_VERIFIED', True), patch.object(backup, 'PRUNE_REMOTE', True), \
             patch.object(backup, 'qdrant_json', cleanup_qdrant), \
             patch.object(backup, 'prune_complete_sets', side_effect=check_prune) as prune:
            self.assertEqual(backup.main(), 0)
            self.assertEqual(prune.call_count, 1)
        self.assertFalse(list(self.stage.iterdir()))

    def test_staging_admission_prevents_new_snapshot_when_space_low(self):
        usage = type('Usage', (), {'free': 1})()
        with patch.object(backup.shutil, 'disk_usage', return_value=usage), self.assertRaises(backup.BackupError):
            backup.backup_collection('fixture_raw')
        self.assertFalse(any(method == 'POST' for method, path in self.qdrant_calls))
        self.assertFalse(self.remote)

    def test_legacy_upload_bytes_keeps_raw_upload_contract_and_creates_stage(self):
        other_stage = self.root / 'service-job' / 'stage'
        with patch.object(backup, 'STAGE_DIR', other_stage), patch.object(backup, 'CLEANUP_VERIFIED', True):
            backup.upload_bytes(b'service metadata', '/CloudDrive/service/latest.json.part')
        self.assertTrue(other_stage.is_dir())
        self.assertEqual(self.remote['/CloudDrive/service/latest.json.part'], b'service metadata')
        self.assertFalse(any(event[0] == 'move' for event in self.events))
        self.assertFalse(list(other_stage.iterdir()))

    def test_legacy_per_collection_prune_cannot_delete_anything(self):
        with patch.object(backup, 'cloud_remove') as remove:
            self.assertEqual(backup.prune_remote_snapshots('fixture_raw'), [])
            remove.assert_not_called()


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.remote = {}
        self.removals = []
        self.root = '/CloudDrive/backups'
        for name, value in [('REMOTE_ROOT', self.root), ('REMOTE_KEEP', 2),
                            ('COLLECTIONS', ('memorybridge_raw', 'memorybridge_meta'))]:
            p = patch.object(backup, name, value)
            p.start()
            self.addCleanup(p.stop)
        funcs = {'list_complete_set_paths': self.list_sets, 'cloud_read_json': self.read_json,
                 'cloud_sha256': self.checksum, 'cloud_remove': self.remove, 'cloud_mount_ready': lambda: True}
        for name, value in funcs.items():
            p = patch.object(backup, name, value)
            p.start()
            self.addCleanup(p.stop)

    def list_sets(self):
        # Deliberately reverse arbitrary enumeration; no remote mtime is read.
        return list(reversed([p for p in self.remote if p.startswith(self.root + '/sets/') and p.endswith('.json')]))

    def read_json(self, path):
        try:
            raw = self.remote[path]
            return json.loads(raw), hashlib.sha256(raw).hexdigest()
        except (KeyError, ValueError) as exc:
            raise backup.BackupError('missing/corrupt test manifest') from exc

    def checksum(self, path):
        if path not in self.remote:
            raise backup.BackupError('missing test artifact')
        return hashlib.sha256(self.remote[path]).hexdigest()

    def remove(self, path):
        self.removals.append(path)
        self.remote.pop(path, None)
        return True

    def add_set(self, number, *, reuse_raw=None):
        run_id = f'202610{number:02d}T120000Z-{number:032x}'
        value = {'schema': 1, 'run_id': run_id, 'cross_collection_atomic': False,
                 'collections': {}, 'collection_manifests': {}}
        for collection in backup.COLLECTIONS:
            if collection.endswith('raw') and reuse_raw:
                manifest_path = reuse_raw
                manifest, _ = self.read_json(manifest_path)
            else:
                name = f'{collection}-{number}.snapshot'
                path = f'{self.root}/{collection}/{name}'
                payload = f'{collection} snapshot {number}'.encode()
                sha = hashlib.sha256(payload).hexdigest()
                manifest = {'schema': 2, 'run_id': run_id, 'collection': collection,
                            'scope': 'durable_source_collection_only', 'cross_collection_atomic': False,
                            'snapshot_name': name, 'remote_path': path,
                            'qdrant_checksum': sha, 'download_sha256': sha, 'clouddrive2_sha256': sha,
                            'actual_size': len(payload), 'qdrant_reported_size': len(payload),
                            'verified_at_beijing': f'2026-10-{number:02d}T12:00:00+00:00'}
                manifest_path = path + '.json'
                self.remote[path] = payload
                self.remote[path + '.sha256'] = f'{sha}  {name}\n'.encode()
                self.remote[manifest_path] = json.dumps(manifest).encode()
            value['collections'][collection] = snapshot_evidence(manifest, collection)
            value['collection_manifests'][collection] = manifest_path
        path = f'{self.root}/sets/{run_id}.json'
        self.remote[path] = json.dumps(value).encode()
        self.remote[self.root + '/latest-set.json'] = self.remote[path]
        return path

    def components(self, set_path):
        value, _ = self.read_json(set_path)
        return {path[:-5] for path in value['collection_manifests'].values()}

    def test_keep_newest_complete_sets_not_newer_partial_or_legacy(self):
        paths = [self.add_set(i) for i in range(1, 5)]
        kept = self.components(paths[2]) | self.components(paths[3])
        expired = self.components(paths[0]) | self.components(paths[1])
        legacy = self.root + '/memorybridge_raw/legacy.snapshot'
        partial = self.root + '/memorybridge_raw/newer-orphan.snapshot'
        self.remote[legacy] = b'legacy baseline never migrated'
        self.remote[partial] = b'newer partial source-only run'
        self.remote[partial + '.uuid.part'] = b'incomplete upload'
        removed = backup.prune_complete_sets(paths[-1])
        self.assertEqual(set(removed), set(paths[:2]))
        self.assertTrue(all(path in self.remote for path in kept))
        self.assertTrue(all(path not in self.remote for path in expired))
        self.assertIn(legacy, self.remote)
        self.assertIn(partial, self.remote)
        self.assertIn(partial + '.uuid.part', self.remote)
        self.assertEqual(set(self.list_sets()), set(paths[-2:]))
        self.assertTrue(all('/sets/' in path for path in self.removals[:2]))

    def test_transition_does_not_prune_before_n_new_sets(self):
        first, current = self.add_set(1), self.add_set(2)
        before = dict(self.remote)
        with patch.object(backup, 'REMOTE_KEEP', 5):
            self.assertEqual(backup.prune_complete_sets(current), [])
        self.assertEqual(self.remote, before)
        self.assertFalse(self.removals)
        self.assertIn(first, self.remote)

    def test_shared_components_of_retained_set_never_removed(self):
        first = self.add_set(1)
        value, _ = self.read_json(first)
        shared = value['collection_manifests']['memorybridge_raw']
        self.add_set(2)
        current = self.add_set(3, reuse_raw=shared)
        backup.prune_complete_sets(current)
        self.assertNotIn(first, self.remote)
        for suffix in ('', '.sha256', '.json'):
            self.assertIn(shared[:-5] + suffix, self.remote)
            self.assertNotIn(shared[:-5] + suffix, self.removals)

    def test_missing_or_corrupt_manifest_refuses_all_deletion(self):
        paths = [self.add_set(i) for i in range(1, 4)]
        original = dict(self.remote)
        target = next(iter(self.components(paths[0]))) + '.json'
        for path, bad in [(paths[0], b'{'), (target, b'{'), (target, None)]:
            self.remote = dict(original)
            if bad is None:
                del self.remote[path]
            else:
                self.remote[path] = bad
            with self.subTest(path=path, bad=bad), self.assertRaises(backup.BackupError):
                backup.prune_complete_sets(paths[-1])
            self.assertFalse(self.removals)

    def test_legacy_component_cannot_be_enrolled_for_deletion(self):
        paths = [self.add_set(i) for i in range(1, 4)]
        manifest_path = next(iter(self.components(paths[0]))) + '.json'
        manifest, _ = self.read_json(manifest_path)
        manifest['schema'] = 1
        manifest.pop('run_id')
        self.remote[manifest_path] = json.dumps(manifest).encode()
        with self.assertRaises(backup.BackupError):
            backup.prune_complete_sets(paths[-1])
        self.assertFalse(self.removals)

    def test_retained_payload_corruption_refuses_all_deletion(self):
        paths = [self.add_set(i) for i in range(1, 4)]
        self.remote[next(iter(self.components(paths[-1])))] = b'corrupt bytes'
        with self.assertRaises(backup.BackupError):
            backup.prune_complete_sets(paths[-1])
        self.assertFalse(self.removals)

    def test_changed_latest_pointer_refuses_all_deletion(self):
        paths = [self.add_set(i) for i in range(1, 4)]
        self.remote[self.root + '/latest-set.json'] = self.remote[paths[0]]
        with self.assertRaises(backup.BackupError):
            backup.prune_complete_sets(paths[-1])
        self.assertFalse(self.removals)

    def test_failed_manifest_removal_protects_its_components(self):
        paths = [self.add_set(i) for i in range(1, 5)]
        protected = self.components(paths[0])
        def fail_oldest(path):
            return False if path == paths[0] else self.remove(path)
        with patch.object(backup, 'cloud_remove', fail_oldest):
            backup.prune_complete_sets(paths[-1])
        self.assertIn(paths[0], self.remote)
        self.assertTrue(all(path in self.remote for path in protected))
        self.assertFalse(protected.intersection(self.removals))

    def test_changed_metadata_before_delete_refuses_all_deletion(self):
        paths = [self.add_set(i) for i in range(1, 4)]
        def changed_sha(path):
            return '0' * 64 if path == paths[0] else self.checksum(path)
        with patch.object(backup, 'cloud_sha256', changed_sha), self.assertRaises(backup.BackupError):
            backup.prune_complete_sets(paths[-1])
        self.assertFalse(self.removals)

    def test_current_set_protected_after_clock_moves_backwards(self):
        newer_a, newer_b = self.add_set(3), self.add_set(4)
        current = self.add_set(1)
        backup.prune_complete_sets(current)
        self.assertIn(current, self.remote)
        self.assertIn(newer_b, self.remote)
        self.assertNotIn(newer_a, self.remote)


class DownloadTests(unittest.TestCase):
    class Response:
        def __init__(self, connection, length=None):
            self.connection = connection
            self.fp = connection.makefile('rb')
            self.headers = {} if length is None else {'Content-Length': str(length)}

        def read1(self, size):
            return self.fp.read1(size)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.fp.close()
            self.connection.close()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.destination = Path(self.temp.name) / 'snapshot'

    def response(self, payload, length=None, *, leave_open=False):
        reader, writer = socket.socketpair()
        self.addCleanup(writer.close)
        if payload:
            writer.sendall(payload)
        if not leave_open:
            writer.close()
        return self.Response(reader, length), writer

    def test_exact_bounded_download_and_short_response_preservation(self):
        response, _ = self.response(b'data', 4)
        with patch.object(backup.urllib.request, 'urlopen', return_value=response):
            backup.qdrant_download('raw', 'raw.snapshot', self.destination, expected_size=4)
        self.assertEqual(self.destination.read_bytes(), b'data')
        short = self.destination.with_name('short')
        response, _ = self.response(b'dat', 4)
        with patch.object(backup.urllib.request, 'urlopen', return_value=response), self.assertRaises(backup.BackupError):
            backup.qdrant_download('raw', 'raw.snapshot', short, expected_size=4)
        self.assertEqual(short.read_bytes(), b'dat')

    def test_oversized_response_cannot_write_beyond_admitted_size(self):
        response, _ = self.response(b'oversized response')
        with patch.object(backup.urllib.request, 'urlopen', return_value=response), self.assertRaises(backup.BackupError):
            backup.qdrant_download('raw', 'raw.snapshot', self.destination, expected_size=4)
        self.assertLessEqual(self.destination.stat().st_size, 4)

    def test_content_length_mismatch_refused_without_downloading(self):
        response, _ = self.response(b'oversized', 100)
        with patch.object(backup.urllib.request, 'urlopen', return_value=response), self.assertRaises(backup.BackupError):
            backup.qdrant_download('raw', 'raw.snapshot', self.destination, expected_size=4)
        self.assertEqual(self.destination.stat().st_size, 0)

    def test_trickling_response_still_hits_total_deadline(self):
        response, writer = self.response(b'', leave_open=True)
        stop = threading.Event()
        def trickle():
            while not stop.wait(0.01):
                try:
                    writer.sendall(b'x')
                except OSError:
                    return
        thread = threading.Thread(target=trickle, daemon=True)
        thread.start()
        start = time.monotonic()
        try:
            with patch.object(backup, 'DOWNLOAD_TIMEOUT', 0.06), \
                 patch.object(backup.urllib.request, 'urlopen', return_value=response), self.assertRaises(backup.BackupError):
                backup.qdrant_download('raw', 'raw.snapshot', self.destination, expected_size=100)
        finally:
            stop.set()
            thread.join(timeout=1)
        self.assertLess(time.monotonic() - start, 0.8)
        self.assertLess(self.destination.stat().st_size, 100)


class HTTPDownloadTests(unittest.TestCase):
    def test_real_http_content_length_short_oversized_and_trickle(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                case = self.path.split('/')[1]
                self.send_response(200)
                if case in ('exact', 'short'):
                    self.send_header('Content-Length', '4')
                elif case == 'trickle':
                    self.send_header('Content-Length', '100')
                self.end_headers()
                try:
                    if case == 'trickle':
                        for _ in range(100):
                            self.wfile.write(b'x')
                            self.wfile.flush()
                            time.sleep(0.01)
                    else:
                        self.wfile.write({'exact': b'data', 'short': b'dat', 'oversized': b'too many bytes'}[case])
                except OSError:
                    pass
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as root:
                for case in ('exact', 'short', 'oversized', 'trickle'):
                    path = Path(root) / case
                    url = f'http://127.0.0.1:{server.server_port}/{case}'
                    with self.subTest(case=case), patch.object(backup, 'QDRANT_BASE', url), \
                         patch.object(backup, 'DOWNLOAD_TIMEOUT', 0.06):
                        if case == 'exact':
                            backup.qdrant_download('raw', 'file.snapshot', path, expected_size=4)
                            self.assertEqual(path.read_bytes(), b'data')
                        else:
                            started = time.monotonic()
                            with self.assertRaises(backup.BackupError):
                                backup.qdrant_download('raw', 'file.snapshot', path,
                                                       expected_size=100 if case == 'trickle' else 4)
                            self.assertLess(time.monotonic() - started, 0.8)
                            self.assertLessEqual(path.stat().st_size, 100 if case == 'trickle' else 4)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=1)


class MountTests(unittest.TestCase):
    def test_non_fuse_fallback_is_never_written(self):
        with tempfile.TemporaryDirectory() as root:
            with patch.object(backup, 'CLOUD_MOUNT', root):
                command = backup.cloud_command('printf unsafe > artifact')
            result = subprocess.run(['sh', '-c', command[-1]], capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((Path(root) / 'artifact').exists())

    def test_outside_mount_and_parent_paths_refused(self):
        for path in ('/etc/file', '/CloudDrive/../etc/file', '/CloudDrive//tmp/file', '/CloudDrive/'):
            with self.subTest(path=path), self.assertRaises(backup.BackupError):
                backup.cloud_relative(path)

    def test_option_looking_paths_remain_explicitly_relative(self):
        self.assertEqual(backup.cloud_relative('/CloudDrive/-rf'), './-rf')
        self.assertEqual(backup.cloud_relative('/CloudDrive/--help/file'), './--help/file')

    def test_mount_loss_before_cleanup_cannot_delete_sources(self):
        with patch.object(backup, 'cloud_mount_ready', return_value=False), \
             patch.object(backup, 'qdrant_json') as qdrant, self.assertRaises(backup.BackupError):
            backup.cleanup_completed_set([], [], '/CloudDrive/backups/sets/run.json')
        qdrant.assert_not_called()

    def test_mount_loss_after_publication_prevents_success(self):
        with tempfile.NamedTemporaryFile() as source:
            with patch.object(backup, 'upload_file'), patch.object(backup, 'cloud_sha256', return_value='a' * 64), \
                 patch.object(backup, 'cloud_move'), patch.object(backup, 'cloud_mount_ready', return_value=False), \
                 self.assertRaises(backup.BackupError):
                backup.publish_file(Path(source.name), '/CloudDrive/backup/file', 'a' * 64)


class UploadTests(unittest.TestCase):
    def test_full_upload_is_timeout_bounded_without_pipe_feeding(self):
        with tempfile.TemporaryDirectory() as name:
            source = Path(name) / 'source'
            source.write_bytes(b'x' * 1024 * 1024)
            real_run = subprocess.run
            def sleeping_docker(args, **kwargs):
                self.assertNotEqual(kwargs['stdin'], subprocess.PIPE)
                self.assertEqual(kwargs['stdout'], subprocess.DEVNULL)
                return real_run([sys.executable, '-c', 'import time; time.sleep(5)'], **kwargs)
            start = time.monotonic()
            with patch.object(backup, 'UPLOAD_TIMEOUT', 0.1), patch.object(backup.subprocess, 'run', sleeping_docker):
                with self.assertRaises(backup.BackupError):
                    backup.upload_file(source, '/CloudDrive/test.part')
            self.assertLess(time.monotonic() - start, 2)
            self.assertTrue(source.exists())

    def test_cloud_checksum_rejects_non_hex(self):
        bad = subprocess.CompletedProcess([], 0, stdout='z' * 64 + ' file', stderr='')
        with patch.object(backup, 'run_command', return_value=bad), self.assertRaises(backup.BackupError):
            backup.cloud_sha256('/CloudDrive/test')

    def test_cloud_nonzero_upload_is_failure(self):
        with tempfile.NamedTemporaryFile() as source:
            result = subprocess.CompletedProcess([], 7)
            with patch.object(backup.subprocess, 'run', return_value=result), self.assertRaises(backup.BackupError):
                backup.upload_file(Path(source.name), '/CloudDrive/test.part')


if __name__ == '__main__':
    unittest.main()
