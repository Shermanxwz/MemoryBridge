import asyncio
from unittest.mock import AsyncMock

import pytest

from memorybridge.backup_status import now, publish
from memorybridge.config import Settings
from memorybridge.models import MemoryPut, SearchHit, SearchResult
from memorybridge.service import MemoryService


@pytest.mark.asyncio
async def test_archive_health_describes_verified_sources_not_missing_transcripts(tmp_path):
    settings = Settings(archive_dir=tmp_path, backup_status_jobs=("memorybridge",),
                        qdrant_url="http://127.0.0.1:1")
    publish("memorybridge", ok=True, directory=tmp_path / "backup-status", evidence={
        "collections": {"memorybridge_raw": {"verified_at": now(), "checksum_verified": True}},
        "checks": {"capture": {"verified_at": now(), "check_passed": False}}})
    service = MemoryService(settings)
    try:
        service.ensure = AsyncMock(return_value=None)
        service.qdrant.list_collections = AsyncMock(return_value=[])
        service.qdrant.collection_exists = AsyncMock(return_value=False)
        service.qdrant.scroll = AsyncMock(return_value=([], None))
        service._head_seq = AsyncMock(return_value=0)
        service.search_index.status = AsyncMock(return_value={"coverage_complete": False})
        result = await service.status()
        assert result["archive"]["memorybridge_raw"]["healthy"] is True
        assert result["backup"]["healthy"] is False
        assert result["backup"]["source_backups_healthy"] is True
        assert result["backup"]["capture_healthy"] is False
        service.search_index.status.assert_awaited_once_with(settings.all_source_collections)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_search_degrades_vector_to_lexical(monkeypatch):
    service = MemoryService(Settings())

    async def vector_fail(query, limit):
        raise RuntimeError("embedding down")

    async def lexical_ok(query, limit):
        return [SearchHit(id="1", content="config.toml", score=2.0, collection="raw", payload={})]

    monkeypatch.setattr(service, "_vector_search", vector_fail)
    monkeypatch.setattr(service, "_lexical_search", lexical_ok)
    result = await service.search("config.toml", limit=5)
    assert result.mode == "lexical"
    assert result.degraded is True
    assert result.hits[0].id == "1"
    await service.close()


@pytest.mark.asyncio
async def test_search_degrades_to_raw_when_indexes_fail(monkeypatch):
    service = MemoryService(Settings())

    async def vector_fail(query, limit):
        raise RuntimeError("embedding down")

    async def lexical_empty(query, limit):
        return []

    async def recent(limit):
        return [{"id": "r", "content": "recent", "collection": "raw", "payload": {}}]

    monkeypatch.setattr(service, "_vector_search", vector_fail)
    monkeypatch.setattr(service, "_lexical_search", lexical_empty)
    monkeypatch.setattr(service, "recent", recent)
    result = await service.search("anything", limit=5)
    assert result.mode == "raw"
    assert result.degraded is True
    assert result.hits[0].content == "recent"
    await service.close()


@pytest.mark.asyncio
async def test_v2_query_is_gated_on_complete_coverage(monkeypatch):
    service = MemoryService(Settings(search_v2_enabled=True))
    legacy = SearchResult(mode="lexical", degraded=True, hits=[])
    status = {"coverage_complete": False, "pending": 1, "failed": 0}
    monkeypatch.setattr(service.search_index, "status", AsyncMock(return_value=status))
    monkeypatch.setattr(service, "_legacy_search", AsyncMock(return_value=legacy))
    monkeypatch.setattr(
        service.search_index,
        "hybrid_search",
        AsyncMock(return_value=([], {"retrieval_paths": {"vector": True, "text": True}}, False)),
    )

    result = await service.search("query")
    assert result.strategy == "legacy"
    assert result.coverage_complete is False
    assert result.degraded is True
    service.search_index.hybrid_search.assert_not_awaited()
    service.search_index.status.assert_awaited_once_with(
        service.settings.all_source_collections, include_details=False
    )

    status["coverage_complete"] = True
    legacy = SearchResult(mode="lexical", degraded=False, hits=[])
    result = await service.search("query")
    assert result.strategy == "hybrid"
    assert result.coverage_complete is True
    assert result.degraded is False
    service.search_index.hybrid_search.assert_awaited_once()
    service.search_index.status.assert_awaited_with(
        service.settings.all_source_collections, include_details=False
    )
    await service.close()


