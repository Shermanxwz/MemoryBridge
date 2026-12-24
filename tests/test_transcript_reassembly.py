from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'verify_transcript_reassembly.py'
SPEC = importlib.util.spec_from_file_location('verify_transcript_reassembly', SCRIPT)
VERIFIER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VERIFIER)


def record(session, index, count, content, seq):
    return {'session_id': session, 'source_agent': 'claude-code', 'role': 'transcript',
            'metadata': {'chunk_index': index, 'chunk_count': count}, 'content': content, 'seq': seq}


class TranscriptReassemblyTests(unittest.TestCase):
    def setUp(self):
        self.rows = [{'seq': 1}, record('first', 1, 2, 'B', 12), record('second', 0, 1, 'C', 13), record('first', 0, 2, 'A', 11)]
        self.expected = {'sessions': [{'session_id': name, 'chunks': count,
                                      'source_normalized_sha256': hashlib.sha256(text).hexdigest(),
                                      'source_original_sha256': hashlib.sha256(text).hexdigest()}
                                     for name, count, text in [('first', 2, b'AB'), ('second', 1, b'C')]]}

    def verify(self, rows=None, expected=None):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'inventory.sqlite3'
            database = sqlite3.connect(path)
            database.execute('CREATE TABLE points (payload BLOB)')
            database.executemany('INSERT INTO points VALUES(?)', [(json.dumps({'payload': row}).encode(),) for row in (self.rows if rows is None else rows)])
            database.commit()
            database.close()
            return VERIFIER.verify(path, self.expected if expected is None else expected, 10)

    def test_complete_unordered_chunks_reassemble_byte_exactly(self):
        result = self.verify()
        self.assertTrue(result['ok'])
        self.assertEqual(result['raw_count'], 4)
        self.assertEqual(result['new_transcript_records'], 3)
        self.assertTrue(all(item['matches_original_source_bytes'] for item in result['sessions']))

    def test_missing_index_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, 'indices are incomplete'):
            self.verify(self.rows[:-1])

    def test_duplicate_index_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, 'duplicate transcript chunk'):
            self.verify([*self.rows, self.rows[-1]])

    def test_unapproved_new_record_fails_closed(self):
        rows = copy.deepcopy(self.rows)
        rows[1]['source_agent'] = 'other-agent'
        with self.assertRaisesRegex(RuntimeError, 'outside approved transcript scope'):
            self.verify(rows)

    def test_reassembly_digest_mismatch_fails_closed(self):
        expected = copy.deepcopy(self.expected)
        expected['sessions'][0]['source_normalized_sha256'] = '0' * 64
        with self.assertRaisesRegex(RuntimeError, 'SHA-256 mismatch'):
            self.verify(expected=expected)


if __name__ == '__main__':
    unittest.main()
