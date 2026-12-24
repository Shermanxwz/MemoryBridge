from __future__ import annotations

import time
from typing import Any

import pytest

from memorybridge.config import Settings
from memorybridge.embedding import EmbeddingUnavailable
from memorybridge.lexical import tokens
from memorybridge.search_index import (
    SearchIndexManager,
    extract_search_content,
    project_vector,
    search_point_id,
)


class FakeQdrant:
    def __init__(self, sources: dict[str, list[dict[str, Any]]]):
        self.collections: dict[str, dict[str, Any]] = {
            name: {"points": {str(row["id"]): dict(row) for row in rows}}
            for name, rows in sources.items()
        }
        self.payload_indexes: dict[str, dict[str, Any]] = {}

    async def collection_exists(self, name: str) -> bool:
        return name in self.collections

    async def ensure_vector_collection(self, name: str, *, size: int, distance: str = "Cosine"):
        self.collections.setdefault(
            name,
            {"points": {}, "size": size, "distance": distance},
        )

    async def collection_info(self, name: str):
        collection = self.collections[name]
        return {
            "config": {"params": {"vectors": {
                "size": collection.get("size"), "distance": collection.get("distance"),
            }}},
            "payload_schema": {
                field: {"data_type": schema if isinstance(schema, str) else schema["type"]}
                for field, schema in self.payload_indexes.get(name, {}).items()
            },
        }

    async def ensure_payload_index(self, collection: str, field: str, schema: Any):
        self.collections.setdefault(collection, {"points": {}})
        self.payload_indexes.setdefault(collection, {})[field] = schema

    async def count(self, collection: str, *, filter_=None) -> int:
        points = list(self.collections[collection]["points"].values())
        return len([point for point in points if self._matches(point, filter_)])

    async def get_point(self, collection: str, point_id: str | int):
        return self.collections.get(collection, {"points": {}})["points"].get(str(point_id))

    async def get_points(self, collection: str, point_ids: list[str | int], *, with_vector=False):
        points = self.collections.get(collection, {"points": {}})["points"]
        return [points[str(point_id)] for point_id in point_ids if str(point_id) in points]

    async def upsert_payload_point(self, collection: str, point_id: str | int, payload: dict[str, Any]):
        self.collections.setdefault(collection, {"points": {}})["points"][str(point_id)] = {
            "id": point_id, "payload": dict(payload),
        }

    async def delete_point(self, collection: str, point_id: str | int):
        self.collections.get(collection, {"points": {}})["points"].pop(str(point_id), None)

    async def upsert_vector_points(self, collection: str, points: list[dict[str, Any]]):
        target = self.collections[collection]["points"]
        for point in points:
            target[str(point["id"])] = dict(point)

    async def scroll(self, collection: str, *, limit=100, offset=None, filter_=None, with_vector=False):
        rows = sorted(
            self.collections[collection]["points"].values(),
            key=lambda point: str(point["id"]),
        )
        rows = [point for point in rows if self._matches(point, filter_)]
        start = int(offset or 0)
        page = rows[start:start + limit]
        if not with_vector:
            page = [{key: value for key, value in row.items() if key != "vector"} for row in page]
        next_offset = start + len(page) if start + len(page) < len(rows) else None
        return page, next_offset

    async def query_vector(self, collection: str, vector: list[float], *, limit: int):
        points = list(self.collections[collection]["points"].values())
        return [{**point, "score": point.get("test_score", 0.9)} for point in points[:limit]]

    @staticmethod
    def _matches(point, filter_):
        if not filter_:
            return True
        payload = point.get("payload") or {}
        for condition in filter_.get("must", []):
            key = condition["key"]
            if "match" in condition:
                match = condition["match"]
                if "value" in match and payload.get(key) != match["value"]:
                    return False
                if "any" in match and not set(match["any"]).intersection(payload.get(key) or []):
                    return False
            if "range" in condition:
                value = payload.get(key)
                if value is None or value > condition["range"].get("lte", value):
                    return False
        if filter_.get("should"):
            content = str(payload.get("content", "")).casefold()
            matched = False
            for condition in filter_["should"]:
                match = condition["match"]
                if condition["key"] == "exact_terms":
                    matched |= bool(set(match["any"]).intersection(payload.get("exact_terms") or []))
                else:
                    terms = match["text_any"].casefold().split()
                    matched |= any(term in content for term in terms)
            return matched
        return True


