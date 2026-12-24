from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import unittest
from dataclasses import replace
from unittest.mock import patch

import httpx

from memorybridge.config import Settings
from memorybridge.embedding import EmbeddingUnavailable, OpenAICompatibleEmbedding, embedding_input
from memorybridge.search_index import SearchIndexManager, search_meta_id, search_point_id
from memorybridge.service import MemoryService


class Store:
    """In-memory Qdrant with inclusive ID offsets, not positional test offsets."""

    def __init__(self, rows=()):
        self.data = {"raw": {str(row["id"]): copy.deepcopy(row) for row in rows}, "meta": {}}
        self.sizes = {}
        self.scrolls = 0

    async def close(self):
        pass

    async def collection_exists(self, name):
        return name in self.data

    async def ensure_vectorless_collection(self, name):
        self.data.setdefault(name, {})

    async def ensure_vector_collection(self, name, *, size, distance="Cosine"):
        self.data.setdefault(name, {})
        self.sizes[name] = (size, distance)

    async def ensure_integer_index(self, *_args):
        pass

    async def ensure_payload_index(self, *_args):
        pass

    async def collection_info(self, name):
        size, distance = self.sizes[name]
        return {"config": {"params": {"vectors": {"size": size, "distance": distance}}}}

    async def get_point(self, name, point_id):
        return copy.deepcopy(self.data.get(name, {}).get(str(point_id)))

    async def get_points(self, name, ids, **_kwargs):
        return [copy.deepcopy(self.data[name][str(i)]) for i in ids if str(i) in self.data.get(name, {})]

    async def upsert_payload_point(self, name, point_id, payload):
        self.data.setdefault(name, {})[str(point_id)] = {"id": point_id, "payload": copy.deepcopy(payload)}

    async def upsert_vector_point(self, name, point_id, vector, payload):
        await self.upsert_payload_point(name, point_id, payload)
        self.data[name][str(point_id)]["vector"] = list(vector)

    async def upsert_vector_points(self, name, points):
        for point in points:
            await self.upsert_vector_point(name, point["id"], point["vector"], point["payload"])

    async def set_payload(self, name, point_id, payload):
        self.data[name][str(point_id)]["payload"].update(copy.deepcopy(payload))

    async def delete_point(self, name, point_id):
        self.data.get(name, {}).pop(str(point_id), None)

    @staticmethod
    def matches(point, filter_):
        for condition in (filter_ or {}).get("must", []):
            value = point.get("payload") or {}
            for part in condition["key"].split("."):
                value = value.get(part) if isinstance(value, dict) else None
            if "match" in condition and value != condition["match"].get("value"):
                return False
            if "range" in condition and (value is None or value > condition["range"].get("lte", value)):
                return False
        return True

    async def count(self, name, *, filter_=None):
        return sum(self.matches(row, filter_) for row in self.data.get(name, {}).values())

    async def scroll(self, name, *, limit=100, offset=None, filter_=None, **_kwargs):
        self.scrolls += 1
        rows = [copy.deepcopy(row) for key, row in sorted(self.data.get(name, {}).items())
                if (offset is None or key >= str(offset)) and self.matches(row, filter_)]
        return rows[:limit], rows[limit]["id"] if len(rows) > limit else None


class Embedder:
    def __init__(self):
        self.calls = []
        self.errors = {}

    async def close(self):
        pass

    async def embed_many(self, texts, **kwargs):
        self.calls.append((list(texts), kwargs))
        for text in texts:
            if text in self.errors:
                raise self.errors[text]
        return [[1.0, 0.5] for _ in texts]

    async def embed(self, text, **kwargs):
        return (await self.embed_many([text], **kwargs))[0]


def settings():
    return Settings(write_collection="raw", source_collections=(), meta_collection="meta",
                    embed_base_url="http://embedding.invalid", embed_model="test-qwen", embed_dim=2,
                    search_index_dim=2, embed_timeout=30, embed_index_timeout=110)


def row(point_id, text):
    return {"id": point_id, "payload": {"content": text, "content_hash": hashlib.sha256(text.encode()).hexdigest(),
                                        "index_status": "pending", "seq": 42}}


async def make_service(store, embedder):
    with patch("memorybridge.service.QdrantHTTP", return_value=store), patch(
        "memorybridge.service.OpenAICompatibleEmbedding", return_value=embedder
    ):
        return MemoryService(settings())


