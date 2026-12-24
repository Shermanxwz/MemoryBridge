import json
from unittest.mock import AsyncMock

import pytest

from memorybridge.config import Settings
from memorybridge.models import SearchHit, SearchResult
from memorybridge.server import build_server


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["vector", "lexical", "raw"])
async def test_search_returns_full_content_once_without_changing_records(monkeypatch, mode):
    server = build_server(Settings())
    service = server._memorybridge_service
    content = "完整中文正文，保留所有细节。\n" * 1000
    payload = {"content": content, "source_id": "source-1", "metadata": {"topic": "migration"}}
    record = {"id": "source-1", "collection": "raw", "content": content, "payload": payload}
    result = SearchResult(
        mode=mode,
        degraded=mode != "vector",
        hits=[SearchHit(
            id="index-1", content=content, score=0.9, collection="index", payload=payload,
            source_id="source-1", source_collection="raw",
        )],
        diagnostics={"test": True},
    )
    original = result.model_dump()
    monkeypatch.setattr(service, "search", AsyncMock(return_value=result))
    monkeypatch.setattr(service, "get", AsyncMock(return_value=record))
    try:
        response = await server.call_tool("memory_search", {"query": "migration", "limit": 12})
        assert response.is_error is False
        data = json.loads(response.content[0].text)
        expected = result.model_dump()
        del expected["hits"][0]["payload"]["content"]
        assert data == expected
        assert result.model_dump() == original
        assert data["hits"][0]["content"] == content
        assert len(json.dumps(data, ensure_ascii=False).encode()) < (
            len(json.dumps(original, ensure_ascii=False).encode()) * 0.6
        )
        hit = data["hits"][0]
        fetched = await server.call_tool("memory_get", {
            "memory_id": hit["source_id"], "collection": hit["source_collection"],
        })
        assert fetched.is_error is False
        fetched_data = json.loads(fetched.content[0].text)
        assert fetched_data == record
        assert fetched_data["payload"]["content"] == content
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {}, {"content": None}, {"content": "additional text"},
    {"content": {"section": "additional text"}}, {"content": ["additional text"]},
])
async def test_search_preserves_nonduplicate_payload_content(monkeypatch, payload):
    server = build_server(Settings())
    service = server._memorybridge_service
    result = SearchResult(mode="vector", degraded=False, hits=[
        SearchHit(id="1", content="full text", score=0.8, collection="raw", payload=payload),
    ])
    monkeypatch.setattr(service, "search", AsyncMock(return_value=result))
    try:
        response = await server.call_tool("memory_search", {"query": "text"})
        assert response.is_error is False
        assert json.loads(response.content[0].text) == result.model_dump()
    finally:
        await service.close()
