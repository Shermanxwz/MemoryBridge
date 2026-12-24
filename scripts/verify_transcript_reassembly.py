#!/usr/bin/env python3
"""Read-only transcript reconstruction proof; never prints transcript contents."""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path


def verify(database_path, expected, original_cursor):
    sessions = {row['session_id']: row for row in expected['sessions']}
    if len(sessions) != 2:
        raise RuntimeError('exactly two authorized transcript sessions are required')
    groups = {session: {} for session in sessions}
    total = new_count = 0
    with closing(sqlite3.connect(Path(database_path).resolve().as_uri() + '?mode=ro', uri=True)) as database:
        for (blob,) in database.execute('SELECT payload FROM points'):
            payload = json.loads(blob)['payload']
            total += 1
            if int(payload.get('seq', 0)) <= original_cursor:
                continue
            new_count += 1
            session = payload.get('session_id')
            if session not in groups or payload.get('source_agent') != 'claude-code' or payload.get('role') != 'transcript':
                raise RuntimeError('unexpected record outside approved transcript scope')
            metadata = payload.get('metadata') or {}
            index = metadata.get('chunk_index')
            count = metadata.get('chunk_count')
            if type(index) is not int or type(count) is not int or count != sessions[session]['chunks'] or not 0 <= index < count:
                raise RuntimeError('invalid transcript chunk coordinates')
            if index in groups[session]:
                raise RuntimeError('duplicate transcript chunk index')
            content = payload.get('content')
            if not isinstance(content, str):
                raise TypeError('transcript content is not text')
            groups[session][index] = content.encode('utf-8', errors='replace')
    proof = []
    for session, wanted in sessions.items():
        chunks = groups[session]
        if set(chunks) != set(range(wanted['chunks'])):
            raise RuntimeError('transcript chunk indices are incomplete')
        digest = hashlib.sha256()
        size = 0
        for index in range(wanted['chunks']):
            digest.update(chunks[index])
            size += len(chunks[index])
        hexdigest = digest.hexdigest()
        if hexdigest != wanted['source_normalized_sha256']:
            raise RuntimeError('reconstructed transcript SHA-256 mismatch')
        original_hash = wanted.get('source_original_sha256')
        proof.append({'session_id': session, 'chunks': len(chunks), 'indices_complete': True,
                      'reassembled_bytes': size, 'reassembled_sha256': hexdigest,
                      'matches_normalized_preserved_source': True,
                      'matches_original_source_bytes': hexdigest == original_hash if original_hash else None})
    expected_new_count = sum(row['chunks'] for row in sessions.values())
    if new_count != expected_new_count:
        raise RuntimeError('new-record total does not match authorized chunks')
    return {'schema': 1, 'ok': True, 'raw_count': total, 'new_transcript_records': new_count,
            'unexpected_new_records': 0, 'original_cursor': original_cursor, 'sessions': proof,
            'verified_at': datetime.datetime.now(datetime.UTC).isoformat()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inventory-database', type=Path, required=True)
    parser.add_argument('--expected', type=Path, required=True)
    parser.add_argument('--original-cursor', type=int, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = verify(args.inventory_database, json.loads(args.expected.read_text()), args.original_cursor)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    args.output.chmod(0o600)
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
