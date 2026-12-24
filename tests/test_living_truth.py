from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from memorybridge.config import Settings
from memorybridge.consolidation import (
    has_durable_change_signal,
    parse_extracted_facts,
    run_consolidation,
    verify_evidence_grounded,
)
from memorybridge.daily_summary import collect_dots_messages
from memorybridge.living_truth import (
    BEGIN_MARKER,
    END_MARKER,
    LIVING_TRUTH_COLLECTION_LABEL,
    LivingTruthStore,
    rerank_episodic_hits,
    sync_local_brief_files,
)
from memorybridge.models import MemoryPut, SearchHit
from memorybridge.service import MemoryService


class FakeQdrant:
    def __init__(self) -> None:
        self.collections: dict[str, dict[str, dict[str, Any]]] = {}

    async def close(self) -> None:
        return None

    async def collection_exists(self, name: str) -> bool:
        return name in self.collections

    async def list_collections(self) -> list[str]:
        return list(self.collections)

    async def ensure_vectorless_collection(self, name: str) -> None:
        self.collections.setdefault(name, {})

    async def ensure_integer_index(self, name: str, field: str) -> None:
        self.collections.setdefault(name, {})

    async def get_point(self, collection: str, point_id: str | int) -> dict[str, Any] | None:
        return self.collections.get(collection, {}).get(str(point_id))

    async def get_points(self, collection: str, ids: list[str | int]) -> list[dict[str, Any]]:
        bucket = self.collections.get(collection, {})
        return [bucket[str(pid)] for pid in ids if str(pid) in bucket]

    async def upsert_payload_point(self, collection: str, point_id: str | int, payload: dict[str, Any]) -> None:
        self.collections.setdefault(collection, {})[str(point_id)] = {
            "id": str(point_id),
            "payload": dict(payload),
        }

    async def set_payload(self, collection: str, point_id: str | int, payload: dict[str, Any]) -> None:
        row = self.collections.setdefault(collection, {}).get(str(point_id))
        if row is not None:
            row["payload"].update(payload)

    async def delete_point(self, collection: str, point_id: str | int) -> None:
        self.collections.get(collection, {}).pop(str(point_id), None)

    async def count(self, collection: str, filter_: dict[str, Any] | None = None) -> int:
        pts, _ = await self.scroll(collection, limit=10000, filter_=filter_)
        return len(pts)

    @staticmethod
    def _matches(payload: dict[str, Any], filter_: dict[str, Any] | None) -> bool:
        if not filter_:
            return True
        for cond in filter_.get("must", []):
            key = cond.get("key")
            val = payload.get(key)
            if "match" in cond:
                m = cond["match"]
                if "value" in m and val != m["value"]:
                    return False
                if "any" in m and val not in m["any"]:
                    return False
            if "range" in cond:
                r = cond["range"]
                if val is None:
                    return False
                if "gt" in r and not (val > r["gt"]):
                    return False
        for cond in filter_.get("must_not", []):
            key = cond.get("key")
            val = payload.get(key)
            if "match" in cond and "value" in cond["match"] and val == cond["match"]["value"]:
                return False
        return True

    async def scroll(
        self,
        collection: str,
        *,
        limit: int = 100,
        offset: str | int | None = None,
        filter_: dict[str, Any] | None = None,
        order_by: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], str | int | None]:
        rows = [
            pt for pt in self.collections.get(collection, {}).values()
            if self._matches(pt.get("payload") or {}, filter_)
        ]
        if order_by:
            key = order_by["key"]
            rev = order_by.get("direction") == "desc"
            rows.sort(key=lambda pt: (pt.get("payload") or {}).get(key, 0), reverse=rev)
        return rows[:limit], None


