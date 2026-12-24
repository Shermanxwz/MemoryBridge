"""Self-evolving derived canonical truth layer ("Living Truth") for MemoryBridge.

Invariants preserved:
- `memorybridge_raw` is NEVER deleted or mutated (append-only recovery boundary).
- Canonical state cards (`living_fact`) and the rendered brief (`living_brief`)
  live in `memorybridge_meta` as disposable, auditable, rebuildable derived state.
- Zero human maintenance / zero pending_review queues: conflicts resolve
  autonomously via a strict Authority Hierarchy:
    4: local_observation       (objective host/service observation)
    3: user_correction     (explicit user correction / fact_update)
    2: nightly_consolidation (evidence-verified local LLM distillation)
    1: episodic            (ordinary historical logs)
"""
from __future__ import annotations

import asyncio
import errno
import hashlib
import math
import os
import re
import tempfile
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import Settings
from .models import SearchHit, utc_now
from .qdrant import QdrantError, QdrantHTTP
from .search_index import project_vector

LIVING_FACT_KIND = "living_fact"
LIVING_BRIEF_KIND = "living_brief"
CONSOLIDATION_CURSOR_KIND = "consolidation_cursor"
LIVING_BRIEF_VIRTUAL_IDS = frozenset({"living-brief", "memorybridge:living-brief"})
LIVING_BRIEF_POINT_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "memorybridge:living_brief:current"))
CONSOLIDATION_CURSOR_POINT_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "memorybridge:consolidation_cursor:v1"))
LIVING_TRUTH_COLLECTION_LABEL = "memorybridge_living_truth"

VALID_DOMAINS = ("infra", "project", "rule", "business", "preference")
DOMAIN_LABELS = {
    "infra": "Infrastructure & Host Topology",
    "project": "Active Projects & Services",
    "rule": "Operational Rules & Constraints",
    "business": "Business & Accounts",
    "preference": "Preferences & Workflow",
}

AUTHORITY_BY_SOURCE = {
    "local_observation": 4,
    "user_correction": 3,
    "fact_update": 3,
    "explicit_fact": 3,
    "curated_truth": 3,
    "nightly_consolidation": 2,
    "consolidation": 2,
    "episodic": 1,
}

BEGIN_MARKER = "<!-- BEGIN MEMORYBRIDGE_LIVING_TRUTH -->"
END_MARKER = "<!-- END MEMORYBRIDGE_LIVING_TRUTH -->"

_FACT_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,95}$")
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9._:/-]{1,63}|[\u4e00-\u9fff]{2,}", re.IGNORECASE)
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(
        r"(?i)(?:\b(?:password|passwd|pwd|api[-_ ]?key|bearer(?:[-_ ]?token)?|access[-_ ]?token|"
        r"refresh[-_ ]?token|client[-_ ]?secret|private[-_ ]?key|secret)\b|密码|口令|令牌|密钥|私钥)"
        r"\s*[:=]\s*\S+"
    ),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    re.compile(r"\b(?:sk|sk-proj|rk|ghp|gho|ghu|ghs|github_pat|whsec)_[A-Za-z0-9_-]{12,}\b"),
)

_BRIEF_QUERY_HINTS = (
    "living-brief",
    "living brief",
    "活体简报",
    "当前拓扑",
    "当前架构",
    "最新拓扑",
    "服务器分布",
    "主机拓扑",
    "current topology",
    "current state",
)


def contains_secret(text: str) -> bool:
    return any(p.search(text or "") for p in _SECRET_PATTERNS)


def normalize_fact_key(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", str(raw or "").strip().lower()).strip(".-_")
    cleaned = re.sub(r"[._-]{2,}", ".", cleaned)[:96]
    if not cleaned or not _FACT_KEY_RE.fullmatch(cleaned):
        digest = hashlib.sha256(str(raw or "").encode("utf-8")).hexdigest()[:12]
        return f"fact.{digest}"
    return cleaned


def normalize_domain(raw: str | None, fact_key: str = "") -> str:
    cand = str(raw or "").strip().lower()
    if cand in VALID_DOMAINS:
        return cand
    prefix = fact_key.split(".", 1)[0] if fact_key else ""
    if prefix in VALID_DOMAINS:
        return prefix
    if prefix in {"service", "host", "vps", "network", "backup", "docker", "ollama"}:
        return "infra"
    return "project"


def normalize_statement(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip())


def active_fact_point_id(fact_key: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"memorybridge:living_fact:active:{normalize_fact_key(fact_key)}"))


def superseded_fact_point_id(fact_key: str, version: int, digest: str) -> str:
    return str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"memorybridge:living_fact:superseded:{normalize_fact_key(fact_key)}:{version}:{digest[:12]}",
        )
    )


def _extract_tokens(text: str) -> set[str]:
    out: set[str] = set()
    folded = (text or "").casefold()
    for match in _WORD_RE.finditer(folded):
        tok = match.group(0)
        out.add(tok)
        # For Chinese spans, also include 2-char bigrams for robust matching.
        if len(tok) > 2 and "\u4e00" <= tok[0] <= "\u9fff":
            for idx in range(len(tok) - 1):
                out.add(tok[idx : idx + 2])
    return out