class ProjectionTests(unittest.TestCase):
    def test_unicode_boundaries_hashes_and_determinism(self):
        for text in ["", " a\n ", "x" * 2048, "x" * 2049, "汉🙂é\u0301\n" * 2000]:
            with self.subTest(length=len(text)):
                projected, metadata = embedding_input(text)
                self.assertEqual((projected, metadata), embedding_input(text))
                self.assertLessEqual(len(projected.encode()), 2048)
                self.assertEqual(metadata["source_sha256"], hashlib.sha256(text.encode()).hexdigest())
                self.assertEqual(metadata["input_sha256"], hashlib.sha256(projected.encode()).hexdigest())
                self.assertEqual(metadata["full_text"], len(text.encode()) <= 2048)
                if metadata["full_text"]:
                    self.assertEqual(projected, text)
                else:
                    self.assertIn("\n[...]\n", projected)

    def test_index_deadline_is_separate_and_bounded(self):
        self.assertEqual(settings().embed_timeout, 30)
        self.assertEqual(settings().embed_index_timeout, 110)
        for value in [0, -1, 121, float("nan"), float("inf")]:
            with self.assertRaises(ValueError):
                replace(settings(), embed_index_timeout=value)


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_archived_and_search_content_preserved_and_retry_idempotent(self):
        text = "汉🙂abcdef" * 2000
        store, embedder = Store([row("a", text)]), Embedder()
        service = await make_service(store, embedder)
        self.assertEqual((await service.index_pending(limit=1))["indexed"], 1)
        source = store.data["raw"]["a"]["payload"]
        fallback = store.data[service.settings.fallback_generation(2)]["a"]["payload"]
        search = store.data[service.settings.search_generation(2)][search_point_id("raw", "a")]["payload"]
        for payload in [source, fallback, search]:
            self.assertEqual(payload["content"], text)
            self.assertFalse(payload["embedding_input"]["full_text"])
        self.assertEqual(embedder.calls[0][0], [embedding_input(text)[0]])
        self.assertEqual(embedder.calls[0][1]["timeout"], 110)
        self.assertEqual((await service.index_pending())["indexed"], 0)
        self.assertEqual(len(embedder.calls), 1)

    async def test_legacy_healthy_not_migrated_but_explicit_wrong_version_repaired(self):
        store, embedder = Store([row("a", "retained")]), Embedder()
        service = await make_service(store, embedder)
        await service.index_pending()
        for collection in store.data.values():
            for point in collection.values():
                point.get("payload", {}).pop("embedding_input", None)
        self.assertEqual((await service.index_pending())["indexed"], 0)
        self.assertEqual(len(embedder.calls), 1)
        store.data["raw"]["a"]["payload"]["embedding_input"] = {"strategy": "old-version"}
        self.assertEqual((await service.index_pending())["indexed"], 1)
        self.assertEqual(len(embedder.calls), 2)

    async def test_timeout_cooldown_survives_restart_and_cursor_serves_later_work(self):
        store, embedder = Store([row("a", "timeout"), row("b", "good")]), Embedder()
        embedder.errors["timeout"] = EmbeddingUnavailable("no body", kind="timeout")
        service = await make_service(store, embedder)
        with patch("memorybridge.search_index.time.time", return_value=1000):
            self.assertEqual((await service.index_pending(limit=1))["failed"], 1)
        restarted = await make_service(store, embedder)
        with patch("memorybridge.search_index.time.time", return_value=1100):
            self.assertEqual((await restarted.index_pending(limit=1))["indexed"], 0)
            self.assertEqual((await restarted.search_index.retry_failures(force=True))["retried"], 0)
        self.assertEqual(len(embedder.calls), 1)
        with patch("memorybridge.search_index.time.time", return_value=1121):
            self.assertEqual((await restarted.index_pending(limit=1))["indexed"], 1)
        self.assertEqual(embedder.calls[-1][0], ["good"])
        self.assertEqual(store.data["raw"]["a"]["payload"]["content"], "timeout")

    async def test_rejected_input_does_not_block_later_work_or_retry_unchanged(self):
        store, embedder = Store([row("a", "bad"), row("b", "good")]), Embedder()
        embedder.errors["bad"] = EmbeddingUnavailable("context", status_code=400, kind="context_length")
        service = await make_service(store, embedder)
        result = await service.index_pending(limit=2)
        self.assertEqual((result["failed"], result["indexed"]), (1, 1))
        issue = store.data["meta"][search_meta_id("embedding_index_failure", "raw", "a")]["payload"]
        self.assertTrue(issue["retry_blocked"])
        self.assertEqual(issue["error_kind"], "context_length")
        with patch("memorybridge.search_index.time.time", return_value=10**12):
            await (await make_service(store, embedder)).index_pending(limit=1)
        self.assertEqual(len(embedder.calls), 2)
        store.data["raw"]["a"]["payload"]["content"] = "edited"
        self.assertEqual((await service.index_pending(limit=1))["indexed"], 1)
        self.assertEqual(embedder.calls[-1][0], ["edited"])

    async def test_eligibility_before_limit_and_cursor_across_bounded_blocked_prefix(self):
        rows = [row(f"{i:04}", f"value {i}") for i in range(801)]
        store, embedder = Store(rows), Embedder()
        service = await make_service(store, embedder)
        for point in rows[:800]:
            await service.search_index._store_issue(
                kind="embedding_index_failure", source_collection="raw", source_id=point["id"],
                source_payload=point["payload"], reason="context_length",
                error=EmbeddingUnavailable("context", status_code=400, kind="context_length"),
                input_metadata=embedding_input(point["payload"]["content"])[1])
        self.assertEqual((await service.index_pending(limit=1))["indexed"], 0)
        self.assertEqual(store.scrolls, 8)
        restarted = await make_service(store, embedder)
        self.assertEqual((await restarted.index_pending(limit=1))["indexed"], 1)
        self.assertEqual(embedder.calls[0][0], ["value 800"])

    async def test_unknown_error_is_visible_and_later_item_progresses(self):
        store, embedder = Store([row("a", "bad"), row("b", "good")]), Embedder()
        embedder.errors["bad"] = RuntimeError("sensitive provider body")
        service = await make_service(store, embedder)
        with self.assertLogs("memorybridge.indexing", level="WARNING") as logs:
            result = await service.index_pending(limit=2)
        self.assertEqual((result["failed"], result["indexed"]), (1, 1))
        self.assertIn("RuntimeError", " ".join(logs.output))
        self.assertNotIn("sensitive provider body", json.dumps(store.data["meta"]) + " ".join(logs.output))


class SearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_four_rejected_inputs_each_attempted_once_then_later_good_commits(self):
        rows = [row(str(i), f"bad {i}") for i in range(4)] + [row("z", "good")]
        store, embedder = Store(rows), Embedder()
        for point in rows[:4]:
            embedder.errors[point["payload"]["content"]] = EmbeddingUnavailable(
                "context", status_code=400, kind="context_length")
        manager = SearchIndexManager(settings(), store, embedder)
        result = await manager.index_records("raw", rows)
        self.assertEqual((result["failed"], result["indexed"]), (4, 1))
        self.assertEqual(len(embedder.calls), 5)
        self.assertTrue(all(len(call[0]) == 1 for call in embedder.calls))
        issues = [point["payload"] for point in store.data["meta"].values()
                  if point["payload"].get("kind") == "search_index_failure"]
        self.assertEqual(len(issues), 4)
        self.assertTrue(all(issue["retry_blocked"] and issue["error_kind"] == "context_length" for issue in issues))
        await manager.index_records("raw", rows)
        await manager.retry_failures(limit=1)
        self.assertEqual(len(embedder.calls), 5)
        store.data["raw"]["0"]["payload"]["content"] = "changed"
        result = await manager.retry_failures(limit=1)
        self.assertEqual(result["indexed"], 1)
        self.assertEqual(embedder.calls[-1][0], ["changed"])

    async def test_tagged_stale_source_vector_not_reused_but_untagged_legacy_is(self):
        rows = [row("a", "legacy"), row("b", "tagged stale")]
        for point in rows:
            point["vector"] = [0.25, 0.75]
        rows[1]["payload"]["embedding_input"] = {"strategy": "obsolete"}
        store, embedder = Store(rows), Embedder()
        cfg = replace(settings(), search_reuse_vector_collections=("raw",))
        manager = SearchIndexManager(cfg, store, embedder)
        result = await manager.index_records("raw", rows)
        self.assertEqual(result["indexed"], 2)
        self.assertEqual([call[0] for call in embedder.calls], [["tagged stale"]])
        legacy = await store.get_point(cfg.search_generation(2), search_point_id("raw", "a"))
        self.assertEqual(legacy["vector"], [0.25, 0.75])
        self.assertNotIn("embedding_input", legacy["payload"])
        tagged = await store.get_point(cfg.search_generation(2), search_point_id("raw", "b"))
        self.assertEqual(tagged["payload"]["embedding_input"], embedding_input("tagged stale")[1])

    async def test_partial_success_committed_before_later_timeout(self):
        rows = [row("a", "good"), row("b", "timeout"), row("c", "untouched")]
        store, embedder = Store(rows), Embedder()
        embedder.errors["timeout"] = EmbeddingUnavailable("timeout", kind="timeout")
        manager = SearchIndexManager(settings(), store, embedder)
        with self.assertRaises(EmbeddingUnavailable):
            await manager.index_records("raw", rows)
        self.assertIsNotNone(await store.get_point(settings().search_generation(2), search_point_id("raw", "a")))
        self.assertEqual([call[0] for call in embedder.calls], [["good"], ["timeout"]])
        self.assertEqual((await manager.embedding_cooldown())["error_kind"], "timeout")
        with self.assertRaises(EmbeddingUnavailable):
            await SearchIndexManager(settings(), store, embedder).index_records("raw", rows)
        self.assertEqual(len(embedder.calls), 2)

    async def test_projection_metadata_and_coverage_do_not_claim_full_semantics(self):
        rows = [row("a", "short"), row("b", "汉" * 4000)]
        store, embedder = Store(rows), Embedder()
        manager = SearchIndexManager(settings(), store, embedder)
        result = await manager.backfill(source_collections=("raw",))
        coverage = result["search_index"]["semantic_input_coverage"]
        self.assertEqual(coverage["full_input_count"], 1)
        self.assertEqual(coverage["sampled_input_count"], 1)
        self.assertFalse(coverage["full_text_complete"])
        self.assertTrue(result["search_index"]["coverage_complete"])
        for point in rows:
            saved = await store.get_point(settings().search_generation(2), search_point_id("raw", point["id"]))
            self.assertEqual(saved["payload"]["content"], point["payload"]["content"])

    async def test_policy_change_releases_block_but_cooldown_stays_endpoint_scoped(self):
        store, embedder = Store([row("a", "bad")]), Embedder()
        manager = SearchIndexManager(settings(), store, embedder)
        error = EmbeddingUnavailable("bad", status_code=400)
        await manager._store_issue(kind="search_index_failure", source_collection="raw", source_id="a",
                                   source_payload={"content": "bad"}, reason="input", error=error,
                                   input_metadata=embedding_input("bad")[1])
        issue = store.data["meta"][search_meta_id("search_index_failure", "raw", "a")]["payload"]
        self.assertTrue(manager.failure_deferred(issue, {"content": "bad"}))
        cooldown_id = manager._cooldown_id()
        with patch("memorybridge.search_index.EMBEDDING_INPUT_STRATEGY", "future-policy"):
            self.assertFalse(manager.failure_deferred(issue, {"content": "bad"}))
            self.assertEqual(manager._cooldown_id(), cooldown_id)


