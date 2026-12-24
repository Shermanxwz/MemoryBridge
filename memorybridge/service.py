from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import uuid
from typing import Any

from .backup_status import load_status
from .config import Settings
from .embedding import EmbeddingUnavailable, OpenAICompatibleEmbedding, embedding_input
from .lexical import lexical_rank
from .living_truth import (
    LIVING_BRIEF_VIRTUAL_IDS,
    LivingTruthStore,
    rerank_episodic_hits,
)
from .models import (
    Ack,
    MemoryPut,
    MemoryRecord,
    SearchHit,
    SearchResult,
    next_time_ns,
    utc_now,
)
from .qdrant import QdrantError, QdrantHTTP
from .search_index import SearchIndexManager, extract_search_content, search_point_id

log = logging.getLogger("memorybridge.indexing")

SEQ_POINT_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "memorybridge:sequence-clock"))


class MemoryService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.qdrant = QdrantHTTP(settings.qdrant_url, settings.qdrant_api_key)
        self.embedder = (
            OpenAICompatibleEmbedding(
                settings.embed_base_url,
                settings.embed_model,
                api_key=settings.embed_api_key,
                expected_dim=settings.embed_dim,
                timeout=settings.embed_timeout,
            )
            if settings.embedding_enabled
            else None
        )
        self.search_index = SearchIndexManager(settings, self.qdrant, self.embedder)
        self.living_truth = LivingTruthStore(settings, self.qdrant, embedder=self.embedder)
        self._put_lock = asyncio.Lock()
        self._seq_lock = asyncio.Lock()
        self._last_seq: int | None = None
        self._ensured = False

    async def close(self) -> None:
        await self.qdrant.close()
        if self.embedder:
            await self.embedder.close()

    async def ensure(self) -> None:
        if self._ensured:
            return
        await self.qdrant.ensure_vectorless_collection(self.settings.write_collection)
        await self.qdrant.ensure_vectorless_collection(self.settings.meta_collection)
        try:
            await self.qdrant.ensure_integer_index(self.settings.write_collection, "seq")
        except QdrantError:
            # Index creation is an optimization. memory_since has an application-side fallback.
            pass
        if hasattr(self.qdrant, "ensure_payload_index"):
            for col, field, schema in (
                (self.settings.write_collection, "index_status", "keyword"),
                (self.settings.write_collection, "source_agent", "keyword"),
                (self.settings.meta_collection, "kind", "keyword"),
                (self.settings.meta_collection, "status", "keyword"),
                (self.settings.meta_collection, "fact_key", "keyword"),
            ):
                try:
                    await self.qdrant.ensure_payload_index(col, field, schema)
                except QdrantError:
                    pass
        self._ensured = True

    async def _next_seq(self) -> int:
        async with self._seq_lock:
            if self._last_seq is None:
                point = await self.qdrant.get_point(self.settings.meta_collection, SEQ_POINT_ID)
                payload = (point or {}).get("payload") or {}
                self._last_seq = int(payload.get("last_seq", 0))
            self._last_seq = next_time_ns(self._last_seq)
            await self.qdrant.upsert_payload_point(
                self.settings.meta_collection,
                SEQ_POINT_ID,
                {"kind": "sequence_clock", "last_seq": self._last_seq, "updated_at": utc_now()},
            )
            return self._last_seq

    async def put(self, put: MemoryPut) -> dict[str, Any]:
        await self.ensure()
        memory_id = put.deterministic_id()
        # MemoryBridge's packaged production topology is a single MCP service process.
        # Serialize the first-writer-wins check and raw upsert so concurrent retries
        # with the same idempotency key cannot both allocate a sequence and race an
        # overwrite inside that process.
        async with self._put_lock:
            existing = await self.qdrant.get_point(self.settings.write_collection, memory_id)
            if existing:
                payload = existing.get("payload") or {}
                return {
                    "id": memory_id,
                    "seq": payload.get("seq"),
                    "stored": True,
                    "duplicate": True,
                    "index_status": payload.get("index_status", "unknown"),
                }
            seq = await self._next_seq()
            record = MemoryRecord.from_put(put, memory_id=memory_id, seq=seq)
            await self.qdrant.upsert_payload_point(self.settings.write_collection, memory_id, record.payload())
            living_result = await self._maybe_project_living_fact(put, memory_id=memory_id, created_at=record.created_at)
            response: dict[str, Any] = {
                "id": memory_id,
                "seq": seq,
                "stored": True,
                "duplicate": False,
                "index_status": record.index_status,
            }
            if living_result is not None:
                response["living_truth"] = living_result
            return response

    async def _maybe_project_living_fact(
        self,
        put: MemoryPut,
        *,
        memory_id: str,
        created_at: str,
    ) -> dict[str, Any] | None:
        meta = put.metadata if isinstance(put.metadata, dict) else {}
        kind = str(meta.get("kind") or "").strip().lower()
        fact_key = str(meta.get("fact_key") or "").strip()
        if not fact_key and kind not in {"fact", "fact_update", "correction", "living_fact"}:
            return None
        if not fact_key:
            seed = f"{put.project or 'general'}.{put.content[:64]}"
            fact_key = f"fact.{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:12]}"
        superseded_raw = (
            meta.get("superseded_values")
            or meta.get("supersedes_values")
            or meta.get("supersedes_value")
            or meta.get("supersedes")
        )
        if isinstance(superseded_raw, str):
            superseded_values = [superseded_raw]
        elif isinstance(superseded_raw, list):
            superseded_values = [str(v) for v in superseded_raw if v]
        else:
            superseded_values = []
        entities_raw = meta.get("entity_terms")
        entity_terms = [str(v) for v in entities_raw if v] if isinstance(entities_raw, list) else []
        if put.project:
            entity_terms.append(put.project)
        source = str(meta.get("fact_source") or ("user_correction" if kind in {"correction", "fact_update"} else "explicit_fact"))
        try:
            res = await self.living_truth.upsert_fact(
                fact_key=fact_key,
                statement=str(meta.get("statement") or put.content),
                domain=meta.get("domain"),
                source=source,
                authority=meta.get("authority"),
                evidence=str(meta.get("evidence") or f"memory_put:{put.source_agent}:{memory_id}"),
                entity_terms=entity_terms,
                superseded_values=superseded_values,
                source_memory_id=memory_id,
                verified_at=created_at,
            )
            if res.get("ok") and res.get("action") in {"created", "superseded", "confirmed"}:
                await self.living_truth.render_and_store_brief()
            return res
        except Exception as exc:
            log.warning("living truth projection skipped: %s", type(exc).__name__)
            return None

    @staticmethod
    def _extract_content(payload: dict[str, Any]) -> str:
        for key in ("content", "text", "memory", "summary", "message"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    @staticmethod
    def _point_to_record(collection: str, point: dict[str, Any]) -> dict[str, Any]:
        payload = point.get("payload") or {}
        return {
            "id": str(point.get("id")),
            "collection": collection,
            "content": MemoryService._extract_content(payload),
            "payload": payload,
        }

    @staticmethod
    def _encode_scan_cursor(collection_index: int, offset: str | int | None) -> str:
        raw = json.dumps({"ci": collection_index, "offset": offset}, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @staticmethod
    def _decode_scan_cursor(cursor: str | None) -> tuple[int, str | int | None]:
        if not cursor:
            return 0, None
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()))
        return int(data.get("ci", 0)), data.get("offset")

    async def scan(self, *, limit: int = 100, cursor: str | None = None) -> dict[str, Any]:
        collections = self.settings.all_source_collections
        if not collections:
            return {"items": [], "next_cursor": None}
        ci, offset = self._decode_scan_cursor(cursor)
        items: list[dict[str, Any]] = []
        while ci < len(collections) and len(items) < limit:
            collection = collections[ci]
            if not await self.qdrant.collection_exists(collection):
                ci += 1
                offset = None
                continue
            points, next_offset = await self.qdrant.scroll(
                collection, limit=limit - len(items), offset=offset
            )
            items.extend(self._point_to_record(collection, p) for p in points)
            if next_offset is not None:
                return {"items": items, "next_cursor": self._encode_scan_cursor(ci, next_offset)}
            ci += 1
            offset = None
        next_cursor = self._encode_scan_cursor(ci, None) if ci < len(collections) else None
        return {"items": items, "next_cursor": next_cursor}


    async def since(self, cursor: int, *, limit: int = 100) -> dict[str, Any]:
        await self.ensure()
        filt = {"must": [{"key": "seq", "range": {"gt": int(cursor)}}]}
        try:
            points, _ = await self.qdrant.scroll(
                self.settings.write_collection,
                limit=limit + 1,
                filter_=filt,
                order_by={"key": "seq", "direction": "asc"},
            )
        except QdrantError:
            points, _ = await self.qdrant.scroll(
                self.settings.write_collection, limit=max(limit * 10, 1000), filter_=filt
            )
            points.sort(key=lambda p: int((p.get("payload") or {}).get("seq", 0)))
        has_more = len(points) > limit
        points = points[:limit]
        raw_items = [self._point_to_record(self.settings.write_collection, p) for p in points]
        head = max([cursor, *[int(i["payload"].get("seq", 0)) for i in raw_items]])
        items = raw_items
        return {"items": items, "cursor": head, "has_more": has_more}

    async def get(self, memory_id: str, collection: str | None = None) -> dict[str, Any] | None:
        if memory_id in LIVING_BRIEF_VIRTUAL_IDS:
            return await self.living_truth.get_brief()
        candidates = (collection,) if collection else self.settings.all_source_collections
        for name in candidates:
            if not name or not await self.qdrant.collection_exists(name):
                continue
            point = await self.qdrant.get_point(name, memory_id)
            if point:
                return self._point_to_record(name, point)
        return None

    async def recent(self, *, limit: int = 50) -> list[dict[str, Any]]:
        await self.ensure()
        fetch_limit = limit
        try:
            points, _ = await self.qdrant.scroll(
                self.settings.write_collection,
                limit=fetch_limit,
                order_by={"key": "seq", "direction": "desc"},
            )
        except QdrantError:
            points, _ = await self.qdrant.scroll(self.settings.write_collection, limit=max(fetch_limit * 5, 500))
            points.sort(key=lambda p: int((p.get("payload") or {}).get("seq", 0)), reverse=True)
            points = points[:fetch_limit]
        records = [self._point_to_record(self.settings.write_collection, p) for p in points]
        return records[:limit]

    async def ack(self, ack: Ack) -> dict[str, Any]:
        await self.ensure()
        point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "memorybridge:consumer:" + ack.consumer))
        await self.qdrant.upsert_payload_point(
            self.settings.meta_collection,
            point_id,
            {"kind": "consumer_ack", **ack.model_dump()},
        )
        return {"ok": True, **ack.model_dump()}

    async def _head_seq(self) -> int:
        await self.ensure()
        point = await self.qdrant.get_point(self.settings.meta_collection, SEQ_POINT_ID)
        return int(((point or {}).get("payload") or {}).get("last_seq", 0))

    async def status(self) -> dict[str, Any]:
        await self.ensure()
        collections: dict[str, Any] = {}
        discovered_fallbacks: tuple[str, ...] = ()
        if self.settings.fallback_enabled:
            try:
                names = await self.qdrant.list_collections()
                prefix = self.settings.fallback_collection + "__"
                discovered_fallbacks = tuple(name for name in names if name.startswith(prefix))
            except Exception:
                pass
        for name in dict.fromkeys(
            (*self.settings.all_source_collections, *self.settings.all_vector_collections, *discovered_fallbacks,
             *((self.settings.search_generation(self.settings.effective_search_index_dim),)
               if self.settings.effective_search_index_dim else ()))
        ):
            try:
                collections[name] = {"exists": await self.qdrant.collection_exists(name)}
                if collections[name]["exists"]:
                    collections[name]["count"] = await self.qdrant.count(name)
            except Exception as exc:
                collections[name] = {"exists": False, "error": str(exc)}
        acks: list[dict[str, Any]] = []
        try:
            points, _ = await self.qdrant.scroll(
                self.settings.meta_collection,
                limit=1000,
                filter_={"must": [{"key": "kind", "match": {"value": "consumer_ack"}}]},
            )
            acks = [p.get("payload") or {} for p in points]
        except Exception:
            pass
        head = await self._head_seq()
        for row in acks:
            try:
                row["lag_records"] = await self.qdrant.count(
                    self.settings.write_collection,
                    filter_={"must": [{"key": "seq", "range": {"gt": int(row.get("cursor", 0))}}]},
                )
            except Exception:
                row["lag_records"] = None
        indexing: dict[str, int | None] = {"pending": None, "indexed": None}
        if await self.qdrant.collection_exists(self.settings.write_collection):
            try:
                indexing["pending"] = await self.qdrant.count(
                    self.settings.write_collection,
                    filter_={"must_not": [{"key": "index_status", "match": {"value": "indexed"}}]},
                )
                indexing["indexed"] = await self.qdrant.count(
                    self.settings.write_collection,
                    filter_={"must": [{"key": "index_status", "match": {"value": "indexed"}}]},
                )
            except Exception:
                pass
        archive: dict[str, Any] = {}
        backup = load_status(self.settings.archive_dir / "backup-status",
                             self.settings.backup_status_jobs, max_age=self.settings.backup_max_age)
        for name in self.settings.effective_snapshot_collections:
            folder = self.settings.archive_dir / name
            manifests = sorted(folder.glob("*.manifest.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            archive[name] = {
                "latest_manifest": str(manifests[0]) if manifests else None,
                "archive_present": bool(manifests),
            }
        for job in backup["jobs"].values():
            for name, evidence in (job.get("last_success") or {}).get("collections", {}).items():
                archive[name] = {**archive.get(name, {}), "archive_present": True,
                                 "source": "external_cloud_backup",
                                 "healthy": job.get("source_backup_healthy", job["healthy"]),
                                 "fresh": job["fresh"], **evidence}
        search_index = await self.search_index.status(self.settings.all_source_collections)
        try:
            living_truth = await self.living_truth.status_summary()
        except Exception:
            living_truth = {"enabled": True, "active_facts": 0, "superseded_facts": 0, "brief_present": False}
        if self.settings.search_v2_enabled and search_index["coverage_complete"]:
            fallback_order = ["agent-native", "qwen/unified-hybrid", "lexical", "raw/recent"]
        else:
            fallback_order = ["agent-native", "legacy-vector", "lexical", "raw/recent"]
        return {
            "service": "MemoryBridge",
            "schema": 1,
            "head_cursor": head,
            "embedding": {
                "enabled": self.settings.embedding_enabled,
                "model": self.settings.embed_model if self.settings.embedding_enabled else None,
            },
            "collections": collections,
            "consumers": acks,
            "indexing": indexing,
            "search_index": search_index,
            "living_truth": living_truth,
            "archive": archive,
            "backup": backup,
            "fallback_order": fallback_order,
        }

    async def _vector_search(self, query: str, limit: int) -> tuple[list[SearchHit], dict[str, Any]]:
        if not self.embedder:
            raise EmbeddingUnavailable("embedding fallback is not configured")
        vector = await self.embedder.embed(query)
        errors: dict[str, str] = {}
        generated = (self.settings.fallback_generation(len(vector)),) if self.settings.fallback_enabled else ()
        collections = (*generated, *self.settings.all_vector_collections)
        for collection in dict.fromkeys(collections):
            if not await self.qdrant.collection_exists(collection):
                continue
            try:
                points = await self.qdrant.query_vector(collection, vector, limit=limit)
                hits = []
                for p in points:
                    payload = p.get("payload") or {}
                    source_id = str(p.get("id"))
                    hits.append(
                        SearchHit(
                            id=source_id,
                            content=self._extract_content(payload),
                            score=float(p.get("score", 0.0)),
                            collection=collection,
                            payload=payload,
                            source_collection=str(payload.get("source_collection") or self.settings.write_collection),
                            source_id=str(payload.get("source_id") or source_id),
                            created_at=payload.get("created_at"),
                            match_type="vector",
                        )
                    )
                if hits:
                    return hits, {"collection": collection, "dimension": len(vector), "errors": errors}
            except Exception as exc:
                errors[collection] = str(exc)
        return [], {"dimension": len(vector), "errors": errors}

    async def _lexical_search(self, query: str, limit: int) -> list[SearchHit]:
        docs: list[tuple[str, str, str, dict[str, Any]]] = []
        remaining = self.settings.lexical_max_points
        for collection in self.settings.all_source_collections:
            if remaining <= 0 or not await self.qdrant.collection_exists(collection):
                continue
            offset: str | int | None = None
            while remaining > 0:
                batch = min(250, remaining)
                points, offset = await self.qdrant.scroll(collection, limit=batch, offset=offset)
                for p in points:
                    payload = p.get("payload") or {}
                    docs.append((str(p.get("id")), self._extract_content(payload), collection, payload))
                remaining -= len(points)
                if offset is None or not points:
                    break
        hits = lexical_rank(query, docs, limit=limit)
        for hit in hits:
            hit.source_collection = hit.collection
            hit.source_id = hit.id
            hit.created_at = (hit.payload or {}).get("created_at") or (hit.payload or {}).get("timestamp")
            hit.match_type = "text"
        return hits

    async def _legacy_search(self, query: str, *, limit: int) -> SearchResult:
        diagnostics: dict[str, Any] = {}
        try:
            vector_hits, vector_diag = await self._vector_search(query, limit)
            diagnostics["vector"] = vector_diag
            if vector_hits:
                return SearchResult(mode="vector", degraded=False, hits=vector_hits, diagnostics=diagnostics)
        except Exception as exc:
            diagnostics["vector_error"] = str(exc)
        lexical_hits = await self._lexical_search(query, limit)
        if lexical_hits:
            return SearchResult(mode="lexical", degraded=True, hits=lexical_hits, diagnostics=diagnostics)
        recent = await self.recent(limit=limit)
        raw_hits = [
            SearchHit(
                id=item["id"],
                content=item["content"],
                score=0.0,
                collection=item["collection"],
                payload=item["payload"],
                source_collection=item["collection"],
                source_id=item["id"],
                created_at=(item["payload"] or {}).get("created_at"),
            )
            for item in recent
        ]
        return SearchResult(mode="raw", degraded=True, hits=raw_hits, diagnostics=diagnostics)

    async def _apply_living_truth(
        self,
        query: str,
        result: SearchResult,
        *,
        limit: int,
        query_vector: list[float] | None = None,
    ) -> SearchResult:
        try:
            truth_hits, active_facts = await self.living_truth.match_query_hits(
                query,
                max_hits=min(4, max(1, limit // 2)),
                query_vector=query_vector,
            )
        except Exception:
            result.hits = result.hits[:limit]
            return result
        if not active_facts:
            result.hits = result.hits[:limit]
            return result
        episodic = rerank_episodic_hits(result.hits, active_facts)
        if truth_hits:
            merged: list[SearchHit] = list(truth_hits)
            seen = {(h.source_collection, h.source_id) for h in merged}
            for hit in episodic:
                key = (hit.source_collection, hit.source_id)
                if key not in seen:
                    merged.append(hit)
                    seen.add(key)
            result.hits = merged[:limit]
        else:
            result.hits = episodic[:limit]
        result.diagnostics["living_truth"] = {
            "active_facts": len(active_facts),
            "promoted_hits": len(truth_hits),
        }
        return result

    async def search(self, query: str, *, limit: int | None = None) -> SearchResult:
        limit = max(1, min(limit or self.settings.search_top_k, 100))
        coverage = await self.search_index.status(
            self.settings.all_source_collections, include_details=False
        )
        if self.settings.search_v2_enabled and coverage["coverage_complete"]:
            hits, diagnostics, degraded = await self.search_index.hybrid_search(
                query,
                limit=limit,
                min_score=self.settings.search_min_vector_score,
            )
            recent_qv = getattr(self.search_index, "_recent_query_vectors", None)
            query_vector = recent_qv.get(query) if isinstance(recent_qv, dict) else None
            if query_vector is None:
                last_qv = getattr(self.search_index, "_last_query_vector", None)
                if isinstance(last_qv, tuple) and len(last_qv) == 2 and last_qv[0] == query:
                    query_vector = last_qv[1]
            result = SearchResult(
                mode=(
                    "vector"
                    if diagnostics.get("vector_hits_after_threshold", 0) > 0
                    else "lexical"
                ),
                degraded=degraded,
                hits=hits,
                diagnostics={"search_index": coverage, "hybrid": diagnostics},
                strategy="hybrid",
                coverage_complete=True,
            )
            return await self._apply_living_truth(query, result, limit=limit, query_vector=query_vector)

        result = await self._legacy_search(query, limit=limit)
        result.coverage_complete = bool(coverage["coverage_complete"])
        result.strategy = "legacy"
        result.diagnostics["search_index"] = coverage
        if self.settings.search_v2_enabled:
            result.degraded = True
            result.diagnostics["search_v2_fallback"] = "index_coverage_incomplete"
        return await self._apply_living_truth(query, result, limit=limit)

    async def backfill_search_index(
        self,
        *,
        source_collections: tuple[str, ...] | None = None,
        page_size: int = 128,
        batch_size: int | None = None,
        max_pages: int | None = None,
        reconcile: bool = False,
    ) -> dict[str, Any]:
        await self.ensure()
        return await self.search_index.backfill(
            source_collections=source_collections or self.settings.all_source_collections,
            page_size=page_size,
            batch_size=batch_size,
            max_pages=max_pages,
            reconcile=reconcile,
        )

    async def retry_search_index_failures(
        self, *, limit: int = 32, force: bool = False
    ) -> dict[str, int]:
        await self.ensure()
        return await self.search_index.retry_failures(limit=limit, force=force)

    async def _needs_index(self, points: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Treat source flags as hints, not proof a derived index survived restore.

        Only inspect generations owned by the configured embedding model. This
        repairs missing/partial indexes and model changes without resetting or
        deleting source records. Failed embeddings remain retryable next pass.
        """
        pending: list[dict[str, Any]] = []
        groups: dict[str, list[dict[str, Any]]] = {}
        for point in points:
            payload = point.get("payload") or {}
            input_mismatch = "embedding_input" in payload and payload["embedding_input"] != embedding_input(
                self._extract_content(payload)
            )[1]
            if self.settings.fallback_enabled:
                target = payload.get("fallback_collection", "")
                try:
                    dimension = int(target.rsplit("__", 1)[1])
                    valid_target = target == self.settings.fallback_generation(dimension) and dimension > 0
                    if self.settings.embed_dim is not None:
                        valid_target = valid_target and dimension == self.settings.embed_dim
                except (ValueError, IndexError, AttributeError):
                    valid_target = False
                if (
                    payload.get("index_status") != "indexed"
                    or not valid_target
                    or payload.get("embedding_model") != self.settings.embed_model
                    or input_mismatch
                ):
                    pending.append(point)
                else:
                    groups.setdefault(target, []).append(point)
            else:
                if (
                    payload.get("index_status") != "indexed"
                    or payload.get("embedding_model") != self.settings.embed_model
                    or input_mismatch
                ):
                    pending.append(point)
        if self.settings.fallback_enabled:
            for target, originals in groups.items():
                if not await self.qdrant.collection_exists(target):
                    pending.extend(originals)
                    continue
                vectors = await self.qdrant.get_points(target, [point["id"] for point in originals])
                indexed = {str(point["id"]): point.get("payload") or {} for point in vectors}
                for point in originals:
                    source = point.get("payload") or {}
                    replica = indexed.get(str(point["id"]))
                    if replica is None or any(
                        replica.get(field) != source.get(field)
                        for field in ("seq", "content_hash", "content", "embedding_model", *(
                            ("embedding_input",) if "embedding_input" in source else ()
                        ))
                    ):
                        pending.append(point)
        dimension = self.settings.embed_dim
        if dimension is None:
            for point in points:
                target = str((point.get("payload") or {}).get("fallback_collection", ""))
                try:
                    candidate = int(target.rsplit("__", 1)[1])
                except (ValueError, IndexError):
                    continue
                if candidate > 0 and target == self.settings.fallback_generation(candidate):
                    dimension = candidate
                    break
        search_dimension = self.settings.effective_search_index_dim or dimension
        if self.embedder and search_dimension:
            search_generation = self.settings.search_generation(search_dimension)
            originals = {str(point.get("id")): point for point in points}
            search_pending: list[dict[str, Any]] = []
            if not await self.qdrant.collection_exists(search_generation):
                search_pending.extend(points)
            else:
                search_ids = [search_point_id(self.settings.write_collection, point["id"]) for point in points]
                search_points = await self.qdrant.get_points(search_generation, search_ids)
                indexed = {str(point["id"]): point.get("payload") or {} for point in search_points}
                for point in originals.values():
                    source_payload = point.get("payload") or {}
                    content = extract_search_content(source_payload)
                    if not content:
                        continue
                    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
                    target_id = search_point_id(self.settings.write_collection, point["id"])
                    replica = indexed.get(target_id)
                    if replica is None or any(
                        replica.get(field) != expected
                        for field, expected in (
                            ("content_hash", digest),
                            ("embedding_model", self.settings.embed_model),
                            ("embedding_dimension", search_dimension),
                            ("search_schema_version", 1),
                        )
                    ) or (replica is not None and "embedding_input" in replica and replica["embedding_input"] !=
                          embedding_input(extract_search_content(source_payload, strip=False) or content)[1]):
                        search_pending.append(point)
            pending.extend(search_pending)
        unique: dict[str, dict[str, Any]] = {}
        for point in pending:
            unique[str(point.get("id"))] = point
        deferred = await self.search_index.deferred_source_ids(
            self.settings.write_collection,
            [point["id"] for point in unique.values() if point.get("id") is not None],
            source_payloads={str(point["id"]): point.get("payload") or {} for point in unique.values()},
        )
        return [point for key, point in unique.items() if key not in deferred]

    async def index_pending(self, *, limit: int = 50, only_unindexed: bool = False) -> dict[str, int]:
        result = {"indexed": 0, "failed": 0, "skipped": 0, "search_indexed": 0, "search_failed": 0}
        if not self.embedder or limit <= 0:
            return result
        await self.ensure()
        try:
            await self.search_index.check_embedding_ready()
        except EmbeddingUnavailable:
            return result
        kind = "embedding_index_cursor"
        source = self.settings.write_collection
        if only_unindexed:
            points, _ = await self.qdrant.scroll(
                source,
                limit=max(50, min(limit * 4, 250)),
                filter_={"must_not": [{"key": "index_status", "match": {"value": "indexed"}}]},
            )
            eligible = await self._needs_index(points)
            for point in eligible[:limit]:
                await self._index_single_point(source, point, result)
            return result
        checkpoint = await self.search_index.work_cursor(kind, source)
        offset = checkpoint.get("cursor")
        exclusive = checkpoint.get("exclusive", False)
        attempted = 0
        # Persist a bounded round-robin scan. Eligibility is checked before the
        # work limit, and retaining a failed point never pins the first page.
        for _ in range(8):
            points, next_offset = await self.qdrant.scroll(
                source, limit=max(100, min(limit * 5, 500)), offset=offset
            )
            if exclusive:
                points = [point for point in points if str(point.get("id")) != str(offset)]
            for point in await self._needs_index(points):
                await self.search_index.save_work_cursor(kind, source, point["id"], exclusive=True)
                attempted += 1
                should_stop = await self._index_single_point(source, point, result)
                if should_stop:
                    return result
                if attempted >= limit:
                    return result
            await self.search_index.save_work_cursor(kind, source, next_offset)
            if next_offset is None:
                break
            offset, exclusive = next_offset, False
        return result

    async def _index_single_point(
        self,
        source: str,
        point: dict[str, Any],
        result: dict[str, int],
    ) -> bool:
        """Index one pending point; returns True if caller should stop batch immediately."""
        assert self.embedder is not None
        payload = point.get("payload") or {}
        content = self._extract_content(payload)
        projected, input_metadata = embedding_input(content)
        try:
            await self.search_index.check_embedding_ready()
            vector = await self.embedder.embed(projected, timeout=self.settings.embed_index_timeout)
            indexed_payload: dict[str, Any] = {
                "index_status": "indexed",
                "indexed_at": utc_now(),
                "embedding_model": self.settings.embed_model,
                "embedding_input": input_metadata,
            }
            if self.settings.fallback_enabled:
                fallback_collection = self.settings.fallback_generation(len(vector))
                await self.qdrant.ensure_vector_collection(fallback_collection, size=len(vector), distance="Cosine")
                indexed_payload["fallback_collection"] = fallback_collection
                await self.qdrant.upsert_vector_point(
                    fallback_collection, point["id"], vector, {**payload, **indexed_payload}
                )
                try:
                    if await self.search_index.upsert_source_vector(
                        source_collection=source, source_id=point["id"],
                        source_payload={**payload, "embedding_input": input_metadata}, vector=vector,
                        record_failure=False,
                    ):
                        result["search_indexed"] += 1
                except Exception as error:
                    result["search_failed"] += 1
                    await self.search_index._store_issue(
                        kind="search_index_failure", source_collection=source, source_id=point["id"],
                        source_payload=payload, reason=type(error).__name__, error=error,
                        content_digest=hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest(),
                        input_metadata=input_metadata,
                    )
                    log.warning("unified index write failed: %s", type(error).__name__)
            else:
                # Unified-search-only mode: single canonical vector+text write, zero legacy fallback duplication.
                if await self.search_index.upsert_source_vector(
                    source_collection=source,
                    source_id=point["id"],
                    source_payload={**payload, "embedding_input": input_metadata},
                    vector=vector,
                    record_failure=True,
                ):
                    result["search_indexed"] += 1
                    search_gen = self.search_index.generation()
                    if search_gen:
                        indexed_payload["search_collection"] = search_gen
            await self.qdrant.set_payload(source, point["id"], indexed_payload)
            await self.search_index._clear_issue("embedding_index_failure", source, point["id"])
            result["indexed"] += 1
            return False
        except Exception as error:
            if isinstance(error, EmbeddingUnavailable) and error.kind == "cooldown":
                return True
            result["failed"] += 1
            await self.search_index._store_issue(
                kind="embedding_index_failure", source_collection=source, source_id=point["id"],
                source_payload=payload, reason=type(error).__name__, error=error,
                content_digest=hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest(),
                input_metadata=input_metadata,
            )
            await self.search_index.record_embedding_failure(error)
            log.warning("derived embedding failed: kind=%s status=%s", getattr(error, "kind", type(error).__name__),
                        getattr(error, "status_code", None))
            return isinstance(error, EmbeddingUnavailable) and error.kind not in {"input_rejected", "context_length"}

    async def pending_unindexed_count(self) -> int:
        if not await self.qdrant.collection_exists(self.settings.write_collection):
            return 0
        return await self.qdrant.count(
            self.settings.write_collection,
            filter_={"must_not": [{"key": "index_status", "match": {"value": "indexed"}}]},
        )

    async def raw_record_count(self) -> int:
        if not await self.qdrant.collection_exists(self.settings.write_collection):
            return 0
        return await self.qdrant.count(self.settings.write_collection)