@pytest.mark.asyncio
async def test_living_truth_authority_hierarchy_supersession_and_local_brief(tmp_path: Path):
    settings = Settings(qdrant_url="http://127.0.0.1:6333", archive_dir=tmp_path / "archive")
    qdrant = FakeQdrant()
    store = LivingTruthStore(settings, qdrant)

    # 1. Consolidation fact created at authority=2
    r1 = await store.upsert_fact(
        fact_key="infra.service.device-bridge.host",
        statement="Device-Bridge controller runs on RelayHost.",
        domain="infra",
        source="nightly_consolidation",
        entity_terms=["device-bridge"],
    )
    assert r1["action"] == "created"
    assert r1["authority"] == 2

    # 2. Reality probe (authority=4) autonomously supersedes consolidation fact and archives v1
    r2 = await store.upsert_fact(
        fact_key="infra.service.device-bridge.host",
        statement="Device-Bridge controller runs on East Region (example-host).",
        domain="infra",
        source="local_observation",
        entity_terms=["device-bridge", "region-east"],
        superseded_values=["RelayHost"],
    )
    assert r2["action"] == "superseded"
    assert r2["version"] == 2
    assert r2["authority"] == 4

    # 3. Stale consolidation (authority=2) CANNOT overwrite higher-authority local_observation (authority=4)
    r3 = await store.upsert_fact(
        fact_key="infra.service.device-bridge.host",
        statement="Device-Bridge is still hosted on RelayHost.",
        domain="infra",
        source="nightly_consolidation",
    )
    assert r3["action"] == "kept_higher_authority"

    # 4. Same truth re-confirmed bumps confirm_count cleanly without churning versions
    r4 = await store.upsert_fact(
        fact_key="infra.service.device-bridge.host",
        statement="Device-Bridge controller runs on East Region (example-host).",
        domain="infra",
        source="local_observation",
    )
    assert r4["action"] == "confirmed"
    assert r4["confirm_count"] == 2

    # 5. Secrets are strictly rejected
    r_sec = await store.upsert_fact(
        fact_key="rule.secret.bad",
        statement="api_key=" + "f" * 24,
        source="user_correction",
    )
    assert r_sec["ok"] is False
    assert r_sec["reason"] == "secret_detected"

    active = await store.list_facts(status="active", use_cache=False)
    superseded = await store.list_facts(status="superseded", use_cache=False)
    assert len(active) == 1
    assert len(superseded) == 1
    assert superseded[0]["superseded_by_version"] == 2

    # 6. Local brief sync preserves user hand-written AGENTS.md rules byte-for-byte
    live_path = tmp_path / "LIVE_FACTS.md"
    agents_path = tmp_path / "AGENTS.md"
    original_rules = "## Hand-written User Rules\n\nKeep me untouched.\n"
    agents_path.write_text(original_rules, encoding="utf-8")

    brief_res = await store.render_and_store_brief(live_facts_path=live_path, agents_md_path=agents_path)
    assert brief_res["ok"] is True
    assert brief_res["live_facts_written"] is True
    assert brief_res["agents_md_updated"] is True
    assert brief_res["compact_bytes"] <= 1550
    updated_agents = agents_path.read_text(encoding="utf-8")
    assert updated_agents.startswith(original_rules.rstrip())
    assert BEGIN_MARKER in updated_agents and END_MARKER in updated_agents
    assert "East Region" in updated_agents

    # Re-syncing idempotently keeps single marker block and preserves manual rules
    sync_local_brief_files(
        full_brief="updated full",
        compact_brief="updated compact",
        live_facts_path=live_path,
        agents_md_path=agents_path,
    )
    second_agents = agents_path.read_text(encoding="utf-8")
    assert second_agents.count(BEGIN_MARKER) == 1
    assert second_agents.startswith(original_rules.rstrip())
    assert "updated compact" in second_agents


@pytest.mark.asyncio
async def test_service_put_correction_search_promotion_and_stale_demotion(tmp_path: Path):
    settings = Settings(
        qdrant_url="http://127.0.0.1:6333",
        embed_base_url="",
        search_v2_enabled=False,
        archive_dir=tmp_path / "archive",
    )
    service = MemoryService(settings)
    service.qdrant = FakeQdrant()
    service.search_index.qdrant = service.qdrant
    service.living_truth = LivingTruthStore(settings, service.qdrant)

    # Historical episodic memory claiming Device-Bridge is on RelayHost
    await service.put(
        MemoryPut(
            content="2026-10-25: Deployed Device-Bridge controller on RelayHost host.",
            source_agent="codex",
            created_at="2026-10-25T10:00:00Z",
        )
    )
    # Real-time user correction via standard memory_put metadata -> auto-evolves Living Truth
    corr = await service.put(
        MemoryPut(
            content="Device-Bridge controller actually runs on East Region (example-host), not RelayHost.",
            source_agent="antigravity",
            project="Device-Bridge",
            metadata={
                "kind": "fact_update",
                "fact_key": "infra.service.device-bridge.host",
                "domain": "infra",
                "entity_terms": ["device-bridge", "Device-Bridge"],
                "supersedes_value": "RelayHost",
            },
            created_at="2026-12-05T02:00:00Z",
        )
    )
    assert corr["stored"] is True
    assert corr["living_truth"]["action"] == "created"
    assert corr["living_truth"]["authority"] == 3

    # Virtual memory_get("living-brief") works over standard MCP contract
    brief = await service.get("living-brief")
    assert brief is not None
    assert "East Region" in brief["content"]

    # memory_search promotes active Living Truth above old RelayHost log and marks old RelayHost hit stale
    res = await service.search("Device-Bridge 中继控制端", limit=6)
    assert res.hits[0].collection == LIVING_TRUTH_COLLECTION_LABEL
    assert res.hits[0].payload["truth_status"] == "active"
    old_relay = next(h for h in res.hits if "2026-10-25" in h.content)
    assert "stale_warning" in old_relay.payload
    assert any("infra.service.device-bridge.host" in s for s in old_relay.payload["superseded_by_facts"])

    status = await service.status()
    assert status["living_truth"]["active_facts"] == 1
    assert status["living_truth"]["brief_present"] is True