class HTTPTests(unittest.IsolatedAsyncioTestCase):
    async def test_total_deadline_one_attempt_no_live_model(self):
        calls = []
        async def transport(request):
            calls.append(request)
            await asyncio.sleep(0.05)
            return httpx.Response(200, json={"data": [{"embedding": [1.0, 0.5], "index": 0}]})
        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        with patch("memorybridge.embedding.httpx.AsyncClient", return_value=mock_client):
            client = OpenAICompatibleEmbedding("http://invalid", "local", expected_dim=2)
        try:
            with self.assertRaises(EmbeddingUnavailable) as caught:
                await client.embed("test", timeout=0.01)
            self.assertEqual(caught.exception.kind, "timeout")
            self.assertEqual(len(calls), 1)
        finally:
            await client.close()

    async def test_query_default_and_index_override_timeouts_no_body_leak(self):
        calls = []
        def transport(request):
            calls.append(request)
            if len(calls) == 3:
                return httpx.Response(400, text="secret-body input length exceeds context length")
            return httpx.Response(200, json={"data": [{"embedding": [1.0, 0.5], "index": 0}]})
        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        with patch("memorybridge.embedding.httpx.AsyncClient", return_value=mock_client):
            client = OpenAICompatibleEmbedding("http://invalid", "local", expected_dim=2, timeout=30)
        try:
            await client.embed("query")
            await client.embed("index", timeout=110)
            self.assertEqual(calls[0].extensions["timeout"]["read"], 30)
            self.assertEqual(calls[1].extensions["timeout"]["read"], 110)
            self.assertEqual(calls[1].extensions["timeout"]["connect"], 5)
            with self.assertRaises(EmbeddingUnavailable) as caught:
                await client.embed("context")
            self.assertEqual(caught.exception.kind, "context_length")
            self.assertNotIn("secret-body", str(caught.exception))
        finally:
            await client.close()
