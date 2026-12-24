from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from typing import Any

from .config import Settings
from .embedding import (
    EMBEDDING_INPUT_STRATEGY,
    EmbeddingUnavailable,
    OpenAICompatibleEmbedding,
    embedding_input,
)
from .lexical import lexical_rank
from .models import SearchHit, utc_now
from .qdrant import QdrantError, QdrantHTTP

SEARCH_INDEX_SCHEMA_VERSION = 1
SEARCH_INDEX_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "memorybridge:unified-search-index")
IDENTIFIER_PATTERN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9][A-Za-z0-9_./:@+-]{1,}[A-Za-z0-9](?![A-Za-z0-9])")
CONTENT_KEYS = ("content", "text", "memory", "summary", "message", "user_msg", "assistant_msg", "answer", "body")
SOURCE_METADATA_KEYS = ("source", "category", "topic", "type", "tier", "status", "importance")
_NORM_STRIP_RE = re.compile(r"[\s`*_#>\[\]()（）【】\"'“”‘’,，.。:：;；!！?？\-—|/\\§]+")


def _is_mojibake(content: str) -> bool:
    """Detect legacy encoding-corrupted records full of literal '???' replacement runs."""
    return (content or "").count("???") >= 3


def _normalized_grams(content: str) -> tuple[str, frozenset[str]]:
    norm = _NORM_STRIP_RE.sub("", (content or "").casefold())[:600]
    if len(norm) < 12:
        return norm, frozenset()
    grams = frozenset(norm[i : i + 4] for i in range(len(norm) - 3))
    return norm, grams


def _is_near_duplicate(content: str, accepted: list[tuple[str, frozenset[str]]], *, threshold: float = 0.78) -> bool:
    norm, grams = _normalized_grams(content)
    if not norm:
        return True
    for prev_norm, prev_grams in accepted:
        if norm == prev_norm:
            return True
        if len(norm) >= 24 and len(prev_norm) >= 24 and (norm in prev_norm or prev_norm in norm):
            shorter = min(len(norm), len(prev_norm))
            longer = max(len(norm), len(prev_norm))
            if shorter / longer >= 0.72:
                return True
        if grams and prev_grams:
            overlap = len(grams & prev_grams)
            union = len(grams | prev_grams)
            if union > 0 and (overlap / union) >= threshold:
                return True
    accepted.append((norm, grams))
    return False


def search_point_id(source_collection: str, source_id: str | int) -> str:
    """Stable Qdrant UUID; source collection is part of identity, content is not."""
    key = f"{source_collection}\x1f{source_id}"
    return str(uuid.uuid5(SEARCH_INDEX_NAMESPACE, key))


def search_meta_id(kind: str, source_collection: str, source_id: str | int = "") -> str:
    key = f"meta\x1f{kind}\x1f{source_collection}\x1f{source_id}"
    return str(uuid.uuid5(SEARCH_INDEX_NAMESPACE, key))


def extract_search_content(payload: dict[str, Any], *, strip: bool = True) -> str | None:
    """Extract memory text without turning operational metadata into searchable prose."""
    for key in CONTENT_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip() if strip else value
        if isinstance(value, (dict, list)) and value:
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
    nested = payload.get("payload")
    if isinstance(nested, dict):
        return extract_search_content(nested, strip=strip)
    return None


def exact_terms(content: str, *, limit: int = 128) -> list[str]:
    """Keep compact ASCII identifiers intact alongside the multilingual text index."""
    out: list[str] = []
    seen: set[str] = set()
    for match in IDENTIFIER_PATTERN.finditer(content):
        term = match.group(0).casefold()
        if term not in seen:
            seen.add(term)
            out.append(term)
            if len(out) >= limit:
                break
    return out


def exact_query_terms(query: str) -> set[str]:
    return {
        term for term in exact_terms(query)
        if any(char.isdigit() for char in term) or any(char in "_./:@+-" for char in term)
    }


def project_vector(vector: list[float], dimension: int) -> list[float]:
    """Use the Qwen model's validated leading-dimension projection."""
    if dimension <= 0 or len(vector) < dimension:
        raise EmbeddingUnavailable(
            f"cannot project embedding dimension {len(vector)} to {dimension}"
        )
    projected = vector[:dimension]
    if not projected or all(value == 0.0 for value in projected):
        raise EmbeddingUnavailable("projected embedding is empty/all-zero")
    return projected


def build_search_payload(
    *,
    source_collection: str,
    source_id: str | int,
    source_payload: dict[str, Any],
    content: str,
    model: str,
    dimension: int,
    embedding_source: str = "qwen_generated",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "source_collection": source_collection,
        "source_id": str(source_id),
        "content": content,
        "content_hash": hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest(),
        "created_at": next(
            (str(source_payload[key]) for key in ("created_at", "timestamp", "recovery_time", "updated_at")
             if source_payload.get(key) is not None and str(source_payload[key]).strip()),
            None,
        ),
        "embedding_model": model,
        "embedding_dimension": dimension,
        "embedding_source": embedding_source,
        "search_schema_version": SEARCH_INDEX_SCHEMA_VERSION,
        "exact_terms": exact_terms(content),
    }
    for key in SOURCE_METADATA_KEYS:
        value = source_payload.get(key)
        if isinstance(value, (str, int, float, bool)) and value is not None:
            payload[f"source_{key}"] = value
    if isinstance(source_payload.get("embedding_input"), dict):
        payload["embedding_input"] = dict(source_payload["embedding_input"])
    return payload