def _parse_iso(ts: str | None) -> float | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        cleaned = ts.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except ValueError:
        return None


def _merge_superseded_values(existing: list[str], extra: list[str]) -> list[str]:
    seen: set[str] = set()
    merged: list[str] = []
    for item in [*existing, *extra]:
        val = normalize_statement(item)[:120]
        if not val:
            continue
        low = val.casefold()
        if low not in seen:
            seen.add(low)
            merged.append(val)
    return merged[-8:]


def _atomic_write_text(path: Path, content: str, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
            return
        finally:
            if tmp_path is not None and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
    except OSError as exc:
        # Single-file systemd ReadWritePaths bind mounts inside a ReadOnlyPaths parent
        # return EROFS on mkstemp or EBUSY/EXDEV on os.replace; fall back to in-place write
        # on an existing non-symlink file so sibling files in the parent stay read-only.
        if (
            exc.errno in {errno.EROFS, errno.EBUSY, errno.EXDEV}
            and path.is_file()
            and not path.is_symlink()
        ):
            with open(path, "r+", encoding="utf-8") as fh:
                fh.seek(0)
                fh.write(content)
                fh.truncate()
                fh.flush()
                os.fsync(fh.fileno())
            return
        raise


def _sync_one_agents_md(path: Path, block: str) -> tuple[bool, bool, int]:
    """Update sentinel block in one regular non-symlink AGENTS.md; returns (eligible, updated, block_bytes)."""
    if not path.is_file() or path.is_symlink():
        return False, False, 0
    existing = path.read_text(encoding="utf-8")
    if BEGIN_MARKER in existing and END_MARKER in existing:
        start = existing.index(BEGIN_MARKER)
        end = existing.index(END_MARKER) + len(END_MARKER)
        updated = existing[:start].rstrip() + "\n\n" + block + "\n" + existing[end:].lstrip()
    else:
        updated = existing.rstrip() + "\n\n" + block + "\n"
    block_bytes = len(block.encode("utf-8"))
    if updated != existing:
        mode = (path.stat().st_mode & 0o777) or 0o644
        _atomic_write_text(path, updated, mode=mode)
        return True, True, block_bytes
    return True, False, block_bytes


def sync_local_brief_files(
    *,
    full_brief: str,
    compact_brief: str,
    live_facts_path: Path | None = None,
    agents_md_path: Path | None = None,
    extra_agents_md_paths: Sequence[Path] | None = None,
) -> dict[str, Any]:
    """Atomically write standalone LIVE_FACTS.md and update bounded sentinel footer in AGENTS.md targets.

    Never modifies user-authored content outside the BEGIN/END sentinel block.
    """
    report: dict[str, Any] = {"live_facts_written": False, "agents_md_updated": False}
    if live_facts_path is not None:
        _atomic_write_text(live_facts_path, full_brief.rstrip() + "\n", mode=0o644)
        report["live_facts_written"] = True
        report["live_facts_bytes"] = len(full_brief.encode("utf-8"))

    targets: list[Path] = []
    seen_targets: set[str] = set()
    for candidate in (agents_md_path, *(extra_agents_md_paths or ())):
        if candidate is None:
            continue
        norm_key = str(candidate)
        if norm_key not in seen_targets:
            seen_targets.add(norm_key)
            targets.append(candidate)

    if targets:
        block = f"{BEGIN_MARKER}\n{compact_brief.strip()}\n{END_MARKER}"
        synced_paths: list[str] = []
        updated_paths: list[str] = []
        block_bytes = 0
        for target in targets:
            eligible, updated, b_bytes = _sync_one_agents_md(target, block)
            if eligible:
                synced_paths.append(str(target))
                block_bytes = b_bytes
            if updated:
                updated_paths.append(str(target))
        if updated_paths:
            report["agents_md_updated"] = True
        if synced_paths:
            report["agents_md_block_bytes"] = block_bytes
            report["agents_md_targets"] = synced_paths
            report["agents_md_updated_paths"] = updated_paths
    return report


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


class LivingTruthStore:
    """Manages derived active/superseded facts and living brief inside `memorybridge_meta`."""

    def __init__(
        self,
        settings: Settings,
        qdrant: QdrantHTTP,
        *,
        embedder: Any = None,
        cache_ttl: float = 15.0,
    ) -> None:
        self.settings = settings
        self.qdrant = qdrant
        self.embedder = embedder
        self._cache_ttl = cache_ttl
        self._active_cache: list[dict[str, Any]] | None = None
        self._active_cached_at: float = 0.0
        self._fact_vectors: dict[tuple[str, str, int], list[float]] = {}
        self._warmup_task: asyncio.Task[None] | None = None

    def invalidate_cache(self) -> None:
        self._active_cache = None
        self._active_cached_at = 0.0

    @staticmethod
    def _fact_embed_text(fact: dict[str, Any]) -> tuple[str, str]:
        key = str(fact.get("fact_key", ""))
        stmt = str(fact.get("statement", ""))
        entities = " ".join(str(e) for e in (fact.get("entity_terms") or []))
        text = f"{key}: {stmt} {entities}".strip()
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return text, digest

    def _schedule_vector_warmup(self, target_dim: int) -> None:
        if self.embedder is None or target_dim <= 0:
            return
        if self._warmup_task is not None and not self._warmup_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._warmup_task = loop.create_task(self.warm_fact_vectors(target_dim=target_dim))

    async def warm_fact_vectors(self, *, target_dim: int | None = None) -> int:
        """Warm and persist missing active Living Truth vectors in small batches without blocking search."""
        if self.embedder is None:
            return 0
        dim = target_dim or self.settings.effective_search_index_dim or self.settings.embed_dim or 768
        active = await self.list_facts(status="active", use_cache=True)
        missing: list[tuple[dict[str, Any], str, str, str]] = []
        for fact in active[:120]:
            key = str(fact.get("fact_key", ""))
            text, digest = self._fact_embed_text(fact)
            cache_key = (key, digest, dim)
            if cache_key in self._fact_vectors:
                continue
            stored_vec = fact.get("fact_embedding")
            if (
                fact.get("fact_embedding_digest") == digest
                and isinstance(stored_vec, list)
                and len(stored_vec) >= dim
            ):
                self._fact_vectors[cache_key] = list(stored_vec[:dim])
                continue
            missing.append((fact, key, digest, text))

        embedded = 0
        for start in range(0, len(missing), 8):
            chunk = missing[start : start + 8]
            try:
                if hasattr(self.embedder, "embed_many"):
                    try:
                        raw_vecs = await self.embedder.embed_many([item[3] for item in chunk], timeout=45.0)
                    except TypeError:
                        raw_vecs = await self.embedder.embed_many([item[3] for item in chunk])
                else:
                    raw_vecs = [await self.embedder.embed(item[3]) for item in chunk]
            except Exception:
                break
            for (fact, key, digest, _), vec in zip(chunk, raw_vecs, strict=False):
                projected = project_vector(vec, dim) if len(vec) > dim else list(vec)
                if len(projected) != dim:
                    continue
                self._fact_vectors[(key, digest, dim)] = projected
                fact["fact_embedding"] = projected
                fact["fact_embedding_digest"] = digest
                embedded += 1
                point_id = fact.get("_point_id") or active_fact_point_id(key)
                if hasattr(self.qdrant, "set_payload"):
                    try:
                        await self.qdrant.set_payload(
                            self.settings.meta_collection,
                            point_id,
                            {"fact_embedding": projected, "fact_embedding_digest": digest},
                        )
                    except Exception:
                        pass
        if embedded > 0:
            self.invalidate_cache()
        return embedded

    async def _ensure_fact_vectors(
        self,
        facts: list[dict[str, Any]],
        *,
        target_dim: int,
        allow_blocking_max: int = 4,
    ) -> dict[str, list[float]]:
        """Read persisted/RAM fact vectors in 0ms; never stall live search on big cold batches."""
        if self.embedder is None or not facts or target_dim <= 0:
            return {}
        out: dict[str, list[float]] = {}
        missing: list[tuple[dict[str, Any], str, str, str]] = []
        live_cache_keys: set[tuple[str, str, int]] = set()
        for fact in facts[:120]:
            key = str(fact.get("fact_key", ""))
            text, digest = self._fact_embed_text(fact)
            cache_key = (key, digest, target_dim)
            live_cache_keys.add(cache_key)
            cached = self._fact_vectors.get(cache_key)
            if cached is not None:
                out[key] = cached
                continue
            stored_vec = fact.get("fact_embedding")
            if (
                fact.get("fact_embedding_digest") == digest
                and isinstance(stored_vec, list)
                and len(stored_vec) >= target_dim
            ):
                vec = list(stored_vec[:target_dim])
                self._fact_vectors[cache_key] = vec
                out[key] = vec
                continue
            missing.append((fact, key, digest, text))

        if missing:
            if len(missing) > allow_blocking_max:
                # Never stall a live memory_search call for 30s on cold startup; warm in background.
                self._schedule_vector_warmup(target_dim)
                return out
            try:
                if hasattr(self.embedder, "embed_many"):
                    try:
                        raw_vecs = await self.embedder.embed_many([item[3] for item in missing], timeout=6.0)
                    except TypeError:
                        raw_vecs = await self.embedder.embed_many([item[3] for item in missing])
                else:
                    raw_vecs = [await self.embedder.embed(item[3]) for item in missing]
                for (fact, key, digest, _), vec in zip(missing, raw_vecs, strict=False):
                    projected = project_vector(vec, target_dim) if len(vec) > target_dim else list(vec)
                    if len(projected) == target_dim:
                        self._fact_vectors[(key, digest, target_dim)] = projected
                        out[key] = projected
                        point_id = fact.get("_point_id") or active_fact_point_id(key)
                        if hasattr(self.qdrant, "set_payload"):
                            try:
                                await self.qdrant.set_payload(
                                    self.settings.meta_collection,
                                    point_id,
                                    {"fact_embedding": projected, "fact_embedding_digest": digest},
                                )
                            except Exception:
                                pass
                if len(self._fact_vectors) > 256:
                    self._fact_vectors = {
                        k: v for k, v in self._fact_vectors.items() if k in live_cache_keys
                    }
            except Exception:
                # Embedding failure never degrades deterministic lexical fact matching.
                pass
        return out

    async def _ensure_meta(self) -> None:
        await self.qdrant.ensure_vectorless_collection(self.settings.meta_collection)

    async def list_facts(self, *, status: str | None = "active", use_cache: bool = True) -> list[dict[str, Any]]:
        now = time.monotonic()
        if (
            status == "active"
            and use_cache
            and self._active_cache is not None
            and (now - self._active_cached_at) < self._cache_ttl
        ):
            return list(self._active_cache)

        if not await self.qdrant.collection_exists(self.settings.meta_collection):
            return []

        must: list[dict[str, Any]] = [{"key": "kind", "match": {"value": LIVING_FACT_KIND}}]
        if status is not None:
            must.append({"key": "status", "match": {"value": status}})

        facts: list[dict[str, Any]] = []
        offset: str | int | None = None
        for _ in range(20):
            try:
                points, next_offset = await self.qdrant.scroll(
                    self.settings.meta_collection,
                    limit=200,
                    offset=offset,
                    filter_={"must": must},
                )
            except QdrantError:
                return []
            for point in points:
                payload = dict(point.get("payload") or {})
                if payload.get("kind") != LIVING_FACT_KIND:
                    continue
                if status is not None and payload.get("status") != status:
                    continue
                payload["_point_id"] = str(point.get("id"))
                facts.append(payload)
            if next_offset is None:
                break
            offset = next_offset

        facts.sort(
            key=lambda f: (
                -int(f.get("authority", 1)),
                str(f.get("domain", "")),
                str(f.get("fact_key", "")),
            )
        )
        if status == "active":
            self._active_cache = list(facts)
            self._active_cached_at = time.monotonic()
        return facts

    async def upsert_fact(
        self,
        *,
        fact_key: str,
        statement: str,
        domain: str | None = None,
        source: str = "user_correction",
        authority: int | None = None,
        evidence: str = "",
        entity_terms: list[str] | None = None,
        superseded_values: list[str] | None = None,
        source_memory_id: str | None = None,
        verified_at: str | None = None,
        brief_priority: int = 50,
    ) -> dict[str, Any]:
        """Autonomously create, reinforce, or supersede a living fact under the Authority Hierarchy."""
        clean_stmt = normalize_statement(statement)[:600]
        if not clean_stmt:
            return {"ok": False, "action": "rejected", "reason": "empty_statement"}
        if contains_secret(clean_stmt) or contains_secret(evidence):
            return {"ok": False, "action": "rejected", "reason": "secret_detected"}

        await self._ensure_meta()
        key = normalize_fact_key(fact_key)
        dom = normalize_domain(domain, key)
        auth = int(authority if authority is not None else AUTHORITY_BY_SOURCE.get(source, 2))
        auth = max(1, min(4, auth))
        now = verified_at or utc_now()
        stmt_hash = hashlib.sha256(clean_stmt.encode("utf-8")).hexdigest()
        point_id = active_fact_point_id(key)

        clean_entities = sorted({
            normalize_statement(item).casefold()[:64]
            for item in (entity_terms or [])
            if normalize_statement(item)
        })[:16]
        extra_superseded = [s for s in (superseded_values or []) if normalize_statement(s)]

        existing_point = await self.qdrant.get_point(self.settings.meta_collection, point_id)
        existing = dict((existing_point or {}).get("payload") or {}) if existing_point else None

        if existing and existing.get("kind") == LIVING_FACT_KIND and existing.get("status") == "active":
            old_stmt = normalize_statement(str(existing.get("statement", "")))
            old_auth = int(existing.get("authority", 1))
            old_version = int(existing.get("version", 1))
            old_superseded = list(existing.get("superseded_values") or [])
            old_entities = list(existing.get("entity_terms") or [])

            if old_stmt.casefold() == clean_stmt.casefold():
                # Synaptic reinforcement: same truth confirmed again.
                updated = {
                    **existing,
                    "domain": dom,
                    "authority": max(old_auth, auth),
                    "source": source if auth >= old_auth else existing.get("source", source),
                    "evidence": normalize_statement(evidence)[:240] or existing.get("evidence", ""),
                    "entity_terms": sorted(set(old_entities) | set(clean_entities))[:16],
                    "superseded_values": _merge_superseded_values(old_superseded, extra_superseded),
                    "confirm_count": int(existing.get("confirm_count", 1)) + 1,
                    "verified_at": now,
                    "updated_at": now,
                    "brief_priority": max(int(existing.get("brief_priority", 50)), int(brief_priority)),
                    **({"source_memory_id": source_memory_id} if source_memory_id else {}),
                }
                await self.qdrant.upsert_payload_point(self.settings.meta_collection, point_id, updated)
                self.invalidate_cache()
                return {
                    "ok": True,
                    "action": "confirmed",
                    "fact_key": key,
                    "version": old_version,
                    "authority": updated["authority"],
                    "confirm_count": updated["confirm_count"],
                }

            # Different statement: enforce strict autonomous Authority Hierarchy.
            if auth < old_auth:
                return {
                    "ok": True,
                    "action": "kept_higher_authority",
                    "fact_key": key,
                    "existing_authority": old_auth,
                    "candidate_authority": auth,
                    "existing_statement": old_stmt,
                }

            # Archive the superseded version in memorybridge_meta so full history is auditable.
            new_version = old_version + 1
            old_hash = hashlib.sha256(old_stmt.encode("utf-8")).hexdigest()
            archived_id = superseded_fact_point_id(key, old_version, old_hash)
            archived_payload = {
                **existing,
                "status": "superseded",
                "superseded_by_version": new_version,
                "superseded_by_source": source,
                "superseded_at": now,
            }
            await self.qdrant.upsert_payload_point(self.settings.meta_collection, archived_id, archived_payload)

            merged_superseded = _merge_superseded_values(old_superseded, extra_superseded)
            new_payload = {
                "kind": LIVING_FACT_KIND,
                "status": "active",
                "fact_key": key,
                "domain": dom,
                "statement": clean_stmt,
                "statement_hash": stmt_hash,
                "authority": auth,
                "source": source,
                "evidence": normalize_statement(evidence)[:240],
                "entity_terms": sorted(set(old_entities) | set(clean_entities))[:16],
                "superseded_values": merged_superseded,
                "version": new_version,
                "confirm_count": 1,
                "brief_priority": int(brief_priority),
                "created_at": existing.get("created_at", now),
                "updated_at": now,
                "verified_at": now,
                "previous_statement": old_stmt[:240],
                **({"source_memory_id": source_memory_id} if source_memory_id else {}),
            }
            await self.qdrant.upsert_payload_point(self.settings.meta_collection, point_id, new_payload)
            self.invalidate_cache()
            return {
                "ok": True,
                "action": "superseded",
                "fact_key": key,
                "version": new_version,
                "authority": auth,
                "previous_statement": old_stmt,
            }

        payload = {
            "kind": LIVING_FACT_KIND,
            "status": "active",
            "fact_key": key,
            "domain": dom,
            "statement": clean_stmt,
            "statement_hash": stmt_hash,
            "authority": auth,
            "source": source,
            "evidence": normalize_statement(evidence)[:240],
            "entity_terms": clean_entities,
            "superseded_values": _merge_superseded_values([], extra_superseded),
            "version": 1,
            "confirm_count": 1,
            "brief_priority": int(brief_priority),
            "created_at": now,
            "updated_at": now,
            "verified_at": now,
            **({"source_memory_id": source_memory_id} if source_memory_id else {}),
        }
        await self.qdrant.upsert_payload_point(self.settings.meta_collection, point_id, payload)
        self.invalidate_cache()
        return {
            "ok": True,
            "action": "created",
            "fact_key": key,
            "version": 1,
            "authority": auth,
        }

    async def retire_fact(
        self,
        fact_key: str,
        *,
        reason: str = "curated_cleanup",
        replaced_by: str | None = None,
    ) -> dict[str, Any]:
        """Archive an active fact as superseded and remove its active slot (auditable cleanup)."""
        key = normalize_fact_key(fact_key)
        point_id = active_fact_point_id(key)
        existing_point = await self.qdrant.get_point(self.settings.meta_collection, point_id)
        existing = dict((existing_point or {}).get("payload") or {}) if existing_point else None
        if not existing or existing.get("kind") != LIVING_FACT_KIND or existing.get("status") != "active":
            return {"ok": False, "action": "not_found", "fact_key": key}
        now = utc_now()
        old_stmt = normalize_statement(str(existing.get("statement", "")))
        old_ver = int(existing.get("version", 1))
        old_hash = hashlib.sha256(old_stmt.encode("utf-8")).hexdigest()
        archived_id = superseded_fact_point_id(key, old_ver, old_hash)
        archived_payload = {
            **existing,
            "status": "superseded",
            "superseded_by_source": reason,
            "superseded_at": now,
            **({"replaced_by_fact_key": normalize_fact_key(replaced_by)} if replaced_by else {}),
        }
        await self.qdrant.upsert_payload_point(self.settings.meta_collection, archived_id, archived_payload)
        await self.qdrant.delete_point(self.settings.meta_collection, point_id)
        self.invalidate_cache()
        return {"ok": True, "action": "retired", "fact_key": key, "archived_id": archived_id}

    async def render_and_store_brief(
        self,
        *,
        max_compact_bytes: int = 3600,
        max_full_bytes: int = 12288,
        live_facts_path: Path | None = None,
        agents_md_path: Path | None = None,
        extra_agents_md_paths: Sequence[Path] | None = None,
    ) -> dict[str, Any]:
        """Render the Living Truth Brief from active facts and persist to Qdrant (+ optional local files)."""
        await self._ensure_meta()
        active = await self.list_facts(status="active", use_cache=False)
        now = utc_now()

        def build_markdown(byte_budget: int, compact: bool) -> str:
            header = (
                "## MemoryBridge Living Truth (auto-maintained, do not hand-edit)\n"
                f"_Updated: {now[:16]}Z · Active facts: {len(active)} · Authoritative over older README/logs._\n"
                if compact
                else f"# MemoryBridge Living Truth Brief\n\nUpdated: `{now}` | Active facts: `{len(active)}`\n"
            )
            by_domain: dict[str, list[dict[str, Any]]] = {d: [] for d in VALID_DOMAINS}
            for fact in active:
                by_domain.setdefault(normalize_domain(fact.get("domain"), fact.get("fact_key", "")), []).append(fact)
            for dom in VALID_DOMAINS:
                by_domain[dom].sort(
                    key=lambda f: (
                        -int(f.get("authority", 1)),
                        -int(f.get("brief_priority", 50)),
                        -int(f.get("confirm_count", 1)),
                        str(f.get("fact_key", "")),
                    )
                )

            def format_bullet(fact: dict[str, Any]) -> str:
                stmt = normalize_statement(str(fact.get("statement", "")))
                if compact:
                    dom_key = normalize_domain(fact.get("domain"), fact.get("fact_key", ""))
                    limit = 320 if (int(fact.get("authority", 1)) >= 4 and dom_key == "preference") else 180
                    if len(stmt) > limit:
                        cut = stmt[: limit - 1]
                        if " " in cut and cut.rfind(" ") >= limit // 2:
                            cut = cut[: cut.rfind(" ")]
                        stmt = cut.rstrip(" ,;:") + "…"
                tag = f"[{fact.get('source', 'fact')}]" if not compact else ""
                return f"- `{fact.get('fact_key')}`: {stmt}" + (f" {tag}" if tag else "") + "\n"

            selected_by_dom: dict[str, list[str]] = {d: [] for d in VALID_DOMAINS}

            def render_selected() -> str:
                parts = [header]
                for dom in VALID_DOMAINS:
                    bullets = selected_by_dom[dom]
                    if not bullets:
                        continue
                    parts.append(f"\n**{DOMAIN_LABELS[dom]}**\n" if compact else f"\n### {DOMAIN_LABELS[dom]}\n")
                    parts.extend(bullets)
                return "".join(parts).strip()

            def try_add(dom: str, fact: dict[str, Any]) -> bool:
                bullet = format_bullet(fact)
                selected_by_dom[dom].append(bullet)
                if len(render_selected().encode("utf-8")) > byte_budget:
                    selected_by_dom[dom].pop()
                    return False
                return True

            # Round-robin across all populated domains for both compact and full briefs so
            # infra/project volume can never starve business, rule, or preference truths.
            max_len = max((len(v) for v in by_domain.values()), default=0)
            for rank in range(max_len):
                added_any = False
                for dom in VALID_DOMAINS:
                    items = by_domain[dom]
                    if rank < len(items):
                        if try_add(dom, items[rank]):
                            added_any = True
                if not added_any:
                    break
            return render_selected()

        full_brief = build_markdown(max_full_bytes, compact=False)
        compact_brief = build_markdown(max_compact_bytes, compact=True)
        brief_payload = {
            "kind": LIVING_BRIEF_KIND,
            "content": full_brief,
            "compact_content": compact_brief,
            "active_facts": len(active),
            "updated_at": now,
            "bytes": len(full_brief.encode("utf-8")),
            "compact_bytes": len(compact_brief.encode("utf-8")),
        }
        await self.qdrant.upsert_payload_point(self.settings.meta_collection, LIVING_BRIEF_POINT_ID, brief_payload)

        file_report: dict[str, Any] = {}
        if live_facts_path is not None or agents_md_path is not None or extra_agents_md_paths:
            file_report = sync_local_brief_files(
                full_brief=full_brief,
                compact_brief=compact_brief,
                live_facts_path=live_facts_path,
                agents_md_path=agents_md_path,
                extra_agents_md_paths=extra_agents_md_paths,
            )

        return {
            "ok": True,
            "active_facts": len(active),
            "bytes": brief_payload["bytes"],
            "compact_bytes": brief_payload["compact_bytes"],
            "updated_at": now,
            **file_report,
        }

    async def get_brief(self) -> dict[str, Any] | None:
        if not await self.qdrant.collection_exists(self.settings.meta_collection):
            return None
        point = await self.qdrant.get_point(self.settings.meta_collection, LIVING_BRIEF_POINT_ID)
        if not point:
            return None
        payload = dict(point.get("payload") or {})
        return {
            "id": "living-brief",
            "collection": LIVING_TRUTH_COLLECTION_LABEL,
            "content": str(payload.get("content", "")),
            "payload": payload,
        }

    async def status_summary(self) -> dict[str, Any]:
        active = await self.list_facts(status="active", use_cache=True)
        superseded = await self.list_facts(status="superseded", use_cache=False)
        brief = await self.get_brief()
        last_grounding = max(
            (str(f.get("verified_at", "")) for f in active if f.get("source") == "local_observation"),
            default=None,
        )
        consolidation_times = [
            str(f.get("verified_at", "")).strip()
            for f in active
            if f.get("source") == "nightly_consolidation" and str(f.get("verified_at", "")).strip()
        ]
        try:
            if await self.qdrant.collection_exists(self.settings.meta_collection):
                cursor_pt = await self.qdrant.get_point(
                    self.settings.meta_collection,
                    CONSOLIDATION_CURSOR_POINT_ID,
                )
                cursor_updated = str(((cursor_pt or {}).get("payload") or {}).get("updated_at") or "").strip()
                if cursor_updated:
                    consolidation_times.append(cursor_updated)
        except QdrantError:
            pass
        last_consolidation = max(
            consolidation_times,
            key=lambda ts: (_parse_iso(ts) or -1.0, ts),
            default=None,
        )
        return {
            "enabled": True,
            "active_facts": len(active),
            "superseded_facts": len(superseded),
            "last_grounding_at": last_grounding,
            "last_consolidation_at": last_consolidation,
            "brief_present": brief is not None,
            "brief_bytes": int((brief or {}).get("payload", {}).get("bytes", 0)),
        }

    async def match_query_hits(
        self,
        query: str,
        *,
        max_hits: int = 4,
        query_vector: list[float] | None = None,
    ) -> tuple[list[SearchHit], list[dict[str, Any]]]:
        """Match active living facts against a search query using lexical + zero-token local vector similarity."""
        active = await self.list_facts(status="active", use_cache=True)
        if not active or not query.strip():
            return [], active

        q_folded = query.strip().casefold()
        q_tokens = _extract_tokens(query)
        wants_brief = any(hint in q_folded for hint in _BRIEF_QUERY_HINTS)

        qvec = list(query_vector) if query_vector else None
        if qvec is None and self.embedder is not None:
            try:
                raw_qvec = await self.embedder.embed(query)
                dim = self.settings.effective_search_index_dim or len(raw_qvec)
                qvec = project_vector(raw_qvec, dim) if len(raw_qvec) > dim else list(raw_qvec)
            except Exception:
                qvec = None

        fact_vectors = (
            await self._ensure_fact_vectors(active, target_dim=len(qvec))
            if qvec
            else {}
        )

        scored: list[tuple[float, float, bool, dict[str, Any]]] = []
        for fact in active:
            key = str(fact.get("fact_key", ""))
            stmt = str(fact.get("statement", ""))
            domain = str(fact.get("domain", ""))
            entities = [str(e) for e in (fact.get("entity_terms") or [])]
            superseded_vals = [str(s) for s in (fact.get("superseded_values") or [])]

            hay_tokens = _extract_tokens(" ".join([key, domain, stmt, *entities, *superseded_vals]))
            overlap = q_tokens.intersection(hay_tokens)
            entity_overlap = q_tokens.intersection(_extract_tokens(" ".join([key, *entities])))
            exact_key = key.casefold() in q_folded
            exact_entity = any(e and len(e) >= 2 and e.casefold() in q_folded for e in entities)
            superseded_hit = any(s and len(s) >= 2 and s.casefold() in q_folded for s in superseded_vals)

            lex_score = 0.0
            if exact_key:
                lex_score += 4.0
            if exact_entity:
                lex_score += 2.2
            if entity_overlap:
                lex_score += min(2.0, 0.75 * len(entity_overlap))
            if overlap:
                lex_score += min(2.0, 0.35 * len(overlap))
            if superseded_hit and (exact_entity or entity_overlap or len(overlap) >= 2):
                lex_score += 1.8

            vec_sim = 0.0
            fvec = fact_vectors.get(key)
            if qvec and fvec:
                vec_sim = _cosine_similarity(qvec, fvec)
            vec_score = (vec_sim - 0.45) * 6.0 if vec_sim >= 0.52 else 0.0

            total_score = lex_score + vec_score
            if lex_score >= 1.1 or vec_sim >= 0.56 or total_score >= 1.25:
                total_score += 0.15 * int(fact.get("authority", 1))
                is_exact = bool(exact_key or exact_entity or lex_score >= 1.1)
                scored.append((total_score, vec_sim, is_exact, fact))

        scored.sort(key=lambda item: (-item[0], -item[1], -int(item[3].get("authority", 1)), str(item[3].get("fact_key", ""))))

        hits: list[SearchHit] = []
        if wants_brief:
            brief = await self.get_brief()
            if brief and brief.get("content"):
                hits.append(
                    SearchHit(
                        id="living-brief",
                        content=brief["content"],
                        score=1.0,
                        collection=LIVING_TRUTH_COLLECTION_LABEL,
                        payload={
                            "truth_status": "active",
                            "kind": LIVING_BRIEF_KIND,
                            "active_facts": brief["payload"].get("active_facts", len(active)),
                            "updated_at": brief["payload"].get("updated_at"),
                        },
                        source_collection=self.settings.meta_collection,
                        source_id=LIVING_BRIEF_POINT_ID,
                        created_at=brief["payload"].get("updated_at"),
                        match_type="text_exact",
                    )
                )

        for raw_score, vec_sim, is_exact, fact in scored[: max(0, max_hits - len(hits))]:
            norm_score = round(min(0.999, 0.85 + min(raw_score, 6.0) / 40.0), 4)
            key = str(fact.get("fact_key", ""))
            stmt = str(fact.get("statement", ""))
            superseded_vals = list(fact.get("superseded_values") or [])
            content = f"[Living Truth · {key}] {stmt}"
            if superseded_vals:
                content += f" (supersedes: {', '.join(superseded_vals[:4])})"
            hits.append(
                SearchHit(
                    id=f"fact:{key}",
                    content=content,
                    score=norm_score,
                    collection=LIVING_TRUTH_COLLECTION_LABEL,
                    payload={
                        "truth_status": "active",
                        "fact_key": key,
                        "domain": fact.get("domain"),
                        "authority": fact.get("authority"),
                        "source": fact.get("source"),
                        "version": fact.get("version"),
                        "confirm_count": fact.get("confirm_count"),
                        "verified_at": fact.get("verified_at"),
                        "evidence": fact.get("evidence"),
                        "superseded_values": superseded_vals,
                        **({"semantic_score": round(vec_sim, 4)} if vec_sim > 0.0 else {}),
                    },
                    source_collection=self.settings.meta_collection,
                    source_id=str(fact.get("_point_id") or active_fact_point_id(key)),
                    created_at=fact.get("verified_at") or fact.get("updated_at"),
                    match_type="text_exact" if is_exact else "vector",
                )
            )
        return hits, active


def rerank_episodic_hits(
    episodic_hits: list[SearchHit],
    active_facts: list[dict[str, Any]],
    *,
    now_ts: float | None = None,
) -> list[SearchHit]:
    """Apply gentle recency tie-breaking and mark/demote episodic hits superseded by active living facts."""
    if not episodic_hits:
        return episodic_hits

    now = now_ts if now_ts is not None else time.time()
    enriched: list[tuple[int, float, int, SearchHit]] = []

    for idx, hit in enumerate(episodic_hits):
        hit_ts = _parse_iso(hit.created_at or (hit.payload or {}).get("created_at"))
        folded = hit.content.casefold()
        stale_reasons: list[str] = []

        for fact in active_facts:
            superseded_vals = [str(s).strip() for s in (fact.get("superseded_values") or []) if len(str(s).strip()) >= 2]
            if not superseded_vals:
                continue
            fact_ts = _parse_iso(fact.get("verified_at") or fact.get("updated_at"))
            if hit_ts is not None and fact_ts is not None and hit_ts >= fact_ts:
                continue
            entities = [str(e).strip().casefold() for e in (fact.get("entity_terms") or []) if len(str(e).strip()) >= 2]
            if entities and not any(ent in folded for ent in entities):
                continue
            matched_old = [val for val in superseded_vals if val.casefold() in folded]
            if matched_old:
                stmt_low = str(fact.get("statement", "")).casefold()
                # If the historical hit already states the new truth verbatim, don't flag as stale.
                if stmt_low and stmt_low[:48] in folded:
                    continue
                stale_reasons.append(f"{fact.get('fact_key')} (superseded: {', '.join(matched_old[:2])})")

        updated_hit = hit
        stale_bucket = 0
        if stale_reasons:
            stale_bucket = 1
            new_payload = dict(hit.payload or {})
            new_payload["stale_warning"] = (
                "Historical record may reflect superseded state; verify against active Living Truth."
            )
            new_payload["superseded_by_facts"] = stale_reasons[:3]
            updated_hit = hit.model_copy(update={"payload": new_payload})

        # Gentle recency boost: at most +0.035 for very recent memories, decaying smoothly over 180 days.
        # Preserves strong semantic ranking while letting fresher facts win near-ties.
        recency_bonus = 0.0
        if hit_ts is not None:
            age_days = max(0.0, (now - hit_ts) / 86400.0)
            recency_bonus = 0.035 * math.exp(-age_days / 90.0)

        effective_score = float(hit.score) + recency_bonus
        enriched.append((stale_bucket, -effective_score, idx, updated_hit))

    enriched.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in enriched]