class _ConcurrentPutQdrant:
    def __init__(self) -> None:
        self.points: dict[tuple[str, str], dict] = {}
        self.write_upserts = 0

    async def ensure_vectorless_collection(self, _collection):
        return None

    async def ensure_integer_index(self, _collection, _key):
        return None

    async def get_point(self, collection, point_id):
        if collection == "memorybridge_raw":
            # Yield here so the regression fails reliably if the service loses its
            # first-writer critical section.
            await asyncio.sleep(0)
        payload = self.points.get((collection, point_id))
        return {"id": point_id, "payload": dict(payload)} if payload is not None else None

    async def upsert_payload_point(self, collection, point_id, payload):
        await asyncio.sleep(0)
        self.points[(collection, point_id)] = dict(payload)
        if collection == "memorybridge_raw":
            self.write_upserts += 1

    async def close(self):
        return None


@pytest.mark.asyncio
async def test_concurrent_idempotent_put_is_first_writer_wins():
    service = MemoryService(Settings())
    fake = _ConcurrentPutQdrant()
    await service.qdrant.close()
    service.qdrant = fake

    first = MemoryPut(
        content="first",
        source_agent="chatgpt",
        session_id="session",
        idempotency_key="same-operation",
    )
    retry = MemoryPut(
        content="different retry payload",
        source_agent="chatgpt",
        session_id="session",
        idempotency_key="same-operation",
    )

    a, b = await asyncio.gather(service.put(first), service.put(retry))

    assert a["id"] == b["id"]
    assert a["seq"] == b["seq"]
    assert {a["duplicate"], b["duplicate"]} == {False, True}
    assert fake.write_upserts == 1
    stored = fake.points[(service.settings.write_collection, a["id"])]
    assert stored["content"] == "first"
    await service.close()


@pytest.mark.asyncio
async def test_unified_only_indexing_skips_legacy_fallback_writes():
    from tests.test_embedding_resilience import Store

    class _Embed:
        async def embed(self, text: str, *, timeout=None):
            return [0.25, 0.5, 0.75, 1.0]

        async def embed_many(self, texts: list[str], *, timeout=None):
            return [[0.25, 0.5, 0.75, 1.0] for _ in texts]

        async def close(self):
            pass

    settings = Settings(
        write_collection="raw",
        meta_collection="meta",
        source_collections=(),
        fallback_collection="",
        embed_base_url="http://127.0.0.1:11434/v1",
        embed_model="qwen3-embedding:0.6b",
        embed_dim=4,
        search_v2_enabled=True,
        search_index_dim=4,
    )
    service = MemoryService(settings)
    await service.close()
    fake = Store()
    service.qdrant = fake
    service.embedder = _Embed()
    service.search_index.qdrant = fake
    service.search_index.embedder = service.embedder
    service.living_truth.qdrant = fake
    service.living_truth.embedder = service.embedder

    put = await service.put(MemoryPut(content="unified single write", source_agent="codex"))
    res = await service.index_pending(limit=10, only_unindexed=True)
    assert res["indexed"] == 1
    assert res["search_indexed"] == 1
    assert res["failed"] == 0
    assert not any("fallback" in name for name in fake.data)
    gen = settings.search_generation(4)
    assert gen in fake.data
    assert len(fake.data[gen]) == 1
    raw_payload = fake.data["raw"][put["id"]]["payload"]
    assert raw_payload["index_status"] == "indexed"
    assert raw_payload["search_collection"] == gen
    # Second reconcile pass sees zero pending items.
    res2 = await service.index_pending(limit=10, only_unindexed=False)
    assert res2["indexed"] == 0

