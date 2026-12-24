import hashlib
from unittest.mock import AsyncMock

import pytest

from memorybridge.config import Settings
from memorybridge.search_index import search_point_id
from memorybridge.service import MemoryService


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["missing_collection", "missing_point", "stale_point", "model_change"])
async def test_indexed_source_is_repaired_after_restore(mode):
    service = MemoryService(Settings(embed_base_url="http://embedding.invalid", embed_dim=2))
    generation = service.settings.fallback_generation(2)
    source = {"id": "a", "payload": {
        "content": "retained source", "content_hash": "abc", "seq": 42,
        "index_status": "indexed", "embedding_model": service.settings.embed_model,
        "fallback_collection": generation,
    }}
    if mode == "model_change":
        source["payload"]["embedding_model"] = "old-model"
    await service.qdrant.close()
    service.qdrant = AsyncMock()
    service.qdrant.get_point.return_value = None
    service.search_index.qdrant = service.qdrant
    service.qdrant.scroll.return_value = ([source], None)
    service.qdrant.collection_exists.return_value = mode != "missing_collection"
    async def get_points(collection, point_ids, *, with_vector=False):
        if collection == generation and mode == "stale_point":
            return [{"id": "a", "payload": {**source["payload"], "content_hash": "stale"}}]
        return []

    service.qdrant.get_points.side_effect = get_points
    service.embedder.embed = AsyncMock(return_value=[0.1, 0.2])
    service.search_index.upsert_source_vector = AsyncMock(return_value=True)
    try:
        result = await service.index_pending()
        assert result == {
            "indexed": 1, "failed": 0, "skipped": 0, "search_indexed": 1, "search_failed": 0,
        }
        service.qdrant.upsert_vector_point.assert_awaited_once()
        assert service.qdrant.upsert_vector_point.await_args.args[:2] == (generation, "a")
        assert source["payload"]["seq"] == 42
        service.qdrant.delete_collection.assert_not_awaited()
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_healthy_index_does_not_reembed_and_failed_repair_is_retryable():
    service = MemoryService(Settings(embed_base_url="http://embedding.invalid", embed_dim=2))
    source = {"id": "a", "payload": {
        "content": "retained", "content_hash": "abc", "seq": 42,
        "index_status": "indexed", "embedding_model": service.settings.embed_model,
        "fallback_collection": service.settings.fallback_generation(2),
    }}
    await service.qdrant.close()
    service.qdrant = AsyncMock()
    service.qdrant.get_point.return_value = None
    service.search_index.qdrant = service.qdrant
    service.qdrant.collection_exists.return_value = True
    service.qdrant.scroll.return_value = ([source], None)
    search_payload = {
        "content_hash": hashlib.sha256(b"retained").hexdigest(),
        "embedding_model": service.settings.embed_model,
        "embedding_dimension": 2,
        "search_schema_version": 1,
    }

    async def get_points(collection, point_ids, *, with_vector=False):
        if collection == service.settings.fallback_generation(2):
            return [source]
        return [{"id": search_point_id(service.settings.write_collection, "a"), "payload": search_payload}]

    service.qdrant.get_points.side_effect = get_points
    service.search_index.upsert_source_vector = AsyncMock(return_value=True)
    service.embedder.embed = AsyncMock(side_effect=RuntimeError("offline"))
    try:
        assert (await service.index_pending())["indexed"] == 0
        service.embedder.embed.assert_not_awaited()
        service.qdrant.get_points.side_effect = lambda *args, **kwargs: []
        assert (await service.index_pending())["failed"] == 1
        service.qdrant.set_payload.assert_not_awaited()
        service.embedder.embed.side_effect = None
        service.embedder.embed.return_value = [0.1, 0.2]
        assert (await service.index_pending())["indexed"] == 1
    finally:
        await service.close()