class FakeEmbedder:
    def __init__(self):
        self.calls: list[list[str]] = []
        self.reject_bad = True

    async def embed_many(self, texts: list[str], **_kwargs) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.reject_bad and "bad-record" in texts:
            raise EmbeddingUnavailable("invalid item", status_code=400)
        return [[1.0, float(len(text) % 7 + 1)] for text in texts]

    async def embed(self, _text: str) -> list[float]:
        return [1.0, 1.0]


def settings() -> Settings:
    return Settings(
        write_collection="memorybridge_raw",
        source_collections=("legacy_memory",),
        meta_collection="memorybridge_meta",
        embed_model="test-qwen",
        embed_dim=2,
        search_index_batch_size=4,
    )


@pytest.mark.asyncio
async def test_backfill_resumes_idempotently_without_mutating_sources():
    sources = {
        "memorybridge_raw": [{"id": "new-1", "payload": {"content": "new memory"}}],
        "legacy_memory": [
            {"id": 1, "payload": {"user_msg": "旧记忆：服务器地址 10.2.3.4"}},
            {"id": "legacy-2", "payload": {"content": "old project alpha"}},
            {"id": "legacy-3", "payload": {"content": "old project beta"}},
        ],
    }
    source_snapshot = repr(sources)
    qdrant = FakeQdrant(sources)
    embedder = FakeEmbedder()
    manager = SearchIndexManager(settings(), qdrant, embedder)

    partial = await manager.backfill(
        source_collections=("legacy_memory",), page_size=2, max_pages=1,
    )
    assert partial["search_index"]["by_source"]["legacy_memory"]["indexed"] == 2
    assert partial["search_index"]["by_source"]["legacy_memory"]["pending"] == 1
    assert not partial["search_index"]["coverage_complete"]

    finished = await manager.backfill(source_collections=("legacy_memory",), page_size=2)
    assert finished["search_index"]["query_enabled"] is False
    assert finished["search_index"]["by_source"]["legacy_memory"] == {
        "source": 3,
        "indexed": 3,
        "reused_vectors": 0,
        "pending": 0,
        "failed": 0,
        "skipped": 0,
        "backfill_complete": True,
        "coverage_complete": True,
    }
    calls_after_backfill = len(embedder.calls)
    rerun = await manager.backfill(source_collections=("legacy_memory",), page_size=2)
    assert rerun["pages_this_run"] == 0
    assert len(embedder.calls) == calls_after_backfill
    assert repr(sources) == source_snapshot


@pytest.mark.asyncio
async def test_bad_record_isolated_and_retryable_without_rewriting_sources(monkeypatch):
    sources = {"legacy_memory": [
        {"id": "a", "payload": {"content": "good record"}},
        {"id": "b", "payload": {"content": "bad-record"}},
        {"id": "c", "payload": {"content": "another good record"}},
    ]}
    original = repr(sources)
    qdrant = FakeQdrant(sources)
    embedder = FakeEmbedder()
    manager = SearchIndexManager(settings(), qdrant, embedder)
    await manager.ensure_collection()

    result = await manager.index_records("legacy_memory", sources["legacy_memory"], batch_size=3)
    assert result == {"indexed": 2, "already_indexed": 0, "failed": 1, "skipped": 0}
    assert (await manager.status(("legacy_memory",)))["failed"] == 1

    embedder.reject_bad = False
    now = time.time()
    monkeypatch.setattr("memorybridge.search_index.time.time", lambda: now + 10)
    retried = await manager.retry_failures(limit=10, batch_size=3, force=True)
    assert retried == {"retried": 1, "indexed": 1, "failed": 0, "missing_source": 0}
    assert (await manager.status(("legacy_memory",)))["failed"] == 0
    assert repr(sources) == original
    assert await qdrant.get_point(
        settings().search_generation(2), search_point_id("legacy_memory", "b")
    ) is not None