def test_rerank_episodic_recency_and_stale_demotion():
    active = [
        {
            "fact_key": "rule.backup.mode",
            "statement": "Demo Archive now uses a second disk. Local copies expire in 14 days.",
            "entity_terms": ["demo archive", "archive"],
            "superseded_values": ["90天自动过期"],
            "verified_at": "2026-12-01T00:00:00Z",
        }
    ]
    old_stale = SearchHit(
        id="old",
        content="Demo Archive 测试文件 90天自动过期。",
        score=0.72,
        collection="memorybridge_search",
        created_at="2026-11-05T00:00:00Z",
    )
    fresh = SearchHit(
        id="fresh",
        content="Demo Archive now uses a second disk.",
        score=0.69,
        collection="memorybridge_search",
        created_at="2026-12-04T00:00:00Z",
    )
    ranked = rerank_episodic_hits([old_stale, fresh], active, now_ts=1796400000.0)
    assert ranked[0].id == "fresh"
    assert ranked[1].id == "old"
    assert "stale_warning" in ranked[1].payload


@pytest.mark.asyncio
async def test_consolidation_evidence_grounding_and_autonomous_resolution(tmp_path: Path, monkeypatch):
    assert has_durable_change_signal("用户确认 Device-Bridge 已迁移到东区机房，不再使用 RelayHost。")
    assert not has_durable_change_signal("ok 好的")
    assert verify_evidence_grounded("Device-Bridge 已经迁移到东区机房运行", "已经迁移到东区机房运行")
    assert not verify_evidence_grounded("Device-Bridge 已经迁移到东区机房运行", "完全编造的无关句子")
    assert len(parse_extracted_facts("<think>hmm</think>```json\n[{\"statement\":\"x\"}]\n```")) == 1
    partial = '[{"statement":"ok","confidence":0.9},{"statement":"bad","confidence":0-1}]'
    assert len(parse_extracted_facts(partial)) == 1

    settings = Settings(qdrant_url="http://127.0.0.1:6333", embed_base_url="", archive_dir=tmp_path / "archive")
    fake_q = FakeQdrant()
    monkeypatch.setattr("memorybridge.consolidation.QdrantHTTP", lambda *a, **kw: fake_q)

    # Seed one high-authority reality fact that consolidation must NOT overwrite,
    # and one raw record with two extracted claims (one valid grounded, one fabricated hallucination).
    store = LivingTruthStore(settings, fake_q)
    await store.upsert_fact(
        fact_key="infra.service.device-bridge.host",
        statement="Device-Bridge runs on East Region.",
        domain="infra",
        source="local_observation",
        authority=4,
    )
    await fake_q.upsert_payload_point(
        settings.write_collection,
        "raw-1",
        {
            "seq": 100,
            "content": "2026-12-04 决议：OpenAI Dots 已将全量主动提醒规则写入自定义指令，所有主动提醒统一同步到 Codex Web。",
            "created_at": "2026-12-04T13:00:00Z",
        },
    )

    llm_reply = json.dumps([
        {
            "domain": "project",
            "fact_key": "project.dots.proactive_sync",
            "statement": "The demo client sends its weekly digest to the project inbox.",
            "entity_terms": ["dots", "codex web"],
            "supersedes_hint": "",
            "evidence_quote": "所有主动提醒统一同步到 Codex Web",
            "confidence": 0.92,
        },
        {
            "domain": "project",
            "fact_key": "project.hallucinated.item",
            "statement": "Hallucinated claim that should be rejected.",
            "entity_terms": ["fake"],
            "supersedes_hint": "",
            "evidence_quote": "这段原文里根本不存在的句子",
            "confidence": 0.95,
        },
        {
            "domain": "infra",
            "fact_key": "infra.service.device-bridge.host",
            "statement": "Device-Bridge is on RelayHost.",
            "entity_terms": ["device-bridge"],
            "supersedes_hint": "",
            "evidence_quote": "所有主动提醒统一同步到 Codex Web",
            "confidence": 0.90,
        },
    ], ensure_ascii=False)

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": llm_reply}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        out = await run_consolidation(
            settings,
            base_url="http://127.0.0.1:8199/v1",
            model="qwen3:4b-instruct",
            sync_local_files=False,
            http_client=client,
        )

    assert out["accepted"] == 1
    assert out["rejected_ungrounded"] == 1
    assert out["kept_higher_authority"] == 1
    facts = {f["fact_key"]: f for f in await store.list_facts(status="active", use_cache=False)}
    assert "project.dots.proactive_sync" in facts
    assert "project.hallucinated.item" not in facts
    assert "East Region" in facts["infra.service.device-bridge.host"]["statement"]


