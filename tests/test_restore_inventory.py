from __future__ import annotations

import hashlib
import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch

path = Path(__file__).resolve().parents[1] / 'scripts' / 'verify_restored_sources.py'
spec = importlib.util.spec_from_file_location('verify_restored_sources', path)
inventory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inventory)


class InventoryTests(unittest.TestCase):
    def test_stream_matches_canonical_sorted_reference(self):
        rows = [
            {'id': 'a', 'payload': {'seq': 1, 'content': '测试'}, 'vector': [1.0, 0.5]},
            {'id': 'b', 'payload': {'kind': 'sequence_clock', 'last_seq': 2}, 'vector': {}},
            {'id': 'c', 'payload': {'kind': 'consumer_ack', 'cursor': 1}, 'vector': {}},
        ]
        responses = [{'count': 3}, {'points': rows[1:], 'next_page_offset': 'b'},
                     {'points': rows[:1], 'next_page_offset': None}, {'count': 3}]
        with patch.object(inventory, 'request', side_effect=responses):
            result = inventory.fingerprint('http://127.0.0.1:6333', 'test')
        expected = hashlib.sha256(b''.join(
            inventory.canonical({'id': row['id'], 'payload': row['payload']}) + b'\n'
            for row in rows)).hexdigest()
        self.assertEqual(result['point_id_payload_sha256'], expected)
        self.assertTrue(result['count_stable'])
        self.assertEqual(result['seq_max'], 1)
        self.assertEqual(result['allocation_clock'], 2)
        self.assertEqual(result['consumer_ack_count'], 1)

    def test_duplicate_point_ids_fail_closed(self):
        responses = [{'count': 2}, {'points': [{'id': 'a'}, {'id': 'a'}], 'next_page_offset': None}]
        with (
            patch.object(inventory, 'request', side_effect=responses),
            self.assertRaisesRegex(RuntimeError, 'Duplicate point id'),
        ):
            inventory.fingerprint('http://127.0.0.1:6333', 'test')

    def test_count_drift_is_visible(self):
        responses = [{'count': 1}, {'points': [{'id': 'a'}], 'next_page_offset': None}, {'count': 2}]
        with patch.object(inventory, 'request', side_effect=responses):
            result = inventory.fingerprint('http://127.0.0.1:6333', 'test')
        self.assertFalse(result['count_stable'])

    def test_pagination_loop_fails_closed(self):
        responses = [{'count': 3}, {'points': [{'id': 'a'}], 'next_page_offset': 'cursor'},
                     {'points': [{'id': 'b'}], 'next_page_offset': 'cursor'}]
        with (
            patch.object(inventory, 'request', side_effect=responses),
            self.assertRaisesRegex(RuntimeError, 'Repeated pagination cursor'),
        ):
            inventory.fingerprint('http://127.0.0.1:6333', 'test')


if __name__ == '__main__':
    unittest.main()