@pytest.mark.asyncio
async def test_transient_embedding_outage_does_not_advance_backfill_checkpoint():
    source_rows = [
        {"id": f"legacy-{index}", "payload": {"content": f"memory record {index}"}}
        for index in range(5)
    ]
    qdrant = FakeQdrant({"legacy_memory": source_rows})
    embedder = FakeEmbedder()
    manager = SearchIndexManager(settings(), qdrant, embedder)

    async def unavailable(_texts, **_kwargs):
        raise EmbeddingUnavailable("upstream unavailable", status_code=524)

    embedder.embed_many = unavailable
    with pytest.raises(EmbeddingUnavailable):
        await manager.backfill(source_collections=("legacy_memory",), page_size=5)
    checkpoint = await manager._checkpoint("legacy_memory")
    assert checkpoint["cursor"] is None
    assert checkpoint["complete"] is False
    assert await qdrant.count(settings().search_generation(2)) == 0

    embedder.embed_many = FakeEmbedder().embed_many
    # Restarting/retrying does not bypass the persisted provider cooldown.
    await qdrant.delete_point(settings().meta_collection, manager._cooldown_id())
    completed = await manager.backfill(source_collections=("legacy_memory",), page_size=5)
    assert completed["search_index"]["coverage_complete"] is True


@pytest.mark.asyncio
async def test_hybrid_search_prefers_exact_identifier_and_drops_low_vector_scores():
    sources = {
        "memorybridge_raw": [{"id": "new", "payload": {"content": "production server 10.4.5.6"}}],
        "legacy_memory": [{"id": "old", "payload": {"content": "production server connection notes"}}],
    }
    qdrant = FakeQdrant(sources)
    manager = SearchIndexManager(settings(), qdrant, FakeEmbedder())
    await manager.backfill(source_collections=("memorybridge_raw", "legacy_memory"))
    generation = settings().search_generation(2)
    indexed = qdrant.collections[generation]["points"]
    for point in indexed.values():
        point["test_score"] = 0.8 if point["payload"]["source_id"] == "old" else 0.6

    hits, diagnostics, degraded = await manager.hybrid_search("10.4.5.6", limit=5, min_score=0.45)
    assert not degraded
    assert diagnostics["retrieval_paths"] == {"vector": True, "text": True}
    assert hits[0].source_collection == "memorybridge_raw"
    assert hits[0].match_type == "text_exact"
    assert len({(hit.source_collection, hit.source_id) for hit in hits}) == len(hits)

    for point in indexed.values():
        point["test_score"] = 0.2
    no_match, _diagnostics, _degraded = await manager.hybrid_search(
        "zzzz-unmatchable-query", limit=5, min_score=0.45
    )
    assert no_match == []


def test_content_extraction_does_not_index_operational_metadata_as_memory():
    assert extract_search_content({"user_msg": "child's first memory"}) == "child's first memory"
    assert extract_search_content({"payload": {"content": "nested memory"}}) == "nested memory"
    assert extract_search_content({"tier": "important", "status": "active"}) is None


@pytest.mark.asyncio
async def test_allowlisted_matching_legacy_vectors_are_reused_but_other_models_reembedded():
    sources = {"legacy_memory": [
        {
            "id": 1,
            "vector": [0.25, 0.75],
            "payload": {"content": "validated legacy qwen vector"},
        },
        {
            "id": 2,
            "vector": [0.5, 0.5],
            "payload": {"content": "explicitly tagged other model", "embedding_model": "nomic-embed-text"},
        },
    ]}
    qdrant = FakeQdrant(sources)
    embedder = FakeEmbedder()
    cfg = Settings(
        write_collection="memorybridge_raw",
        source_collections=("legacy_memory",),
        meta_collection="memorybridge_meta",
        embed_model="test-qwen",
        embed_dim=2,
        search_index_dim=2,
        search_reuse_vector_collections=("legacy_memory",),
    )
    manager = SearchIndexManager(cfg, qdrant, embedder)

    result = await manager.backfill(source_collections=("legacy_memory",), page_size=2)
    generation = cfg.search_generation(2)
    indexed = qdrant.collections[generation]["points"]
    assert result["search_index"]["coverage_complete"] is True
    assert result["search_index"]["by_source"]["legacy_memory"]["reused_vectors"] == 1
    assert len(embedder.calls) == 1
    assert indexed[search_point_id("legacy_memory", 1)]["vector"] == [0.25, 0.75]
    assert indexed[search_point_id("legacy_memory", 1)]["payload"]["embedding_source"] == "validated_source_vector"
    assert indexed[search_point_id("legacy_memory", 2)]["payload"]["embedding_source"] == "qwen_generated"