class SearchIndexManager:
    def __init__(
        self,
        settings: Settings,
        qdrant: QdrantHTTP,
        embedder: OpenAICompatibleEmbedding | None,
    ) -> None:
        self.settings = settings
        self.qdrant = qdrant
        self.embedder = embedder

    def embedding_policy(self) -> str:
        # Identify the route/model/projection without exposing URLs or credentials.
        value = f"{self.settings.embed_base_url}\x1f{self.settings.embed_model}\x1f{EMBEDDING_INPUT_STRATEGY}"
        return hashlib.sha256(value.encode()).hexdigest()

    def _cooldown_id(self) -> str:
        route = f"{self.settings.embed_base_url}\x1f{self.settings.embed_model}"
        return search_meta_id("embedding_endpoint_cooldown", hashlib.sha256(route.encode()).hexdigest())

    async def embedding_cooldown(self) -> dict[str, Any]:
        point = await self.qdrant.get_point(self.settings.meta_collection, self._cooldown_id())
        return (point or {}).get("payload") or {}

    async def check_embedding_ready(self) -> None:
        cooldown = await self.embedding_cooldown()
        if float(cooldown.get("next_retry_at", 0)) > time.time():
            raise EmbeddingUnavailable("indexing endpoint cooldown is active", kind="cooldown")

    async def record_embedding_failure(self, error: Exception) -> None:
        if not isinstance(error, EmbeddingUnavailable) or error.kind in {
            "input_rejected", "context_length", "cooldown",
        }:
            return
        previous = await self.embedding_cooldown()
        attempts = int(previous.get("attempts", 0)) + 1
        minimum = 120 if error.kind == "timeout" else 30
        if error.kind == "authentication":
            minimum = 300
        delay = max(minimum, min(900, 30 * (2 ** min(attempts - 1, 5))))
        await self.qdrant.upsert_payload_point(self.settings.meta_collection, self._cooldown_id(), {
            "kind": "embedding_endpoint_cooldown",
            "embedding_policy": self.embedding_policy(),
            "error_kind": error.kind,
            "http_status": error.status_code,
            "attempts": attempts,
            "next_retry_at": int(time.time()) + delay,
            "updated_at": utc_now(),
        })

    async def work_cursor(self, kind: str, source: str) -> dict[str, Any]:
        row = await self.qdrant.get_point(
            self.settings.meta_collection, search_meta_id(kind, source, self.embedding_policy())
        )
        return (row or {}).get("payload") or {}

    async def save_work_cursor(
        self, kind: str, source: str, cursor: str | int | None, *, exclusive: bool = False
    ) -> None:
        await self.qdrant.upsert_payload_point(
            self.settings.meta_collection, search_meta_id(kind, source, self.embedding_policy()),
            {"kind": kind, "source_collection": source, "cursor": cursor, "exclusive": exclusive,
             "embedding_policy": self.embedding_policy(), "updated_at": utc_now()},
        )

    def failure_deferred(self, issue: dict[str, Any], source_payload: dict[str, Any]) -> bool:
        if issue.get("embedding_policy", self.embedding_policy()) != self.embedding_policy():
            return False
        content = extract_search_content(source_payload, strip=False)
        if content is None:
            return False
        previous = issue.get("embedding_input")
        if isinstance(previous, dict):
            _text, current = embedding_input(content)
            if any(previous.get(key) != current[key] for key in ("source_sha256", "input_sha256", "strategy")):
                return False
        else:
            digest = hashlib.sha256(content.strip().encode("utf-8", errors="replace")).hexdigest()
            if issue.get("content_hash") != digest:
                return False
        return bool(issue.get("retry_blocked")) or float(issue.get("next_retry_at", 0)) > time.time()

    def generation(self, dimension: int | None = None) -> str | None:
        if dimension is None:
            dimension = self.settings.effective_search_index_dim
        if dimension is None or dimension <= 0:
            return None
        return self.settings.search_generation(dimension)

    async def ensure_collection(self, dimension: int | None = None) -> str:
        if dimension is None:
            dimension = self.settings.effective_search_index_dim
        if dimension is None or dimension <= 0:
            raise EmbeddingUnavailable("search index dimension is not configured")
        name = self.settings.search_generation(dimension)
        await self.qdrant.ensure_vector_collection(name, size=dimension, distance="Cosine")
        info = await self.qdrant.collection_info(name)
        vectors = info.get("config", {}).get("params", {}).get("vectors")
        if not isinstance(vectors, dict) or vectors.get("size") != dimension or vectors.get("distance") != "Cosine":
            raise QdrantError(f"search index collection has incompatible vector schema: {name}")
        if hasattr(self.qdrant, "ensure_indexing_threshold"):
            try:
                await self.qdrant.ensure_indexing_threshold(name, indexing_threshold=100)
            except QdrantError:
                pass
        await self.qdrant.ensure_payload_index(name, "source_collection", "keyword")
        await self.qdrant.ensure_payload_index(name, "source_id", "keyword")
        await self.qdrant.ensure_payload_index(name, "content_hash", "keyword")
        await self.qdrant.ensure_payload_index(name, "source_status", "keyword")
        await self.qdrant.ensure_payload_index(name, "embedding_source", "keyword")
        await self.qdrant.ensure_payload_index(name, "exact_terms", "keyword")
        await self.qdrant.ensure_payload_index(
            name,
            "content",
            {"type": "text", "tokenizer": "multilingual", "lowercase": True},
        )
        await self.qdrant.ensure_payload_index(self.settings.meta_collection, "kind", "keyword")
        await self.qdrant.ensure_payload_index(self.settings.meta_collection, "source_collection", "keyword")
        await self.qdrant.ensure_payload_index(self.settings.meta_collection, "next_retry_at", "integer")
        return name

    async def _store_issue(
        self,
        *,
        kind: str,
        source_collection: str,
        source_id: str | int,
        source_payload: dict[str, Any],
        reason: str,
        content_digest: str | None = None,
        error: Exception | None = None,
        input_metadata: dict[str, Any] | None = None,
    ) -> None:
        point_id = search_meta_id(kind, source_collection, source_id)
        existing = await self.qdrant.get_point(self.settings.meta_collection, point_id)
        previous = (existing or {}).get("payload") or {}
        payload = {
            "kind": kind,
            "source_collection": source_collection,
            "source_id": str(source_id),
            "source_id_value": source_id,
            "content_hash": content_digest or hashlib.sha256(
                json.dumps(source_payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
            ).hexdigest(),
            "reason": reason,
            "embedding_policy": self.embedding_policy(),
            "attempts": int(previous.get("attempts", 0)) + (1 if kind.endswith("failure") else 0),
            "updated_at": utc_now(),
        }
        if kind.endswith("failure"):
            attempts = payload["attempts"]
            payload["next_retry_at"] = int(time.time()) + min(3600, 5 * (2 ** min(max(attempts - 1, 0), 10)))
            payload["retry_blocked"] = isinstance(error, EmbeddingUnavailable) and error.kind in {
                "input_rejected", "context_length",
            }
            if payload["retry_blocked"]:
                # A rejected deterministic input must not be submitted unchanged
                # on every pass. Content/policy change releases both paths;
                # explicit force retry is available for unified failures only.
                payload["next_retry_at"] = 2**62
            if isinstance(error, EmbeddingUnavailable):
                payload["error_kind"] = error.kind
                payload["http_status"] = error.status_code
        if input_metadata is not None:
            payload["embedding_input"] = input_metadata
        await self.qdrant.upsert_payload_point(self.settings.meta_collection, point_id, payload)

    async def _clear_issue(self, kind: str, source_collection: str, source_id: str | int) -> None:
        point_id = search_meta_id(kind, source_collection, source_id)
        if await self.qdrant.get_point(self.settings.meta_collection, point_id):
            await self.qdrant.delete_point(self.settings.meta_collection, point_id)

    async def upsert_source_vector(
        self,
        *,
        source_collection: str,
        source_id: str | int,
        source_payload: dict[str, Any],
        vector: list[float],
        record_failure: bool = True,
    ) -> bool:
        content = extract_search_content(source_payload)
        if not content:
            await self._store_issue(
                kind="search_index_skip",
                source_collection=source_collection,
                source_id=source_id,
                source_payload=source_payload,
                reason="no_searchable_content",
            )
            return False
        dimension = self.settings.effective_search_index_dim
        if dimension is None:
            raise EmbeddingUnavailable("search index dimension is not configured")
        search_vector = project_vector(vector, dimension)
        generation = await self.ensure_collection(dimension)
        payload = build_search_payload(
            source_collection=source_collection,
            source_id=source_id,
            source_payload=source_payload,
            content=content,
            model=self.settings.embed_model,
            dimension=dimension,
            embedding_source="qwen_generated",
        )
        try:
            await self.qdrant.upsert_vector_point(
                generation, search_point_id(source_collection, source_id), search_vector, payload
            )
        except Exception as exc:
            if record_failure:
                await self._store_issue(
                    kind="search_index_failure",
                    source_collection=source_collection,
                    source_id=source_id,
                    source_payload={"content_hash": payload["content_hash"]},
                    reason=type(exc).__name__,
                    content_digest=payload["content_hash"],
                    input_metadata=payload.get("embedding_input"),
                )
            raise
        await self._clear_issue("search_index_failure", source_collection, source_id)
        await self._clear_issue("search_index_skip", source_collection, source_id)
        return True

    async def _embed_resilient(
        self,
        texts: list[str],
    ) -> tuple[list[list[float] | None], list[EmbeddingUnavailable | None]]:
        if not self.embedder:
            raise EmbeddingUnavailable("embedding is disabled")
        await self.check_embedding_ready()
        try:
            vectors = await self.embedder.embed_many(texts, timeout=self.settings.embed_index_timeout)
            return vectors, [None] * len(texts)
        except EmbeddingUnavailable as exc:
            await self.record_embedding_failure(exc)
            # Each generated-vector batch has one input, so rejection is already
            # isolated. Preserve its typed evidence without resubmitting it.
            if exc.kind in {"input_rejected", "context_length"}:
                return [None] * len(texts), [exc] * len(texts)
            # A timed-out CPU request may still be executing upstream. Stop
            # rather than queuing another request behind it.
            raise

    async def index_records(
        self,
        source_collection: str,
        records: list[dict[str, Any]],
        *,
        batch_size: int | None = None,
        force: bool = False,
    ) -> dict[str, int]:
        result = {"indexed": 0, "already_indexed": 0, "failed": 0, "skipped": 0}
        if not records:
            return result
        if not self.embedder:
            result["failed"] = len(records)
            return result
        batch_size = max(1, min(batch_size or self.settings.search_index_batch_size, 128))
        dimension = self.settings.effective_search_index_dim
        if dimension is None:
            raise EmbeddingUnavailable("an embedding dimension is required for the unified search index")
        generation = await self.ensure_collection(dimension)

        candidates: list[dict[str, Any]] = []
        for point in records:
            source_id = point.get("id")
            payload = point.get("payload") or {}
            content = extract_search_content(payload)
            if source_id is None or not content:
                result["skipped"] += 1
                if source_id is not None:
                    await self._store_issue(
                        kind="search_index_skip",
                        source_collection=source_collection,
                        source_id=source_id,
                        source_payload=payload,
                        reason="no_searchable_content",
                    )
                continue
            source_vector = point.get("vector")
            if isinstance(source_vector, dict):
                source_vector = source_vector.get("default") or next(iter(source_vector.values()), None)
            source_model = payload.get("embedding_model")
            projected, input_metadata = embedding_input(extract_search_content(payload, strip=False) or content)
            can_reuse = (
                source_collection in self.settings.search_reuse_vector_collections
                and isinstance(source_vector, list)
                and (not source_model or source_model == self.settings.embed_model)
                and ("embedding_input" not in payload or payload["embedding_input"] == input_metadata)
            )
            if can_reuse:
                try:
                    source_vector = project_vector(source_vector, dimension)
                except EmbeddingUnavailable:
                    source_vector = None
            else:
                source_vector = None
            vector_payload = payload if source_vector is not None else {**payload, "embedding_input": input_metadata}
            index_payload = build_search_payload(
                source_collection=source_collection,
                source_id=source_id,
                source_payload=vector_payload,
                content=content,
                model=self.settings.embed_model,
                dimension=dimension,
                embedding_source="validated_source_vector" if source_vector is not None else "qwen_generated",
            )
            candidates.append({
                "source_id": source_id,
                "source_payload": payload,
                "content": content,
                "embedding_text": projected,
                "content_hash": index_payload["content_hash"],
                "payload": index_payload,
                "point_id": search_point_id(source_collection, source_id),
                "source_vector": source_vector,
            })

        existing_rows = await self.qdrant.get_points(
            generation, [item["point_id"] for item in candidates], with_vector=False
        )
        existing = {str(point["id"]): point.get("payload") or {} for point in existing_rows}
        deferred = set() if force else await self.deferred_source_ids(
            source_collection, [item["source_id"] for item in candidates],
            source_payloads={str(item["source_id"]): item["source_payload"] for item in candidates},
        )
        pending: list[dict[str, Any]] = []
        for item in candidates:
            old = existing.get(item["point_id"])
            current = item["payload"]
            if old and all(
                old.get(key) == current.get(key)
                for key in (
                    "content_hash", "embedding_model", "embedding_dimension",
                    "embedding_source", "search_schema_version",
                )
            ) and ("embedding_input" not in old or old.get("embedding_input") == current.get("embedding_input")):
                result["already_indexed"] += 1
                await self._clear_issue("search_index_failure", source_collection, item["source_id"])
                await self._clear_issue("search_index_skip", source_collection, item["source_id"])
            elif str(item["source_id"]) in deferred:
                result["failed"] += 1
            else:
                pending.append(item)

        # One generated vector per request and commit, matching the endpoint's
        # CPU concurrency of one. Never bisect and resubmit rejected inputs;
        # successful progress survives a later item timing out. Reused vectors
        # may still be written in batches without making model requests.
        batches: list[list[dict[str, Any]]] = []
        batch: list[dict[str, Any]] = []
        input_bytes = 0
        for item in pending:
            size = 0 if item["source_vector"] is not None else len(item["embedding_text"].encode("utf-8"))
            if batch and (len(batch) >= batch_size or (input_bytes and size)):
                batches.append(batch)
                batch, input_bytes = [], 0
            batch.append(item)
            input_bytes += size
        if batch:
            batches.append(batch)
        for batch in batches:
            vectors_by_id: dict[str, list[float]] = {}
            errors_by_id: dict[str, Exception] = {}
            embed_items = []
            for item in batch:
                if item["source_vector"] is not None:
                    vectors_by_id[item["point_id"]] = item["source_vector"]
                else:
                    embed_items.append(item)
            if embed_items:
                vectors, errors = await self._embed_resilient([item["embedding_text"] for item in embed_items])
                for item, vector, error in zip(embed_items, vectors, errors, strict=True):
                    if vector is None or error is not None:
                        errors_by_id[item["point_id"]] = error or EmbeddingUnavailable("embedding unavailable")
                        continue
                    try:
                        vectors_by_id[item["point_id"]] = project_vector(vector, dimension)
                    except EmbeddingUnavailable as exc:
                        errors_by_id[item["point_id"]] = exc
            points = [
                {"id": item["point_id"], "vector": vectors_by_id[item["point_id"]], "payload": item["payload"]}
                for item in batch if item["point_id"] in vectors_by_id
            ]
            written_ids: set[str] = set()
            if points:
                try:
                    await self.qdrant.upsert_vector_points(generation, points)
                    written_ids = {str(point["id"]) for point in points}
                except Exception as exc:
                    if not isinstance(exc, QdrantError) or exc.status_code not in {400, 413, 422}:
                        raise
                    # Isolate a bad Qdrant record; successful points stay idempotent.
                    for point in points:
                        try:
                            await self.qdrant.upsert_vector_points(generation, [point])
                            written_ids.add(str(point["id"]))
                        except QdrantError as item_exc:
                            if item_exc.status_code not in {400, 413, 422}:
                                raise
                            pass
            for item in batch:
                if item["point_id"] in written_ids:
                    result["indexed"] += 1
                    await self._clear_issue("search_index_failure", source_collection, item["source_id"])
                    await self._clear_issue("search_index_skip", source_collection, item["source_id"])
                else:
                    result["failed"] += 1
                    await self._store_issue(
                        kind="search_index_failure",
                        source_collection=source_collection,
                        source_id=item["source_id"],
                        source_payload={"content_hash": item["content_hash"]},
                        reason=type(errors_by_id[item["point_id"]]).__name__
                        if item["point_id"] in errors_by_id else "qdrant_upsert_failed",
                        content_digest=item["content_hash"],
                        error=errors_by_id.get(item["point_id"]),
                        input_metadata=item["payload"].get("embedding_input"),
                    )
        return result

    async def _checkpoint(self, source_collection: str) -> dict[str, Any]:
        point = await self.qdrant.get_point(
            self.settings.meta_collection,
            search_meta_id("search_index_checkpoint", source_collection),
        )
        return (point or {}).get("payload") or {}

    async def _save_checkpoint(self, source_collection: str, payload: dict[str, Any]) -> None:
        await self.qdrant.upsert_payload_point(
            self.settings.meta_collection,
            search_meta_id("search_index_checkpoint", source_collection),
            {"kind": "search_index_checkpoint", "source_collection": source_collection, **payload},
        )

    async def backfill(
        self,
        *,
        source_collections: tuple[str, ...],
        page_size: int = 128,
        batch_size: int | None = None,
        max_pages: int | None = None,
        reconcile: bool = False,
    ) -> dict[str, Any]:
        if not self.embedder:
            raise EmbeddingUnavailable("embedding is disabled")
        dimension = self.settings.effective_search_index_dim
        if dimension is None:
            raise EmbeddingUnavailable("an embedding dimension is required for backfill")
        generation = await self.ensure_collection(dimension)
        summaries: dict[str, dict[str, int]] = {}
        pages = 0
        for source_collection in source_collections:
            if reconcile:
                await self._save_checkpoint(source_collection, {
                    "cursor": None, "complete": False, "pages": 0, "records_scanned": 0,
                    "updated_at": utc_now(),
                })
            checkpoint = await self._checkpoint(source_collection)
            if checkpoint.get("generation") != generation:
                checkpoint = {
                    "cursor": None,
                    "complete": False,
                    "pages": 0,
                    "records_scanned": 0,
                    "generation": generation,
                    "updated_at": utc_now(),
                }
                await self._save_checkpoint(source_collection, checkpoint)
            totals = {"indexed": 0, "already_indexed": 0, "failed": 0, "skipped": 0, "scanned": 0}
            for key in totals:
                totals[key] = int(checkpoint.get(key, 0))
            while not checkpoint.get("complete", False):
                if max_pages is not None and pages >= max_pages:
                    break
                if not await self.qdrant.collection_exists(source_collection):
                    raise QdrantError(f"configured source collection is missing: {source_collection}")
                points, next_offset = await self.qdrant.scroll(
                    source_collection,
                    limit=max(1, min(page_size, 1000)),
                    offset=checkpoint.get("cursor"),
                    with_vector=source_collection in self.settings.search_reuse_vector_collections,
                )
                page = await self.index_records(source_collection, points, batch_size=batch_size)
                for key in ("indexed", "already_indexed", "failed", "skipped"):
                    totals[key] += page[key]
                totals["scanned"] += len(points)
                pages += 1
                checkpoint = {
                    "cursor": next_offset,
                    "complete": next_offset is None,
                    "pages": int(checkpoint.get("pages", 0)) + 1,
                    "records_scanned": totals["scanned"],
                    **totals,
                    "generation": generation,
                    "updated_at": utc_now(),
                }
                await self._save_checkpoint(source_collection, checkpoint)
                if not points or next_offset is None:
                    break
            summaries[source_collection] = totals
        return {
            "generation": generation,
            "pages_this_run": pages,
            "sources": summaries,
            "search_index": await self.status(source_collections),
        }

    async def retry_failures(
        self, *, limit: int = 32, batch_size: int | None = None, force: bool = False
    ) -> dict[str, int]:
        result = {"retried": 0, "indexed": 0, "failed": 0, "missing_source": 0}
        if not self.embedder or limit <= 0 or not await self.qdrant.collection_exists(self.settings.meta_collection):
            return result
        try:
            await self.check_embedding_ready()
        except EmbeddingUnavailable:
            return result
        kind, collection = "embedding_retry_cursor", self.settings.meta_collection
        checkpoint = await self.work_cursor(kind, collection)
        offset, exclusive = checkpoint.get("cursor"), checkpoint.get("exclusive", False)
        by_source: dict[str, list[dict[str, Any]]] = {}
        selected = 0
        # Evaluate source/input-sensitive eligibility before applying the work
        # limit. Persist the scan cursor so a large blocked prefix cannot starve
        # later failures, even after restarting the worker.
        for _ in range(8):
            rows, next_offset = await self.qdrant.scroll(
                collection, limit=100, offset=offset,
                filter_={"must": [{"key": "kind", "match": {"value": "search_index_failure"}}]},
            )
            if exclusive:
                rows = [row for row in rows if str(row.get("id")) != str(offset)]
            for row in rows:
                issue = row.get("payload") or {}
                source = issue.get("source_collection")
                source_id = issue.get("source_id_value")
                if not source or source_id is None:
                    continue
                record = await self.qdrant.get_point(source, source_id)
                if record is None:
                    await self.qdrant.delete_point(collection, row["id"])
                    result["missing_source"] += 1
                    continue
                if not force and self.failure_deferred(issue, record.get("payload") or {}):
                    continue
                by_source.setdefault(source, []).append(record)
                selected += 1
                if selected >= min(limit, 500):
                    await self.save_work_cursor(kind, collection, row["id"], exclusive=True)
                    break
            if selected >= min(limit, 500):
                break
            await self.save_work_cursor(kind, collection, next_offset)
            if next_offset is None:
                break
            offset, exclusive = next_offset, False
        for source, records in by_source.items():
            for record in records:
                try:
                    retried = await self.index_records(source, [record], batch_size=batch_size, force=force)
                except Exception as error:
                    if isinstance(error, EmbeddingUnavailable) and error.kind == "cooldown":
                        return result
                    payload = record.get("payload") or {}
                    content = extract_search_content(payload, strip=False) or ""
                    _text, metadata = embedding_input(content)
                    await self._store_issue(
                        kind="search_index_failure", source_collection=source, source_id=record["id"],
                        source_payload=payload, reason=type(error).__name__, error=error,
                        content_digest=hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest(),
                        input_metadata=metadata,
                    )
                    result["retried"] += 1
                    result["failed"] += 1
                    if isinstance(error, EmbeddingUnavailable):
                        return result
                    continue
                result["retried"] += 1
                result["indexed"] += retried["indexed"] + retried["already_indexed"]
                result["failed"] += retried["failed"]
        return result

    async def deferred_source_ids(
        self, source_collection: str, source_ids: list[str | int],
        *, source_payloads: dict[str, dict[str, Any]] | None = None,
    ) -> set[str]:
        if not source_ids or not await self.qdrant.collection_exists(self.settings.meta_collection):
            return set()
        meta_ids = [
            search_meta_id(kind, source_collection, source_id)
            for kind in ("search_index_failure", "embedding_index_failure") for source_id in source_ids
        ]
        rows = await self.qdrant.get_points(self.settings.meta_collection, meta_ids, with_vector=False)
        if source_payloads is None:
            sources = await self.qdrant.get_points(source_collection, source_ids, with_vector=False)
            source_payloads = {str(row["id"]): row.get("payload") or {} for row in sources}
        return {
            str((row.get("payload") or {}).get("source_id"))
            for row in rows
            if self.failure_deferred(
                row.get("payload") or {}, source_payloads.get(str((row.get("payload") or {}).get("source_id")), {})
            )
        }

    async def status(
        self, source_collections: tuple[str, ...], *, include_details: bool = True
    ) -> dict[str, Any]:
        """Check live coverage; detailed vector provenance is optional telemetry."""
        generation = self.generation()
        try:
            exists = bool(generation and await self.qdrant.collection_exists(generation))
        except Exception:
            exists = False
        by_source: dict[str, Any] = {}
        total_source = total_indexed = total_pending = total_failed = total_skipped = 0
        full_inputs = sampled_inputs = 0
        errors: dict[str, str] = {}
        for source in source_collections:
            try:
                if not await self.qdrant.collection_exists(source):
                    raise QdrantError("source collection missing")
                source_count = await self.qdrant.count(source)
                indexed = 0
                reused_vectors = 0
                if exists:
                    indexed = await self.qdrant.count(
                        generation,
                        filter_={"must": [{"key": "source_collection", "match": {"value": source}}]},
                    )
                    if include_details:
                        reused_vectors = await self.qdrant.count(
                            generation,
                            filter_={"must": [
                                {"key": "source_collection", "match": {"value": source}},
                                {"key": "embedding_source", "match": {"value": "validated_source_vector"}},
                            ]},
                        )
                if exists and include_details:
                    for full_text in (True, False):
                        number = await self.qdrant.count(generation, filter_={"must": [
                            {"key": "source_collection", "match": {"value": source}},
                            {"key": "embedding_input.full_text", "match": {"value": full_text}},
                        ]})
                        if full_text:
                            full_inputs += number
                        else:
                            sampled_inputs += number
                failed = skipped = 0
                if await self.qdrant.collection_exists(self.settings.meta_collection):
                    for kind, key in (("search_index_failure", "failed"), ("search_index_skip", "skipped")):
                        value = await self.qdrant.count(
                            self.settings.meta_collection,
                            filter_={"must": [
                                {"key": "kind", "match": {"value": kind}},
                                {"key": "source_collection", "match": {"value": source}},
                            ]},
                        )
                        if key == "failed":
                            failed = value
                        else:
                            skipped = value
                pending = max(0, source_count - indexed - failed - skipped)
                checkpoint = await self._checkpoint(source)
                backfill_complete = (
                    checkpoint.get("generation") == generation and bool(checkpoint.get("complete", False))
                )
                complete = (
                    exists and pending == 0 and failed == 0 and indexed + skipped == source_count
                    and backfill_complete
                )
                by_source[source] = {
                    "source": source_count,
                    "indexed": indexed,
                    "pending": pending,
                    "failed": failed,
                    "skipped": skipped,
                    "backfill_complete": backfill_complete,
                    "coverage_complete": complete,
                }
                if include_details:
                    by_source[source]["reused_vectors"] = reused_vectors
                total_source += source_count
                total_indexed += indexed
                total_pending += pending
                total_failed += failed
                total_skipped += skipped
            except Exception as exc:
                errors[source] = type(exc).__name__
                by_source[source] = {
                    "source": None, "indexed": 0, "pending": None, "failed": None,
                    "skipped": None, "coverage_complete": False,
                }
        complete = (
            bool(source_collections) and exists and not errors and total_pending == 0 and total_failed == 0
            and total_indexed + total_skipped == total_source
            and all(row.get("coverage_complete") for row in by_source.values())
        )
        result = {
            "query_enabled": self.settings.search_v2_enabled,
            "generation": generation,
            "exists": exists,
            "embedding_model": self.settings.embed_model,
            "dimension": self.settings.effective_search_index_dim,
            "source_count": total_source if not errors else None,
            "indexed_count": total_indexed,
            "pending": total_pending if not errors else None,
            "failed": total_failed if not errors else None,
            "skipped": total_skipped if not errors else None,
            "coverage_complete": complete,
            "details_included": include_details,
            "by_source": by_source,
            "errors": errors,
        }
        if include_details:
            result["semantic_input_coverage"] = {
                "full_input_count": full_inputs,
                "sampled_input_count": sampled_inputs,
                "legacy_unknown_count": max(0, total_indexed - full_inputs - sampled_inputs),
                "full_text_complete": (
                    complete and total_skipped == 0 and full_inputs == total_source
                ),
                "note": "Record coverage is not full-text embedding coverage; sampled vectors omit text.",
            }
        return result

    async def text_candidates(self, query: str, *, limit: int) -> list[SearchHit]:
        generation = self.generation()
        if not generation or not await self.qdrant.collection_exists(generation):
            return []
        should: list[dict[str, Any]] = []
        if query.strip():
            should.append({"key": "content", "match": {"text_any": query.strip()}})
        terms = exact_terms(query)
        if terms:
            should.append({"key": "exact_terms", "match": {"any": terms}})
        if not should:
            return []
        points, _ = await self.qdrant.scroll(
            generation,
            limit=max(1, min(self.settings.search_text_candidate_limit, max(limit * 20, 50))),
            filter_={
                "should": should,
                "must_not": [{"key": "source_status", "match": {"value": "superseded"}}],
            },
        )
        # Collapse exact duplicate content_hashes before lexical ranking (prefer write_collection).
        by_hash: dict[str, dict[str, Any]] = {}
        for point in points:
            payload = point.get("payload") or {}
            text = str(payload.get("content", ""))
            if not text or _is_mojibake(text) or payload.get("source_status") == "superseded":
                continue
            ch = str(payload.get("content_hash") or hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest())
            prev = by_hash.get(ch)
            if prev is None or (
                payload.get("source_collection") == self.settings.write_collection
                and (prev.get("payload") or {}).get("source_collection") != self.settings.write_collection
            ):
                by_hash[ch] = point
        docs = []
        for point in by_hash.values():
            payload = point.get("payload") or {}
            docs.append((
                str(payload.get("source_id", point.get("id"))),
                str(payload.get("content", "")),
                str(payload.get("source_collection", "")),
                payload,
            ))
        ranked = lexical_rank(query, docs, limit=max(limit * 4, limit))
        identifier_terms = exact_query_terms(query)
        hits: list[SearchHit] = []
        for hit in ranked:
            source_collection = str(hit.payload.get("source_collection", "")) or None
            source_id = str(hit.payload.get("source_id", hit.id))
            exact = query.strip().casefold() in hit.content.casefold()
            if not exact and identifier_terms:
                exact = bool(identifier_terms.intersection(set(hit.payload.get("exact_terms") or [])))
            if not exact and hit.score < self.settings.search_min_text_score:
                continue
            hits.append(SearchHit(
                id=source_id,
                content=hit.content,
                score=hit.score,
                collection=generation,
                payload=hit.payload,
                source_collection=source_collection,
                source_id=source_id,
                created_at=hit.payload.get("created_at"),
                match_type="text",
            ))
        return hits

    async def hybrid_search(
        self,
        query: str,
        *,
        limit: int,
        min_score: float,
    ) -> tuple[list[SearchHit], dict[str, Any], bool]:
        generation = self.generation()
        diagnostics: dict[str, Any] = {"generation": generation, "minimum_vector_score": min_score}
        vector_hits: list[SearchHit] = []
        vector_ok = False
        recent_vectors = getattr(self, "_recent_query_vectors", None)
        if recent_vectors is None:
            recent_vectors = {}
            self._recent_query_vectors: dict[str, list[float]] = recent_vectors
        if not self.embedder or not generation:
            diagnostics["vector_error"] = "search_vector_index_unavailable"
        else:
            try:
                if not await self.qdrant.collection_exists(generation):
                    diagnostics["vector_error"] = "search_vector_index_unavailable"
                else:
                    vector = await self.embedder.embed(query)
                    dimension = self.settings.effective_search_index_dim
                    if dimension is None:
                        raise EmbeddingUnavailable("search index dimension is not configured")
                    vector = project_vector(vector, dimension)
                    recent_vectors[query] = vector
                    if len(recent_vectors) > 16:
                        oldest = next(iter(recent_vectors))
                        recent_vectors.pop(oldest, None)
                    self._last_query_vector = (query, vector)
                    vec_limit = max(limit * 4, 24)
                    if hasattr(self.qdrant, "query_vector_groups"):
                        points = await self.qdrant.query_vector_groups(
                            generation,
                            vector,
                            group_by="content_hash",
                            group_size=1,
                            limit=vec_limit,
                            filter_={"must_not": [{"key": "source_status", "match": {"value": "superseded"}}]},
                        )
                    else:
                        points = await self.qdrant.query_vector(generation, vector, limit=vec_limit)
                    vector_ok = True
                    diagnostics["vector_candidates"] = len(points)
                    for point in points:
                        score = float(point.get("score", 0.0))
                        if score < min_score:
                            continue
                        payload = point.get("payload") or {}
                        content_txt = str(payload.get("content", ""))
                        if _is_mojibake(content_txt) or payload.get("source_status") == "superseded":
                            continue
                        source_collection = str(payload.get("source_collection", "")) or None
                        source_id = str(payload.get("source_id", point.get("id")))
                        vector_hits.append(SearchHit(
                            id=source_id,
                            content=content_txt,
                            score=score,
                            collection=generation,
                            payload=payload,
                            source_collection=source_collection,
                            source_id=source_id,
                            created_at=payload.get("created_at"),
                            match_type="vector",
                        ))
                    diagnostics["vector_hits_after_threshold"] = len(vector_hits)
            except Exception as exc:
                diagnostics["vector_error"] = type(exc).__name__

        text_hits: list[SearchHit] = []
        text_ok = False
        try:
            text_hits = await self.text_candidates(query, limit=limit)
            text_ok = True
            diagnostics["text_hits"] = len(text_hits)
        except Exception as exc:
            diagnostics["text_error"] = type(exc).__name__

        vector_by_key = {(h.source_collection, h.source_id): h for h in vector_hits}
        exact_terms_query = exact_query_terms(query)
        ranked: list[tuple[int, float, str, SearchHit]] = []
        seen: set[tuple[str | None, str | None]] = set()
        for hit in text_hits:
            key = (hit.source_collection, hit.source_id)
            content_folded = hit.content.casefold()
            exact = bool(query.strip()) and query.strip().casefold() in content_folded
            if not exact and exact_terms_query:
                exact = bool(exact_terms_query.intersection(set(hit.payload.get("exact_terms") or [])))
            paired = vector_by_key.get(key)
            if paired:
                selected = paired.model_copy(update={"match_type": "text_exact" if exact else "vector"})
                rank = 0 if exact else 1
                score = paired.score
            else:
                selected = hit.model_copy(update={"match_type": "text_exact" if exact else "text"})
                rank = 0 if exact else 2
                score = hit.score
            if key not in seen:
                ranked.append((rank, -score, hit.id, selected))
                seen.add(key)
        for key, hit in vector_by_key.items():
            if key not in seen:
                ranked.append((1, -hit.score, hit.id, hit))
                seen.add(key)
        ranked.sort(key=lambda item: (item[0], item[1], item[2]))
        deduped: list[SearchHit] = []
        seen_hashes: set[str] = set()
        accepted_sigs: list[tuple[str, frozenset[str]]] = []
        for _, _, _, hit in ranked:
            if _is_mojibake(hit.content):
                continue
            ch = str((hit.payload or {}).get("content_hash") or hashlib.sha256(hit.content.strip().encode("utf-8", errors="replace")).hexdigest())
            if ch in seen_hashes:
                continue
            if _is_near_duplicate(hit.content, accepted_sigs):
                continue
            seen_hashes.add(ch)
            deduped.append(hit)
            if len(deduped) >= limit:
                break
        diagnostics["retrieval_paths"] = {"vector": vector_ok, "text": text_ok}
        diagnostics["deduped_hits"] = len(deduped)
        degraded = not vector_ok or not text_ok
        return deduped, diagnostics, degraded
