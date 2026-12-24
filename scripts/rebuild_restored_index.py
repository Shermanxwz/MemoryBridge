#!/usr/bin/env python3
"""ISOLATED ONLY: deterministic fake embedding verifies rebuild mechanics, not semantics."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import socket
from pathlib import Path

from memorybridge.config import Settings
from memorybridge.models import utc_now
from memorybridge.search_index import extract_search_content, search_point_id
from memorybridge.service import SEQ_POINT_ID, MemoryService

ROOT = Path('/evidence')
SOURCES = ('memorybridge_raw', 'legacy_memory')
MODEL = 'isolated-sha256-fake-NOT-semantic-v1'


class DeterministicFakeEmbedding:
    async def embed_many(self, texts):
        return [await self.embed(text) for text in texts]

    async def embed(self, text):
        digest = hashlib.sha256(text.encode('utf-8', errors='replace')).digest()
        return [(int.from_bytes(digest[i:i+2], 'big') + 1) / 65536.0 for i in range(0, 16, 2)]

    async def close(self):
        return None


def save(name, obj):
    path = ROOT / name
    path.write_text(json.dumps(obj, sort_keys=True, indent=2) + '\n')
    path.chmod(0o600)


def validate_isolation():
    # Runtime safety gates must remain effective even with python -O.
    if not __debug__:
        raise RuntimeError('verification requires assertions; optimized Python is forbidden')
    if os.getenv('ISOLATED_RESTORE') != '1':
        raise RuntimeError('explicit isolated guard is required')
    if {name for _index, name in socket.if_nameindex()} != {'lo'}:
        raise RuntimeError('non-loopback network interface forbidden')
    routes = Path('/proc/net/route').read_text().splitlines()[1:]
    if any(len(line.split()) < 2 or line.split()[1] == '00000000' for line in routes):
        raise RuntimeError('outbound default route forbidden')


async def main():
    validate_isolation()
    settings = Settings(qdrant_url='http://127.0.0.1:6333', qdrant_api_key='',
                        write_collection='memorybridge_raw', source_collections=('legacy_memory',),
                        meta_collection='restore_verify_rebuild_meta',
                        fallback_collection='restore_verify_fallback', vector_collections=(),
                        search_index_collection='restore_verify_search', search_index_dim=8,
                        search_v2_enabled=True, search_reuse_vector_collections=(),
                        search_index_batch_size=128, embed_base_url='', embed_api_key='',
                        embed_model=MODEL, embed_dim=8, vault_enabled=False,
                        archive_dir=ROOT / 'model-free-archive')
    service = MemoryService(settings)
    service.embedder = DeterministicFakeEmbedding()
    service.search_index.embedder = service.embedder
    result = {'schema': 1, 'model_calls': 0, 'semantic_quality_validated': False,
              'embedding': MODEL, 'started_at': utc_now(),
              'consumer_cursor_strategy': 'Discard every restored consumer ACK and derived checkpoint; use fresh isolated rebuild metadata. Original restored meta remains unchanged.'}
    try:
        assert not await service.qdrant.collection_exists(settings.meta_collection), 'fresh test metadata required'
        await service.ensure()
        assert await service.qdrant.count(settings.meta_collection) == 0
        restored = json.loads((ROOT / 'restored-original.json').read_text())
        raw_max = restored['collections']['memorybridge_raw']['seq_max']
        clock = restored['collections']['memorybridge_meta']['allocation_clock']
        floor = max(raw_max, clock)
        await service.qdrant.upsert_payload_point(settings.meta_collection, SEQ_POINT_ID,
                    {'kind': 'sequence_clock', 'last_seq': floor, 'updated_at': utc_now()})
        next_seq = await service._next_seq()
        assert next_seq > floor
        result['allocation_safe'] = {'restored_raw_max': raw_max, 'restored_clock': clock,
                                     'floor': floor, 'test_next_seq': next_seq, 'greater_than_floor': True}
        result['phase'] = 'backfill'
        save('rebuild-progress.json', result)
        rebuilt = await service.backfill_search_index(page_size=256, batch_size=128, reconcile=True)
        result['backfill'] = rebuilt
        result['phase'] = 'validate_every_source'
        save('rebuild-progress.json', result)
        generation = rebuilt['generation']
        checked = {}
        for source in SOURCES:
            offset = None
            totals = {'source': 0, 'searchable': 0, 'skipped_no_searchable_content': 0,
                      'id_payload_content_hash_verified': 0}
            while True:
                points, offset = await service.qdrant.scroll(source, limit=256, offset=offset, with_vector=False)
                ids = [search_point_id(source, point['id']) for point in points]
                indexed = {str(point['id']): point for point in await service.qdrant.get_points(generation, ids, with_vector=True)}
                for point in points:
                    totals['source'] += 1
                    content = extract_search_content(point.get('payload') or {})
                    if content is None:
                        totals['skipped_no_searchable_content'] += 1
                        assert search_point_id(source, point['id']) not in indexed
                        continue
                    totals['searchable'] += 1
                    target = indexed[search_point_id(source, point['id'])]
                    payload = target['payload']
                    assert payload['source_collection'] == source
                    assert payload['source_id'] == str(point['id'])
                    assert payload['content'] == content
                    assert payload['content_hash'] == hashlib.sha256(content.encode('utf-8', errors='replace')).hexdigest()
                    assert payload['embedding_model'] == MODEL
                    assert payload['embedding_dimension'] == 8
                    assert len(target['vector']) == 8
                    totals['id_payload_content_hash_verified'] += 1
                if offset is None:
                    break
            checked[source] = totals
        result['full_source_verification'] = checked
        assert rebuilt['search_index']['coverage_complete']
        assert rebuilt['search_index']['failed'] == 0
        assert rebuilt['search_index']['pending'] == 0
        assert rebuilt['search_index']['indexed_count'] == sum(row['searchable'] for row in checked.values())
        result['phase'] = 'idempotent_reconciliation'
        save('rebuild-progress.json', result)
        replay = await service.backfill_search_index(page_size=256, batch_size=128, reconcile=True)
        result['idempotent_reconciliation'] = replay
        for source, totals in checked.items():
            assert replay['sources'][source]['indexed'] == 0
            assert replay['sources'][source]['already_indexed'] == totals['searchable']
            assert replay['sources'][source]['failed'] == 0
        assert replay['search_index']['coverage_complete']
        result['phase'] = 'complete'
        result['ok'] = True
        result['completed_at'] = utc_now()
        save('rebuild-result.json', result)
        print(json.dumps(result, sort_keys=True))
    finally:
        await service.close()


if __name__ == '__main__':
    asyncio.run(main())