def test_project_vector_uses_validated_leading_dimensions():
    assert project_vector([1.0, 2.0, 3.0, 4.0], 3) == [1.0, 2.0, 3.0]
    with pytest.raises(EmbeddingUnavailable):
        project_vector([1.0, 2.0], 3)


@pytest.mark.asyncio
async def test_text_search_filters_single_cjk_overlap_but_keeps_exact_identifier():
    qdrant = FakeQdrant({"memorybridge_raw": [], "legacy_memory": []})
    cfg = Settings(
        write_collection="memorybridge_raw",
        source_collections=("legacy_memory",),
        meta_collection="memorybridge_meta",
        embed_model="test-qwen",
        embed_dim=2,
        search_min_text_score=3.0,
    )
    manager = SearchIndexManager(cfg, qdrant, FakeEmbedder())
    generation = await manager.ensure_collection(2)
    rows = [
        {
            "id": "noise",
            "payload": {
                "source_collection": "legacy_memory",
                "source_id": "noise",
                "content": "孩子在大雨之后参加了活动",
                "exact_terms": [],
            },
        },
        {
            "id": "exact",
            "payload": {
                "source_collection": "legacy_memory",
                "source_id": "exact",
                "content": "server address is 10.4.5.6",
                "exact_terms": ["10.4.5.6"],
            },
        },
    ]

    async def candidates(*_args, **_kwargs):
        return rows, None

    qdrant.scroll = candidates
    assert await manager.text_candidates("孩子多大、出生日期、生日、年龄、月龄", limit=8) == []
    exact = await manager.text_candidates("10.4.5.6", limit=8)
    assert len(exact) == 1
    assert exact[0].id == "exact"
    assert generation == cfg.search_generation(2)


def test_cjk_tokenizer_does_not_join_across_punctuation():
    cjk_tokens = tokens("孩子多大、出生日期、生日")
    assert "孩子" in cjk_tokens
    assert "多大" in cjk_tokens
    assert "出生" in cjk_tokens
    assert "生日" in cjk_tokens
    assert "大出" not in cjk_tokens


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payloads,remove_metadata,expected_full,expected_skipped",
    [
        ([{}], False, False, 1),
        ([{"content": "full input"}, {}], False, False, 1),
        ([{"content": "full input"}], False, True, 0),
        ([{"content": "x" * 3000}], False, False, 0),
        ([{"content": "legacy input"}], True, False, 0),
    ],
)
async def test_semantic_complete_requires_every_source_full_input(
    payloads, remove_metadata, expected_full, expected_skipped,
):
    class NestedPayloadQdrant(FakeQdrant):
        @staticmethod
        def _matches(point, filter_):
            payload = dict(point.get("payload") or {})
            metadata = payload.get("embedding_input")
            if isinstance(metadata, dict):
                payload["embedding_input.full_text"] = metadata.get("full_text")
            return FakeQdrant._matches({**point, "payload": payload}, filter_)

    qdrant = NestedPayloadQdrant({
        "legacy_memory": [
            {"id": str(index), "payload": payload}
            for index, payload in enumerate(payloads)
        ],
    })
    manager = SearchIndexManager(settings(), qdrant, FakeEmbedder())
    result = await manager.backfill(source_collections=("legacy_memory",))
    assert result["search_index"]["coverage_complete"] is True
    if remove_metadata:
        for row in qdrant.collections[manager.generation()]["points"].values():
            row["payload"].pop("embedding_input", None)
    status = await manager.status(("legacy_memory",))
    assert status["skipped"] == expected_skipped
    assert status["semantic_input_coverage"]["full_text_complete"] is expected_full


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,expected_complete",
    [
        ("complete", True),
        ("pending", False),
        ("failed", False),
        ("checkpoint_incomplete", False),
        ("checkpoint_generation_changed", False),
        ("source_missing", False),
        ("count_error", False),
    ],
)
async def test_brief_status_preserves_live_coverage_checks(state, expected_complete, monkeypatch):
    source = "legacy_memory"
    qdrant = FakeQdrant({source: [{"id": "old", "payload": {"content": "indexed memory"}}]})
    manager = SearchIndexManager(settings(), qdrant, FakeEmbedder())
    await manager.backfill(source_collections=(source,))
    assert (await manager.status((source,), include_details=False))["coverage_complete"] is True

    if state in {"pending", "failed"}:
        row = {"id": "new", "payload": {"content": "not indexed yet"}}
        qdrant.collections[source]["points"]["new"] = row
        if state == "failed":
            await manager._store_issue(
                kind="search_index_failure", source_collection=source, source_id="new",
                source_payload=row["payload"], reason="provider unavailable",
            )
    elif state.startswith("checkpoint_"):
        await manager._save_checkpoint(source, {
            "generation": "old-generation" if state == "checkpoint_generation_changed" else manager.generation(),
            "complete": state != "checkpoint_incomplete",
        })
    elif state == "source_missing":
        del qdrant.collections[source]
    elif state == "count_error":
        async def unavailable(*_args, **_kwargs):
            raise RuntimeError("count unavailable")

        monkeypatch.setattr(qdrant, "count", unavailable)

    full = await manager.status((source,))
    brief = await manager.status((source,), include_details=False)
    assert full["coverage_complete"] is expected_complete
    assert brief["coverage_complete"] is expected_complete
    assert full["details_included"] is True
    assert "semantic_input_coverage" in full
    expected = {key: value for key, value in full.items() if key != "semantic_input_coverage"}
    expected["details_included"] = False
    expected["by_source"] = {
        name: {key: value for key, value in row.items() if key != "reused_vectors"}
        for name, row in full["by_source"].items()
    }
    assert brief == expected
    if state == "pending":
        assert brief["pending"] == 1
    elif state == "failed":
        assert brief["pending"] == 0
        assert brief["failed"] == 1
    elif state in {"source_missing", "count_error"}:
        assert brief["source_count"] is None
        assert source in brief["errors"]


