"""Zero-external-token autonomous nightly fact consolidation for MemoryBridge.

Uses the existing local Ollama model (`qwen3:4b-instruct` via its local API) with
strict anti-hallucination guardrails so zero human review or manual maintenance is needed:
1. Deterministic pre-filter skips routine chatter and only selects records with durable
   change/decision/correction/migration/rule signals.
2. Local 4B model runs at temperature=0 with a narrow JSON schema requiring a verbatim
   evidence quote from the source text.
3. Deterministic verifier rejects secrets, low-confidence (< 0.78) candidates, and any
   claim whose evidence quote is not grounded in the source text.
4. Autonomous resolution obeys the Authority Hierarchy:
   local_observation (4) > user_correction (3) > nightly_consolidation (2).
   Conflicting lower-authority claims are dropped silently; valid newer facts supersede
   older consolidation facts while preserving full superseded history in `memorybridge_meta`.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx

from .config import Settings
from .embedding import OpenAICompatibleEmbedding
from .grounding import (
    DEFAULT_AGENTS_MD_PATH,
    DEFAULT_EXTRA_AGENTS_MD_PATHS,
    DEFAULT_EXTRACTION_HINTS,
    DEFAULT_LIVE_FACTS_PATH,
    DEFAULT_STORE_HINTS,
    EXTRACTION_EXAMPLE,
)
from .living_truth import (
    CONSOLIDATION_CURSOR_KIND,
    CONSOLIDATION_CURSOR_POINT_ID,
    VALID_DOMAINS,
    LivingTruthStore,
    contains_secret,
    normalize_domain,
    normalize_fact_key,
    normalize_statement,
)
from .llm_backend import PrimaryLLMConfig, PrimaryLLMRunner, PrimaryLLMUnavailable
from .models import utc_now
from .qdrant import QdrantError, QdrantHTTP

DEFAULT_MIN_CONFIDENCE = 0.78
DEFAULT_MAX_RECORDS_PER_RUN = 15
DEFAULT_MAX_SOURCE_CHARS = 1200
DEFAULT_SIMILARITY_MERGE_THRESHOLD = 0.82
DEFAULT_PROTECTED_MERGE_THRESHOLD = 0.76
DEFAULT_PROTECTED_ENTITY_MERGE_THRESHOLD = 0.60

_CHANGE_SIGNAL_RE = re.compile(
    r"(?i)(迁移|迁到|搬到|改到|改为|改成|切换为|切换成|停用|弃用|禁用|废除|不再|已停止|已关闭|已上线|已部署|已修复|"
    r"默认|规则|策略|约定|永久|以后|统一|纠正|不对|不是在|其实在|实际在|才是|"
    r"\bmigrat\w*|\bmov(?:ed|ing)\b|\bretir\w*|\bdisabl\w*|\bdep?recat\w*|\bswitch(?:ed|ing)?\b|"
    r"\bnow runs on\b|\bhosted on\b|\brule\b|\bpolicy\b|\bdefault\b|\bcorrect(?:ed|ion)?\b)"
)

_EXTRACTION_SYSTEM_PROMPT = (
    "你是 MemoryBridge 的长期事实提炼器。只从输入记录中提炼 0-2 条值得长期保留的确定事实"
    "（主机/设备映射、项目架构/发布顺序、店铺广告策略、硬性规则/禁令、用户偏好），"
    "只输出严格 JSON 数组（无值得保留事实时输出 []），禁止输出 Markdown 或解释文字，严禁输出任何密钥/令牌。\n"
    "硬性要求：\n"
    "1. statement 必须保持与原文相同的语言（中文原文写简洁中文，英文原文写简洁英文），严禁把中文翻译成英文或曲解原意。\n"
    f"2. 所有项目名、店铺名、设备ID、IP、端口号、数字区间必须逐字照抄原文（如 {os.getenv('MEMORYBRIDGE_ENTITY_HINTS', DEFAULT_EXTRACTION_HINTS)}），严禁截断或改动任何字符。\n"
    "3. domain 只能从这 5 个中选最准确的 1 个：\n"
    '   - "infra": 服务器/VPS/主机/设备ID映射/容器/端口/本地模型部署\n'
    '   - "project": 软件项目/仓库/架构/升级发布顺序/MCP网关功能\n'
    f'   - "business": 示例店铺({DEFAULT_STORE_HINTS})/广告出价/曝光/ACOS/定时运营策略\n'
    '   - "rule": 运维硬规范/环境隔离/构建规范/挂载或备份规范\n'
    '   - "preference": 主人沟通风格/输出偏好/日常习惯\n'
    "4. 同一条规则不要拆成两条重复事实；寒暄、闲聊、临时日志、单日广告花费/订单日报、一次性 commit/测试通过数/UI微调/部署回执、"
    "一次性巡检进程或 HTTP 报错计数、待办邮件/工单进度、未决猜测必须输出 []。\n"
    '每项键名："domain", "fact_key"(小写点分层如 "business.ads.bid_rule"), "statement"(<=160字完整事实), '
    '"entity_terms"(1-4个原文实体词数组), "supersedes_hint"(被替代旧值或""), '
    '"evidence_quote"(原文逐字子串), "confidence"(如0.92)。\n'
    f"{EXTRACTION_EXAMPLE}"
    "示例2输入：好的辛苦了，我先去吃个晚饭。\n"
    "示例2输出：[]\n"
)

_STRUCTURED_ID_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:[-_.][A-Za-z0-9]+)+\b")
_BUSINESS_DOMAIN_RE = re.compile(r"(?i)(广告|出价|曝光|ACOS|CPC|Sponsored|投放词|加价|SP\s*活动|SB\s*活动|竞价|日预算)")
_RULE_DOMAIN_RE = re.compile(
    r"(?i)(GitHub\s*Actions|禁用.{0,12}CI|禁止.{0,12}递归|rprivate|CloudDrive.{0,12}挂载|mountinfo|"
    r"operation-backup|七天.{0,8}过期|7\s*天.{0,8}过期)"
)
_PROJECT_DOMAIN_RE = re.compile(r"(?i)(ProxyDemo|发布顺序|升级顺序|覆盖升级|先升级.{0,20}再)")
_INFRA_DOMAIN_RE = re.compile(
    r"(?i)(DeviceBridge|Device-Bridge|开发机|线上机|\bVPS\b|主机|服务器|RegionEast|RegionWest|"
    r"\blinux-[a-z0-9-]{4,}|\bwindows-[a-z0-9-]{4,}|\bDESKTOP-[A-Z0-9]{4,}|\b\d{1,3}(?:\.\d{1,3}){3}\b)"
)
_PLATITUDE_RE = re.compile(
    r"(?i)(follow predefined logic|无实质信息|^(?:尚未明确|未提及|待确认|需进一步评估|待进一步评估)|"
    r"^(?:The user|Users?) (?:is|are) (?:planning|going) to (?:eat|sleep|check))"
)
_EPHEMERAL_RECEIPT_RE = re.compile(
    r"(?i)("
    r"(?:1?\d月\d{1,2}日|1?\d/\d{1,2}).{0,24}(?:实耗|广告实耗|花费|归因销售|ACoS)"
    r"|广告实耗\s*\$\d|超额原因待核实"
    r"|(?:\d+/\d+|\d[\d,]*\s*项?)\s*(?:项?测试通过|PASS|次成功)"
    r"|全量测试\s*\d[\d,]*\s*项通过"
    r"|(?:提交为|commit\s+[0-9a-f]{7}|main@[0-9a-f]{7}).{0,36}(?:已重启|测试|PASS|上线|通过)"
    r"|发现\s*\d+\s*个已退出.{0,16}子进程"
    r"|只有\s*\d+\s*次.{0,24}请求.{0,24}HTTP\s*\d{3}"
    r"|报告将列出.{0,20}依据"
    r")"
)


def _extract_structured_ids(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _STRUCTURED_ID_RE.finditer(text or ""):
        token = match.group(0)
        if len(token) < 10 or not any(ch.isdigit() for ch in token):
            continue
        if token not in seen:
            seen.add(token)
            found.append(token)
    return found


def repair_truncated_identifiers(text: str, source_text: str) -> str:
    """Deterministically repair truncated or 1-2 char corrupted structured IDs from the source text."""
    if not text or not source_text:
        return text
    source_ids = _extract_structured_ids(source_text)
    if not source_ids:
        return text

    def _replace(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok in source_ids or len(tok) < 8:
            return tok
        # Case 1: Truncated prefix of a unique structured identifier in source_text.
        prefix_hits = [sid for sid in source_ids if sid.startswith(tok) and len(sid) > len(tok)]
        if len(prefix_hits) == 1:
            return prefix_hits[0]
        # Case 2: Single/double character typo (e.g., hex digit flip) sharing an 8+ char prefix.
        if len(tok) >= 12:
            typo_hits = [
                sid
                for sid in source_ids
                if len(sid) == len(tok)
                and sid[:8] == tok[:8]
                and sum(1 for a, b in zip(sid, tok, strict=False) if a != b) <= 2
            ]
            if len(typo_hits) == 1:
                return typo_hits[0]
        return tok

    return _STRUCTURED_ID_RE.sub(_replace, text)


def refine_candidate_domain(raw_domain: Any, fact_key: str, statement: str) -> str:
    """Apply deterministic domain guardrails for unambiguous operational concepts."""
    stmt = normalize_statement(statement)
    if _BUSINESS_DOMAIN_RE.search(stmt):
        return "business"
    if _RULE_DOMAIN_RE.search(stmt):
        return "rule"
    if _PROJECT_DOMAIN_RE.search(stmt):
        return "project"
    if _INFRA_DOMAIN_RE.search(stmt):
        return "infra"
    raw = str(raw_domain or "").strip().lower()
    if raw in VALID_DOMAINS:
        return raw
    dom = normalize_domain(raw_domain, fact_key)
    return dom if dom in VALID_DOMAINS else "project"


def is_low_value_platitude(statement: str) -> bool:
    stmt = normalize_statement(statement)
    if len(stmt) < 10:
        return True
    return bool(_PLATITUDE_RE.search(stmt))


def is_ephemeral_consolidation_fact(statement: str, fact_key: str = "") -> bool:
    """Reject one-off daily spend logs, commit/test-count receipts, and transient audit counts."""
    stmt = normalize_statement(statement)
    if not stmt:
        return True
    return bool(_EPHEMERAL_RECEIPT_RE.search(stmt))


def has_durable_change_signal(text: str) -> bool:
    clean = (text or "").strip()
    if len(clean) < 24:
        return False
    return bool(_CHANGE_SIGNAL_RE.search(clean))


def _strip_ws_punct(text: str) -> str:
    return re.sub(r"[\s`*_\"'“”‘’()（）\[\]【】,，.。:：;；!！?？\-—]+", "", (text or "").casefold())


def verify_evidence_grounded(source_text: str, evidence_quote: str) -> bool:
    """Reject fabricated quotes: evidence must be verifiably grounded in the source text."""
    quote = normalize_statement(evidence_quote)
    if len(quote) < 6:
        return False
    src_norm = _strip_ws_punct(source_text)
    q_norm = _strip_ws_punct(quote)
    if len(q_norm) < 5:
        return False
    if q_norm in src_norm:
        return True
    # Allow minor punctuation/ellipsis differences via 4-gram containment (>= 70%).
    if len(q_norm) >= 10:
        grams = [q_norm[i : i + 4] for i in range(len(q_norm) - 3)]
        if grams:
            matched = sum(1 for g in grams if g in src_norm)
            return (matched / len(grams)) >= 0.70
    return False


def parse_extracted_facts(raw_text: str) -> list[dict[str, Any]]:
    text = (raw_text or "").strip()
    if not text:
        return []
    # Strip optional <think>...</think> blocks or markdown fences from local models.
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE).strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    try:
        direct = json.loads(text)
        if isinstance(direct, list):
            return [item for item in direct if isinstance(item, dict)]
        if isinstance(direct, dict) and isinstance(direct.get("facts"), list):
            return [item for item in direct["facts"] if isinstance(item, dict)]
    except ValueError:
        pass
    start = text.find("[")
    end = text.rfind("]")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, list):
                return [item for item in parsed if isinstance(item, dict)]
        except ValueError:
            pass
    # Fallback: recover individual well-formed JSON objects when one sibling item is malformed.
    recovered: list[dict[str, Any]] = []
    for match in re.finditer(r"\{[^{}]*\}", text, flags=re.DOTALL):
        try:
            obj = json.loads(match.group(0))
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("statement"):
            recovered.append(obj)
    return recovered


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


CONSOLIDATION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "domain": {"type": "string", "enum": list(VALID_DOMAINS)},
                    "fact_key": {"type": "string"},
                    "statement": {"type": "string"},
                    "entity_terms": {"type": "array", "items": {"type": "string"}},
                    "supersedes_hint": {"type": "string"},
                    "evidence_quote": {"type": "string"},
                    "confidence": {"type": "number"},
                },
                "required": [
                    "domain",
                    "fact_key",
                    "statement",
                    "entity_terms",
                    "supersedes_hint",
                    "evidence_quote",
                    "confidence",
                ],
            },
        }
    },
    "required": ["facts"],
}


async def extract_facts_with_local_llm(
    source_text: str,
    *,
    client: httpx.AsyncClient,
    base_url: str,
    model: str,
    api_key: str = "",
    timeout: float = 120.0,
    primary_runner: PrimaryLLMRunner | None = None,
) -> list[dict[str, Any]]:
    snippet = source_text.strip()[:DEFAULT_MAX_SOURCE_CHARS]
    if primary_runner is not None and primary_runner.config.enabled:
        if primary_runner.available:
            try:
                raw_text, structured = await primary_runner.complete(
                    _EXTRACTION_SYSTEM_PROMPT,
                    f"Source record:\n{snippet}",
                    json_schema=CONSOLIDATION_JSON_SCHEMA,
                )
                if isinstance(structured, dict) and isinstance(structured.get("facts"), list):
                    return [item for item in structured["facts"] if isinstance(item, dict)]
                return parse_extracted_facts(raw_text)
            except PrimaryLLMUnavailable:
                primary_runner.record_fallback()
        else:
            primary_runner.record_fallback()

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    suffix = "\n/no_think" if "qwen3" in model.lower() else ""
    payload = {
        "model": model,
        "temperature": 0.0,
        "max_tokens": 360,
        "messages": [
            {"role": "system", "content": _EXTRACTION_SYSTEM_PROMPT},
            {"role": "user", "content": f"Source record:\n{snippet}{suffix}"},
        ],
    }
    resp = await client.post(f"{base_url.rstrip('/')}/chat/completions", headers=headers, json=payload, timeout=timeout)
    resp.raise_for_status()
    body = resp.json()
    choices = body.get("choices") or []
    if not choices:
        return []
    content = str(((choices[0] or {}).get("message") or {}).get("content") or "")
    return parse_extracted_facts(content)


async def _load_cursor(qdrant: QdrantHTTP, meta_collection: str) -> int:
    if not await qdrant.collection_exists(meta_collection):
        return 0
    point = await qdrant.get_point(meta_collection, CONSOLIDATION_CURSOR_POINT_ID)
    payload = (point or {}).get("payload") or {}
    try:
        return int(payload.get("last_seq", 0))
    except (TypeError, ValueError):
        return 0


async def _save_cursor(qdrant: QdrantHTTP, meta_collection: str, seq: int) -> None:
    await qdrant.ensure_vectorless_collection(meta_collection)
    await qdrant.upsert_payload_point(
        meta_collection,
        CONSOLIDATION_CURSOR_POINT_ID,
        {"kind": CONSOLIDATION_CURSOR_KIND, "last_seq": int(seq), "updated_at": utc_now()},
    )


async def run_consolidation(
    settings: Settings,
    *,
    base_url: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    max_records: int = DEFAULT_MAX_RECORDS_PER_RUN,
    min_confidence: float = DEFAULT_MIN_CONFIDENCE,
    bootstrap_recent: int = 30,
    sync_local_files: bool = True,
    live_facts_path: Path = DEFAULT_LIVE_FACTS_PATH,
    agents_md_path: Path = DEFAULT_AGENTS_MD_PATH,
    extra_agents_md_paths: Sequence[Path] | None = DEFAULT_EXTRA_AGENTS_MD_PATHS,
    dry_run: bool = False,
    http_client: httpx.AsyncClient | None = None,
    primary_runner: PrimaryLLMRunner | None = None,
) -> dict[str, Any]:
    """Incrementally consolidate new durable records into active Living Truth facts."""
    llm_base = (base_url or os.getenv("MEMORYBRIDGE_SUMMARY_BASE_URL", "http://127.0.0.1:11434/v1")).rstrip("/")
    llm_model = (model or os.getenv("MEMORYBRIDGE_SUMMARY_MODEL", "qwen3:4b-instruct")).strip()
    llm_key = api_key if api_key is not None else (os.getenv("MEMORYBRIDGE_SUMMARY_API_KEY", "").strip() or settings.embed_api_key)
    try:
        llm_timeout = max(30.0, float(os.getenv("MEMORYBRIDGE_SUMMARY_TIMEOUT", "120")))
    except ValueError:
        llm_timeout = 120.0
    runner = primary_runner if primary_runner is not None else PrimaryLLMRunner(PrimaryLLMConfig.from_environment())

    qdrant = QdrantHTTP(settings.qdrant_url, settings.qdrant_api_key)
    embedder = (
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
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0))

    stats: dict[str, Any] = {
        "ok": True,
        "model": runner.model_label if runner.config.enabled else llm_model,
        "fallback_model": llm_model,
        "records_scanned": 0,
        "records_selected": 0,
        "candidates_extracted": 0,
        "accepted": 0,
        "rejected_ungrounded": 0,
        "rejected_low_confidence": 0,
        "rejected_secret": 0,
        "kept_higher_authority": 0,
        "llm_errors": 0,
        "dry_run": dry_run,
    }

    try:
        if not await qdrant.collection_exists(settings.write_collection):
            stats["llm_routing"] = runner.stats(fallback_model=llm_model)
            return stats
        store = LivingTruthStore(settings, qdrant)
        cursor = await _load_cursor(qdrant, settings.meta_collection)

        if cursor <= 0:
            # First-ever run: start from the latest `bootstrap_recent` records rather than re-processing 30k legacy records.
            try:
                recent_pts, _ = await qdrant.scroll(
                    settings.write_collection,
                    limit=max(1, min(bootstrap_recent, max_records)),
                    order_by={"key": "seq", "direction": "desc"},
                )
            except QdrantError:
                recent_pts, _ = await qdrant.scroll(settings.write_collection, limit=max(1, min(bootstrap_recent, max_records)))
            points = sorted(recent_pts, key=lambda p: int((p.get("payload") or {}).get("seq", 0)))
        else:
            filt = {"must": [{"key": "seq", "range": {"gt": cursor}}]}
            try:
                points, _ = await qdrant.scroll(
                    settings.write_collection,
                    limit=max_records,
                    filter_=filt,
                    order_by={"key": "seq", "direction": "asc"},
                )
            except QdrantError:
                points, _ = await qdrant.scroll(settings.write_collection, limit=max_records, filter_=filt)
                points.sort(key=lambda p: int((p.get("payload") or {}).get("seq", 0)))

        stats["records_scanned"] = len(points)
        if not points:
            stats["llm_routing"] = runner.stats(fallback_model=llm_model)
            return stats

        active_facts = await store.list_facts(status="active", use_cache=False)
        active_vectors: dict[str, list[float]] = {}
        if embedder and active_facts:
            missing_facts: list[tuple[str, str]] = []
            for fact in active_facts[:120]:
                ekey = str(fact.get("fact_key", ""))
                stored_vec = fact.get("fact_embedding")
                if isinstance(stored_vec, list) and len(stored_vec) >= 128:
                    active_vectors[ekey] = [float(v) for v in stored_vec]
                else:
                    missing_facts.append((ekey, str(fact.get("statement", ""))))
            for start in range(0, len(missing_facts), 8):
                chunk = missing_facts[start : start + 8]
                try:
                    if hasattr(embedder, "embed_many"):
                        try:
                            vecs = await embedder.embed_many([item[1] for item in chunk], timeout=45.0)
                        except TypeError:
                            vecs = await embedder.embed_many([item[1] for item in chunk])
                    else:
                        vecs = [await embedder.embed(item[1]) for item in chunk]
                    for (ekey, _), vec in zip(chunk, vecs, strict=False):
                        active_vectors[ekey] = vec
                except Exception:
                    break

        max_seq_seen = cursor
        changed = False

        for point in points:
            payload = point.get("payload") or {}
            seq = int(payload.get("seq", 0) or 0)
            if seq > max_seq_seen:
                max_seq_seen = seq
            text = str(payload.get("content") or payload.get("summary") or "").strip()
            meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
            # Skip already-structured direct fact updates (already projected synchronously by put()).
            if meta.get("fact_key") or str(meta.get("kind") or "").lower() in {"fact", "fact_update", "correction"}:
                continue
            if not has_durable_change_signal(text):
                continue

            stats["records_selected"] += 1
            if dry_run:
                continue

            try:
                extracted = await extract_facts_with_local_llm(
                    text,
                    client=client,
                    base_url=llm_base,
                    model=llm_model,
                    api_key=llm_key,
                    timeout=llm_timeout,
                    primary_runner=runner,
                )
            except Exception:
                stats["llm_errors"] += 1
                # Stop advancing cursor past a failed LLM call so next run retries cleanly.
                max_seq_seen = max(cursor, seq - 1) if seq > 0 else cursor
                break

            stats["candidates_extracted"] += len(extracted)
            seen_record_stmts: list[str] = []
            for cand in extracted[:5]:
                raw_stmt = normalize_statement(str(cand.get("statement") or ""))
                stmt = repair_truncated_identifiers(raw_stmt, text)
                quote = repair_truncated_identifiers(str(cand.get("evidence_quote") or ""), text)
                try:
                    conf = float(cand.get("confidence", 0.0))
                except (TypeError, ValueError):
                    conf = 0.0
                if conf < min_confidence:
                    stats["rejected_low_confidence"] += 1
                    continue
                if not stmt or contains_secret(stmt) or contains_secret(quote):
                    stats["rejected_secret"] += 1
                    continue
                if is_low_value_platitude(stmt) or is_ephemeral_consolidation_fact(stmt):
                    stats["rejected_low_confidence"] += 1
                    continue
                if not verify_evidence_grounded(text, quote):
                    stats["rejected_ungrounded"] += 1
                    continue
                # Collapse near-identical duplicate facts emitted from the same record.
                stmt_norm = _strip_ws_punct(stmt)
                if any(
                    stmt_norm == prev or (len(stmt_norm) >= 16 and (stmt_norm in prev or prev in stmt_norm))
                    for prev in seen_record_stmts
                ):
                    continue
                seen_record_stmts.append(stmt_norm)

                raw_key = str(cand.get("fact_key") or "")
                domain = refine_candidate_domain(cand.get("domain"), raw_key, stmt)
                fact_key = normalize_fact_key(raw_key or f"{domain}.{stmt[:40]}")

                # Cross-domain semantic + entity-anchored shield protects higher-authority
                # curated/probe truths from duplication under renamed keys or cross-lingual phrasing.
                if embedder and active_vectors:
                    try:
                        cand_vec = await embedder.embed(stmt)
                        stmt_folded = stmt.casefold()
                        best_fact: dict[str, Any] | None = None
                        best_score = 0.0
                        best_triggered = False
                        for existing in active_facts:
                            ekey = str(existing.get("fact_key", ""))
                            evec = active_vectors.get(ekey)
                            if not evec:
                                continue
                            # Align vector dimensions if persisted fact_embedding is projected (e.g. 768 vs 1024).
                            dim = min(len(cand_vec), len(evec))
                            sim = _cosine_similarity(cand_vec[:dim], evec[:dim])
                            e_auth = int(existing.get("authority", 1))
                            e_dom = str(existing.get("domain", ""))
                            entity_hits = sum(
                                1
                                for term in (existing.get("entity_terms") or [])
                                if len(str(term).strip()) >= 3 and str(term).strip().casefold() in stmt_folded
                            )
                            triggered = (
                                (e_auth >= 3 and sim >= DEFAULT_PROTECTED_MERGE_THRESHOLD)
                                or (
                                    e_auth >= 3
                                    and e_dom == domain
                                    and entity_hits >= 2
                                    and sim >= DEFAULT_PROTECTED_ENTITY_MERGE_THRESHOLD
                                )
                                or (e_auth < 3 and sim >= DEFAULT_SIMILARITY_MERGE_THRESHOLD)
                            )
                            rank_score = sim + (0.05 * min(entity_hits, 3) if e_dom == domain and e_auth >= 3 else 0.0)
                            if triggered and (not best_triggered or rank_score > best_score):
                                best_triggered = True
                                best_score = rank_score
                                best_fact = existing
                        if best_triggered and best_fact is not None:
                            fact_key = str(best_fact.get("fact_key", fact_key))
                            domain = str(best_fact.get("domain", domain))
                    except Exception:
                        pass

                supersedes_hint = normalize_statement(str(cand.get("supersedes_hint") or ""))
                entities = cand.get("entity_terms") if isinstance(cand.get("entity_terms"), list) else []
                clean_entities = [repair_truncated_identifiers(str(e), text) for e in entities if e]
                res = await store.upsert_fact(
                    fact_key=fact_key,
                    statement=stmt,
                    domain=domain,
                    source="nightly_consolidation",
                    authority=2,
                    evidence=quote[:220],
                    entity_terms=clean_entities,
                    superseded_values=[supersedes_hint] if supersedes_hint else [],
                    source_memory_id=str(point.get("id")),
                    verified_at=str(payload.get("created_at") or utc_now()),
                )
                if res.get("action") == "kept_higher_authority":
                    stats["kept_higher_authority"] += 1
                elif res.get("ok"):
                    stats["accepted"] += 1
                    changed = True

        if not dry_run and max_seq_seen > cursor:
            await _save_cursor(qdrant, settings.meta_collection, max_seq_seen)
            stats["cursor"] = max_seq_seen

        if not dry_run and changed:
            brief = await store.render_and_store_brief(
                live_facts_path=live_facts_path if sync_local_files else None,
                agents_md_path=agents_md_path if sync_local_files else None,
                extra_agents_md_paths=extra_agents_md_paths if sync_local_files else None,
            )
            stats["brief"] = brief

        stats["llm_routing"] = runner.stats(fallback_model=llm_model)
        return stats
    finally:
        if owns_client:
            await client.aclose()
        if embedder:
            await embedder.close()
        await qdrant.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run zero-external-token autonomous nightly fact consolidation")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-records", type=int, default=DEFAULT_MAX_RECORDS_PER_RUN)
    parser.add_argument("--no-local-files", action="store_true")
    args = parser.parse_args()

    settings = Settings()
    out = asyncio.run(
        run_consolidation(
            settings,
            max_records=max(1, args.max_records),
            sync_local_files=not args.no_local_files,
            dry_run=args.dry_run,
        )
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