def test_collect_dots_messages_reads_and_redacts(tmp_path: Path):
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps({
            "messages": [
                {
                    "id": "m1",
                    "thread_id": "main",
                    "role": "user",
                    "content": "请检查 api_key=sk-secretvalue1234567890",
                    "created_at": "2026-12-04T05:00:00Z",
                },
                {
                    "id": "m2",
                    "thread_id": "main",
                    "role": "assistant",
                    "proactive": True,
                    "source": "PingPong",
                    "content": "PingPong 提现提醒",
                    "created_at": "2026-12-04T05:10:00Z",
                },
                {
                    "id": "m3",
                    "thread_id": "main",
                    "role": "assistant",
                    "streaming": True,
                    "content": "draft...",
                    "created_at": "2026-12-04T05:12:00Z",
                },
            ]
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    zone = ZoneInfo("Asia/Shanghai")
    msgs = collect_dots_messages((state_file,), date(2026, 12, 4), zone)
    assert len(msgs) == 2
    assert msgs[0].source_agent == "dots"
    assert msgs[0].session_id == "dots:main"
    assert "sk-secretvalue1234567890" not in msgs[0].content
    assert msgs[1].content.startswith("[主动提醒:PingPong] ")


@pytest.mark.asyncio
async def test_living_truth_vector_semantic_matching_without_keyword_overlap(tmp_path: Path):
    class FakeEmbedder:
        def __init__(self) -> None:
            self.calls = 0

        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            self.calls += 1
            out = []
            for t in texts:
                low = t.casefold()
                if "device-bridge" in low or "电脑" in low:
                    out.append([0.95, 0.05, 0.0])
                else:
                    out.append([0.05, 0.95, 0.0])
            return out

        async def embed(self, text: str) -> list[float]:
            return (await self.embed_many([text]))[0]

    settings = Settings(qdrant_url="http://127.0.0.1:6333", archive_dir=tmp_path / "archive")
    qdrant = FakeQdrant()
    embedder = FakeEmbedder()
    store = LivingTruthStore(settings, qdrant, embedder=embedder)

    await store.upsert_fact(
        fact_key="infra.service.device-bridge.host",
        statement="Device-Bridge controller runs on East Region (example-host).",
        domain="infra",
        source="local_observation",
        entity_terms=["device-bridge"],
    )
    await store.upsert_fact(
        fact_key="infra.local_llm.ollama",
        statement="Local Ollama serves qwen3 models.",
        domain="infra",
        source="local_observation",
        entity_terms=["ollama"],
    )

    # Zero lexical overlap with "Device-Bridge" / "RegionEast" / "example-host", but semantically aligned vector!
    hits1, _ = await store.match_query_hits("管家里电脑的那个服务现在放哪儿了", query_vector=[0.96, 0.04, 0.0])
    assert len(hits1) == 1
    assert hits1[0].id == "fact:infra.service.device-bridge.host"
    assert hits1[0].match_type == "vector"
    assert hits1[0].payload["semantic_score"] > 0.9
    assert embedder.calls == 1

    # Second query reuses cached fact vectors with 0 additional embed calls
    hits2, _ = await store.match_query_hits("控制远端桌面用哪个机房", query_vector=[0.94, 0.06, 0.0])
    assert hits2[0].id == "fact:infra.service.device-bridge.host"
    assert embedder.calls == 1


@pytest.mark.asyncio
async def test_worker_cycle_skips_full_scan_when_idle_and_indexes_incrementally(tmp_path: Path):
    from memorybridge.worker import WorkerState, run_worker_cycle

    class FakeWorkerService:
        def __init__(self) -> None:
            self.head = 100
            self.raw_count = 2000
            self.pending = 0
            self.index_calls: list[dict[str, Any]] = []
            self.retry_calls = 0

        async def _head_seq(self) -> int:
            return self.head

        async def raw_record_count(self) -> int:
            return self.raw_count

        async def pending_unindexed_count(self) -> int:
            return self.pending

        async def index_pending(self, *, limit: int = 50, only_unindexed: bool = False) -> dict[str, int]:
            self.index_calls.append({"limit": limit, "only_unindexed": only_unindexed})
            done = self.pending
            self.pending = 0
            return {"indexed": done, "failed": 0, "skipped": 0, "search_indexed": done, "search_failed": 0}

        async def retry_search_index_failures(self, *, limit: int = 16) -> dict[str, int]:
            self.retry_calls += 1
            return {"retried": 0, "failed": 0, "deferred": 0}

    settings = Settings(worker_reconcile_interval=1800, archive_dir=tmp_path / "archive")
    svc = FakeWorkerService()
    state = WorkerState()

    # 1. Startup tick runs initial full_reconcile
    c1 = await run_worker_cycle(svc, settings, state, now=1000.0)
    assert c1["mode"] == "full_reconcile"
    assert len(svc.index_calls) == 1
    assert svc.index_calls[-1]["only_unindexed"] is False
    assert svc.retry_calls == 1

    # 2. Next 5s tick with zero pending -> completely idle (0 index calls, 0 retry calls!)
    c2 = await run_worker_cycle(svc, settings, state, now=1005.0)
    assert c2["mode"] == "idle"
    assert len(svc.index_calls) == 1
    assert svc.retry_calls == 1

    # 3. New memory arrives -> immediate incremental indexing (only_unindexed=True)
    svc.head = 101
    svc.raw_count = 2001
    svc.pending = 2
    c3 = await run_worker_cycle(svc, settings, state, now=1010.0)
    assert c3["mode"] == "incremental"
    assert svc.index_calls[-1]["only_unindexed"] is True
    assert c3["indexed"]["indexed"] == 2

    # 4. After 30 minutes (1800s) -> periodic full_reconcile triggers again
    c4 = await run_worker_cycle(svc, settings, state, now=2801.0)
    assert c4["mode"] == "full_reconcile"
    assert svc.index_calls[-1]["only_unindexed"] is False


@pytest.mark.asyncio
async def test_retire_fact_domain_balanced_brief_and_nonblocking_vector_warmup(tmp_path: Path):
    settings = Settings(qdrant_url="http://127.0.0.1:6333", archive_dir=tmp_path / "archive")
    qdrant = FakeQdrant()

    class CountingEmbedder:
        def __init__(self) -> None:
            self.calls = 0

        async def embed_many(self, texts: list[str], *, timeout: float | None = None) -> list[list[float]]:
            self.calls += 1
            return [[1.0, 0.0, 0.0] for _ in texts]

        async def embed(self, text: str) -> list[float]:
            self.calls += 1
            return [1.0, 0.0, 0.0]

    embedder = CountingEmbedder()
    store = LivingTruthStore(settings, qdrant, embedder=embedder)

    # Create 6 facts across all 5 domains (> allow_blocking_max=4)
    for key, dom, stmt in [
        ("infra.a", "infra", "Primary host is East Region."),
        ("infra.b", "infra", "ExampleShop runs on linux-workstation-example01."),
        ("project.a", "project", "ProxyDemo upgrades Windows X before Linux."),
        ("business.a", "business", "ExampleShop reviews its budget once a week."),
        ("rule.a", "rule", "GitHub Actions CI is disabled on all active repositories."),
        ("preference.a", "preference", "Owner prefers concise objective Chinese answers."),
    ]:
        await store.upsert_fact(fact_key=key, statement=stmt, domain=dom, source="curated_truth")

    # Retire one noisy fact and verify archival
    retired = await store.retire_fact("infra.a", reason="test_cleanup")
    assert retired["ok"] is True
    assert retired["action"] == "retired"
    assert len(await store.list_facts(status="active", use_cache=False)) == 5
    assert len(await store.list_facts(status="superseded", use_cache=False)) == 1

    # Domain-balanced compact brief includes all 5 domains even under tight byte budget
    from memorybridge.living_truth import LIVING_BRIEF_POINT_ID

    brief = await store.render_and_store_brief(max_compact_bytes=1200)
    assert brief["ok"] is True
    brief_point = await qdrant.get_point(settings.meta_collection, LIVING_BRIEF_POINT_ID)
    compact_md = brief_point["payload"]["compact_content"]
    for label in ("Infrastructure", "Projects", "Business", "Rules", "Preferences"):
        assert label in compact_md

    # Cold search with >4 uncached facts must NOT block synchronously; warm_fact_vectors persists embeddings.
    active = await store.list_facts(status="active", use_cache=False)
    vecs_cold = await store._ensure_fact_vectors(active, target_dim=3, allow_blocking_max=4)
    assert vecs_cold == {}
    if store._warmup_task is not None:
        await store._warmup_task

    assert embedder.calls == 1
    # Brand-new LivingTruthStore instance reads persisted fact_embedding in 0 embed calls!
    store2 = LivingTruthStore(settings, qdrant, embedder=embedder)
    active2 = await store2.list_facts(status="active", use_cache=False)
    vecs_warm = await store2._ensure_fact_vectors(active2, target_dim=3, allow_blocking_max=4)
    assert len(vecs_warm) == 5
    assert embedder.calls == 1


@pytest.mark.asyncio
async def test_consolidation_guardrails_repair_ids_domains_and_protect_curated_cross_domain(
    tmp_path: Path, monkeypatch
):
    from memorybridge.consolidation import (
        is_low_value_platitude,
        refine_candidate_domain,
        repair_truncated_identifiers,
    )

    src = "当前 ExampleShop 运行在 linux-workstation-example01，旧机 192.0.2.10 已停用。"
    assert "linux-workstation-example01" in repair_truncated_identifiers(
        "ExampleShop 运行在 linux-workstation-examp", src
    )
    assert "linux-workstation-example01" in repair_truncated_identifiers(
        "ExampleShop 运行在 linux-workstation-examplx01", src
    )
    assert refine_candidate_domain("preference", "ad.bid", "调整广告日预算 且 每周最多调整一次") == "business"
    assert refine_candidate_domain("preference", "ci.pref", "所有仓库禁用 GitHub Actions CI") == "rule"
    assert refine_candidate_domain("infra", "rp.order", "ProxyDemo 更新必须先覆盖升级 Windows X 再推 Linux") == "project"
    assert refine_candidate_domain("user", "dev.win", "开发机为 windows-workstation") == "infra"
    assert is_low_value_platitude("Backup operations follow predefined logic in AGENTS.md")
    assert not is_low_value_platitude("ExampleShop 店铺当前运行在 linux-workstation-example01。")

    # Cross-domain semantic shield: 4B candidate in wrong domain/key still hits curated authority=3 fact!
    settings = Settings(
        qdrant_url="http://127.0.0.1:6333",
        embed_base_url="http://127.0.0.1:11434/v1",
        embed_model="qwen3-embedding:0.6b",
        archive_dir=tmp_path / "archive",
    )
    fake_q = FakeQdrant()
    monkeypatch.setattr("memorybridge.consolidation.QdrantHTTP", lambda *a, **kw: fake_q)

    class ConstantEmbedder:
        def __init__(self, *a, **kw) -> None:
            pass

        async def embed_many(self, texts: list[str], *, timeout: float | None = None) -> list[list[float]]:
            return [[0.9, 0.4, 0.1] for _ in texts]

        async def embed(self, text: str) -> list[float]:
            return [0.91, 0.39, 0.1]

        async def close(self) -> None:
            return None

    monkeypatch.setattr("memorybridge.consolidation.OpenAICompatibleEmbedding", ConstantEmbedder)
    store = LivingTruthStore(settings, fake_q)
    await store.upsert_fact(
        fact_key="business.ads.bidding_strategy",
        statement="ExampleShop 先审核活动，再调整广告日预算，每周最多调整一次。",
        domain="business",
        source="curated_truth",
        authority=3,
    )
    await fake_q.upsert_payload_point(
        settings.write_collection,
        "raw-ad",
        {
            "seq": 200,
            "content": "再次确认策略：先审核活动，调整广告日预算，每周最多调整一次。",
            "created_at": "2026-12-05T02:00:00Z",
        },
    )
    llm_reply = json.dumps([
        {
            "domain": "preference",
            "fact_key": "ad.pref.repeat_bid",
            "statement": "每周最多调整一次，调整广告日预算。",
            "entity_terms": ["广告", "每周"],
            "supersedes_hint": "",
            "evidence_quote": "调整广告日预算，每周最多调整一次",
            "confidence": 0.95,
        }
    ], ensure_ascii=False)

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": llm_reply}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        out = await run_consolidation(
            settings,
            base_url="http://127.0.0.1:8199/v1",
            model="qwen3:4b-instruct",
            sync_local_files=False,
            http_client=client,
        )
    assert out["kept_higher_authority"] == 1
    assert out["accepted"] == 0
    assert len(await store.list_facts(status="active", use_cache=False)) == 1


@pytest.mark.asyncio
async def test_status_summary_uses_consolidation_cursor_and_multi_agents_sync(tmp_path: Path, monkeypatch):
    import errno

    from memorybridge.living_truth import (
        CONSOLIDATION_CURSOR_KIND,
        CONSOLIDATION_CURSOR_POINT_ID,
    )

    settings = Settings(qdrant_url="http://127.0.0.1:6333", archive_dir=tmp_path / "archive")
    qdrant = FakeQdrant()
    store = LivingTruthStore(settings, qdrant)

    await store.upsert_fact(
        fact_key="infra.primary_host.identity",
        statement="Primary host is East Region.",
        domain="infra",
        source="local_observation",
        verified_at="2026-12-05T01:30:00Z",
    )
    # No active nightly_consolidation facts, but consolidation cursor has run -> must NOT be null.
    await qdrant.upsert_payload_point(
        settings.meta_collection,
        CONSOLIDATION_CURSOR_POINT_ID,
        {
            "kind": CONSOLIDATION_CURSOR_KIND,
            "last_seq": 999,
            "updated_at": "2026-12-05T01:01:51.202662Z",
        },
    )
    summary = await store.status_summary()
    assert summary["last_grounding_at"] == "2026-12-05T01:30:00Z"
    assert summary["last_consolidation_at"] == "2026-12-05T01:01:51.202662Z"

    # A newer active nightly_consolidation fact takes precedence over an older cursor timestamp.
    await store.upsert_fact(
        fact_key="project.demo.rule",
        statement="Demo project runs on local Ollama.",
        domain="project",
        source="nightly_consolidation",
        verified_at="2026-12-05T02:00:00Z",
    )
    summary2 = await store.status_summary()
    assert summary2["last_consolidation_at"] == "2026-12-05T02:00:00Z"

    # Multi-target AGENTS.md sync preserves per-file permissions and handles single-file EROFS fallback.
    live_path = tmp_path / "LIVE_FACTS.md"
    primary_agents = tmp_path / "agents" / "AGENTS.md"
    codex_agents = tmp_path / "codex" / "AGENTS.md"
    primary_agents.parent.mkdir()
    codex_agents.parent.mkdir()
    primary_agents.write_text("# Shared Rules\n", encoding="utf-8")
    codex_agents.write_text("# Codex Rules\n", encoding="utf-8")
    primary_agents.chmod(0o644)
    codex_agents.chmod(0o600)

    brief = await store.render_and_store_brief(
        live_facts_path=live_path,
        agents_md_path=primary_agents,
        extra_agents_md_paths=(codex_agents,),
    )
    assert brief["agents_md_updated"] is True
    assert brief["agents_md_targets"] == [str(primary_agents), str(codex_agents)]
    assert brief["agents_md_updated_paths"] == [str(primary_agents), str(codex_agents)]
    assert BEGIN_MARKER in primary_agents.read_text(encoding="utf-8")
    assert BEGIN_MARKER in codex_agents.read_text(encoding="utf-8")
    assert (primary_agents.stat().st_mode & 0o777) == 0o644
    assert (codex_agents.stat().st_mode & 0o777) == 0o600

    # Simulate a read-only directory with an editable AGENTS.md file (mkstemp -> EROFS)
    import memorybridge.living_truth as lt_mod

    orig_mkstemp = lt_mod.tempfile.mkstemp

    def _ro_codex_mkstemp(*args, **kwargs):
        if kwargs.get("dir") == str(codex_agents.parent):
            raise OSError(errno.EROFS, "Read-only file system")
        return orig_mkstemp(*args, **kwargs)

    monkeypatch.setattr(lt_mod.tempfile, "mkstemp", _ro_codex_mkstemp)
    res_ro = sync_local_brief_files(
        full_brief="full v2",
        compact_brief="compact v2",
        live_facts_path=live_path,
        agents_md_path=primary_agents,
        extra_agents_md_paths=(codex_agents,),
    )
    assert res_ro["agents_md_updated"] is True
    assert "compact v2" in codex_agents.read_text(encoding="utf-8")
    assert codex_agents.read_text(encoding="utf-8").startswith("# Codex Rules")
    assert (codex_agents.stat().st_mode & 0o777) == 0o600


@pytest.mark.asyncio
async def test_brief_balances_full_domains_preserves_auth4_preferences(tmp_path: Path):
    settings = Settings(qdrant_url="http://127.0.0.1:6333", archive_dir=tmp_path / "archive")
    qdrant = FakeQdrant()
    store = LivingTruthStore(settings, qdrant)

    # Flood infra with 25 bulky facts so sequential full-brief rendering would starve business/preference.
    for idx in range(25):
        await store.upsert_fact(
            fact_key=f"infra.noise.item_{idx:02d}",
            statement=f"Infrastructure host detail #{idx:02d}: " + ("server-config-payload-" * 18),
            domain="infra",
            source="nightly_consolidation",
            authority=2,
        )
    long_owner_directive = (
        "Write the project handover in the same language as the issue. Include the approved release "
        "number, affected modules, verification commands, and any remaining migration steps. Keep "
        "the complete text of this preference when rendering the compact project brief."
    )
    assert len(long_owner_directive) > 200
    await store.upsert_fact(
        fact_key="preference.owner-authority",
        statement=long_owner_directive,
        domain="preference",
        source="owner_directive",
        authority=4,
        brief_priority=98,
    )
    await store.upsert_fact(
        fact_key="business.catalog.core",
        statement="ExampleShop publishes a monthly product catalog.",
        domain="business",
        source="curated_truth",
        authority=3,
        brief_priority=95,
    )

    live_path = tmp_path / "LIVE_FACTS.md"
    agents_path = tmp_path / "AGENTS.md"
    agents_path.write_text("# Base\n", encoding="utf-8")

    res = await store.render_and_store_brief(
        max_compact_bytes=3600,
        max_full_bytes=3200,
        live_facts_path=live_path,
        agents_md_path=agents_path,
    )
    assert res["ok"] is True
    full_md = live_path.read_text(encoding="utf-8")
    compact_md = agents_path.read_text(encoding="utf-8")

    # Full brief must balance across domains instead of letting infra starve business/preference.
    assert "### Business & Accounts" in full_md
    assert "### Preferences & Workflow" in full_md
    assert "preference.owner-authority" in full_md

    # Compact brief must preserve authority=4 owner-directive preference verbatim without mid-word chop.
    assert long_owner_directive in compact_md


def test_consolidation_rejects_ephemeral_receipts_and_keeps_durable_facts():
    from memorybridge.consolidation import is_ephemeral_consolidation_fact

    # Ephemeral daily spend logs, commit/test counts, and transient audit snapshots must be rejected.
    assert is_ephemeral_consolidation_fact(
        "ExampleShop 店铺示例地区1月1日广告实耗$12.00，超日上限$2.00，归因销售$30.00，超额原因待核实。"
    )
    assert is_ephemeral_consolidation_fact(
        "Demo UI 菜单已修复，10/10 测试通过，服务已重启，提交为 abc1234。"
    )
    assert is_ephemeral_consolidation_fact(
        "演示项目的设置已重做，全量测试 100 项通过，0 失败，1 项因缺少平台跳过。"
    )
    assert is_ephemeral_consolidation_fact(
        "演示项目已推送至 main@def1234，代码和单测均通过，实测 10/10 次成功。"
    )
    assert is_ephemeral_consolidation_fact(
        "测试应用下发现 2 个已退出、未回收的 timeout 子进程，处理原则是只修能安全修的部分。"
    )
    assert is_ephemeral_consolidation_fact(
        "测试站点上密钥创建日以来只有 2 次 ListModels 请求，全部返回 HTTP 400，报告将列出停用依据。"
    )

    # Durable architecture, device mapping, rules, and preferences must remain accepted.
    assert not is_ephemeral_consolidation_fact(
        "ExampleShop 店铺当前运行在自有 Linux 设备 linux-workstation-example01，旧测试主机 192.0.2.10 已停用。"
    )
    assert not is_ephemeral_consolidation_fact(
        "示例投放规则：调整广告预算前必须核实活动状态。"
    )
    assert not is_ephemeral_consolidation_fact(
        "The demo client sends its weekly digest to the project inbox."
    )