@pytest.mark.asyncio
async def test_brief_status_does_not_query_optional_provenance_counts(monkeypatch):
    source = "legacy_memory"
    qdrant = FakeQdrant({source: [{"id": "one", "payload": {"content": "indexed memory"}}]})
    manager = SearchIndexManager(settings(), qdrant, FakeEmbedder())
    await manager.backfill(source_collections=(source,))
    original_count = qdrant.count
    calls = []

    async def coverage_count(collection, *, filter_=None):
        fields = {condition["key"] for condition in (filter_ or {}).get("must", [])}
        assert not fields.intersection({"embedding_source", "embedding_input.full_text"})
        calls.append(collection)
        return await original_count(collection, filter_=filter_)

    monkeypatch.setattr(qdrant, "count", coverage_count)
    status = await manager.status((source,), include_details=False)
    assert status["coverage_complete"] is True
    assert len(calls) == 4
    assert "semantic_input_coverage" not in status
    assert "reused_vectors" not in status["by_source"][source]


@pytest.mark.asyncio
async def test_hybrid_search_deduplicates_and_filters_mojibake_and_superseded():
    source = "legacy_memory"
    qdrant = FakeQdrant({
        source: [
            {"id": "dup-1", "payload": {"content": "ExampleShop 店铺当前运行在 linux-workstation-example01 上。"}},
            {"id": "dup-2", "payload": {"content": "ExampleShop 店铺当前运行在 linux-workstation-example01 上。"}},
            {"id": "dup-3", "payload": {"content": "ExampleShop 店铺当前运行在 linux-workstation-example01 上。"}},
            {"id": "near-1", "payload": {"content": "ExampleShop 店铺当前运行在 linux-workstation-example01 上!"}},
            {"id": "moji-1", "payload": {"content": "ExampleShop ??? ??? ??? 损坏记录乱码 ???"}},
            {
                "id": "sup-1",
                "payload": {
                    "content": "ExampleShop 过去运行在旧机 192.0.2.10。",
                    "status": "superseded",
                },
            },
            {"id": "uniq-2", "payload": {"content": "ExampleShop 广告预算每月复核一次。"}},
        ]
    })
    manager = SearchIndexManager(settings(), qdrant, FakeEmbedder())
    await manager.backfill(source_collections=(source,))

    hits, diag, _degraded = await manager.hybrid_search("ExampleShop linux-workstation-example01", limit=8, min_score=0.0)
    contents = [h.content for h in hits]
    assert len(hits) == 2
    assert sum("linux-workstation-example01" in c for c in contents) == 1
    assert all("???" not in c for c in contents)
    assert all("192.0.2.10" not in c for c in contents)
    assert diag["deduped_hits"] == 2

