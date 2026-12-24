#!/usr/bin/env python3
"""Read-only, model-free terminal audit of the repaired raw-derived index chain."""

from __future__ import annotations

import argparse
import collections
import datetime
import hashlib
import http.client
import json
import uuid
from pathlib import Path

RAW = "memorybridge_raw"
FALLBACK = "memorybridge_fallback__abfcff456d__1024"
UNIFIED = "memorybridge_search__abfcff456d__768__v1"
META = "memorybridge_meta"
COLLECTIONS = {RAW, FALLBACK, UNIFIED, META}
PAGE_SIZE = 100
MAX_PAGES = 1000
MAX_POINTS = PAGE_SIZE * MAX_PAGES
NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "memorybridge:unified-search-index")
STRATEGY = "utf8-head-middle-tail-v1"
CONTENT_KEYS = (
    "content",
    "text",
    "memory",
    "summary",
    "message",
    "user_msg",
    "assistant_msg",
    "answer",
    "body",
)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def digest(value):
    return hashlib.sha256(value).hexdigest()


def request(collection, action, body):
    # Only these two read-only Qdrant POST endpoints are reachable from this script.
    if collection not in COLLECTIONS or action not in {"count", "scroll"}:
        raise ValueError("Refused a non-allowlisted read endpoint")
    # HTTPConnection ignores proxy environment variables and never follows redirects.
    connection = http.client.HTTPConnection("127.0.0.1", 6333, timeout=15)
    try:
        connection.request(
            "POST",
            "/collections/" + collection + "/points/" + action,
            body=canonical(body),
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError("Local Qdrant read did not return HTTP 200; redirects are refused")
        result = json.load(response)
    finally:
        connection.close()
    if result.get("status") != "ok":
        raise RuntimeError("Qdrant read did not report success")
    return result["result"]


def raw_filter():
    return {"must": [{"key": "source_collection", "match": {"value": RAW}}]}


def count(collection):
    body = {"exact": True}
    if collection == UNIFIED:
        body["filter"] = raw_filter()
    return request(collection, "count", body)["count"]


def rows(collection):
    seen_ids, seen_cursors = set(), set()
    offset = None
    for _ in range(MAX_PAGES):
        body = {"limit": PAGE_SIZE, "with_vector": False, "with_payload": True}
        if collection == UNIFIED:
            body["filter"] = raw_filter()
        if collection == META:
            body["with_payload"] = {"include": ["kind", "error_kind", "retry_blocked", "source_collection"]}
        if offset is not None:
            body["offset"] = offset
        page = request(collection, "scroll", body)
        for row in page["points"]:
            point_id = str(row["id"])
            if point_id in seen_ids:
                raise RuntimeError("Duplicate point ID during bounded scan")
            seen_ids.add(point_id)
            if len(seen_ids) > MAX_POINTS:
                raise RuntimeError("Point scan exceeded bound")
            yield row
        offset = page.get("next_page_offset")
        if offset is None:
            return
        key = canonical(offset)
        if key in seen_cursors:
            raise RuntimeError("Repeated pagination cursor")
        seen_cursors.add(key)
    raise RuntimeError("Pagination exceeded bound")


def raw_content(payload):
    for key in CONTENT_KEYS[:5]:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def search_content(payload):
    for key in CONTENT_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (dict, list)) and value:
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
    nested = payload.get("payload")
    return search_content(nested) if isinstance(nested, dict) else None


def projection_metadata(text):
    raw = text.encode("utf-8", errors="replace")
    full_text = len(raw) <= 2048
    if full_text:
        projected = raw.decode("utf-8")
    else:
        separator = "\n[...]\n"
        budget = 2048 - 2 * len(separator.encode())
        head = middle = budget // 3
        tail = budget - head - middle
        start = (len(raw) - middle) // 2
        projected = separator.join(
            part.decode("utf-8", errors="ignore")
            for part in (raw[:head], raw[start : start + middle], raw[-tail:])
        )
    encoded = projected.encode("utf-8")
    return {
        "strategy": STRATEGY,
        "version": 1,
        "budget_bytes": 2048,
        "source_bytes": len(raw),
        "input_bytes": len(encoded),
        "source_sha256": digest(raw),
        "input_sha256": digest(encoded),
        "full_text": full_text,
    }


def coverage(payload):
    if "embedding_input" not in payload:
        return "legacy_unknown"
    value = payload["embedding_input"]
    if not isinstance(value, dict) or value.get("strategy") != STRATEGY or value.get("version") != 1:
        return "invalid_or_unknown_tag"
    if value.get("full_text") is True:
        return "full_text_input"
    if value.get("full_text") is False:
        return "sampled_input"
    return "invalid_or_unknown_tag"


def inventory(collection):
    before = count(collection)
    result, states, input_coverage = {}, collections.Counter(), collections.Counter()
    for row in rows(collection):
        point_id, payload = str(row["id"]), row.get("payload") or {}
        sig = {"payload_sha256": digest(canonical(payload))}
        if collection == UNIFIED:
            content = payload.get("content")
            sig.update(
                {
                    "source_id": str(payload.get("source_id")),
                    "source_collection": payload.get("source_collection"),
                    "content_sha256": digest(content.encode("utf-8", errors="replace"))
                    if isinstance(content, str)
                    else None,
                    "declared_content_hash": payload.get("content_hash"),
                }
            )
        else:
            content = raw_content(payload)
            sig["content_sha256"] = digest(content.encode("utf-8", errors="replace"))
            if collection == RAW:
                searchable = search_content(payload)
                sig["search_content_sha256"] = (
                    digest(searchable.encode("utf-8", errors="replace")) if searchable else None
                )
                sig["expected_embedding_input"] = projection_metadata(content)
                sig["index_status"] = payload.get("index_status", "unspecified")
                states[sig["index_status"]] += 1
        sig["embedding_input"] = payload.get("embedding_input")
        sig["input_coverage"] = (
            "not_indexed" if collection == RAW and sig["index_status"] != "indexed" else coverage(payload)
        )
        input_coverage[sig["input_coverage"]] += 1
        result[point_id] = sig
    after = count(collection)
    summary = {
        "count_before": before,
        "count_scanned": len(result),
        "count_after": after,
        "count_stable": before == after == len(result),
        "id_payload_sha256": digest(canonical({k: v["payload_sha256"] for k, v in sorted(result.items())})),
        "semantic_input_coverage": {
            k: input_coverage.get(k, 0)
            for k in (
                "full_text_input",
                "sampled_input",
                "legacy_unknown",
                "not_indexed",
                "invalid_or_unknown_tag",
            )
        },
    }
    if collection == RAW:
        summary["index_status"] = dict(states)
    return result, summary


def metadata_failures():
    kinds, failure_kinds = collections.Counter(), collections.Counter()
    failures = {}
    for row in rows(META):
        payload = row.get("payload") or {}
        kind = payload.get("kind", "unspecified")
        kinds[kind] += 1
        if kind.endswith("_failure"):
            failure_kinds[payload.get("error_kind", "unspecified")] += 1
            failures[str(row["id"])] = digest(canonical(payload))
    return {
        "failure_count": len(failures),
        "failure_kinds": dict(failure_kinds),
        "failure_set_sha256": digest(canonical(failures)),
        "metadata_kinds": dict(kinds),
    }


def verify_joins(raw, fallback, unified):
    errors = collections.Counter()
    expected_unified = set()
    for point_id, source in raw.items():
        replica = fallback.get(point_id)
        unified_id = str(uuid.uuid5(NAMESPACE, f"{RAW}\x1f{point_id}"))
        expected_unified.add(unified_id)
        index = unified.get(unified_id)
        if replica is None:
            errors["fallback_missing_id"] += 1
        elif replica["content_sha256"] != source["content_sha256"]:
            errors["fallback_content_mismatch"] += 1
        if index is None:
            errors["unified_missing_deterministic_id"] += 1
        else:
            if index["source_id"] != point_id or index["source_collection"] != RAW:
                errors["unified_source_identity_mismatch"] += 1
            if (
                not source["search_content_sha256"]
                or index["content_sha256"] != source["search_content_sha256"]
            ):
                errors["unified_content_mismatch"] += 1
            if index["declared_content_hash"] != index["content_sha256"]:
                errors["unified_declared_hash_mismatch"] += 1
        for name, item in (("raw", source), ("fallback", replica), ("unified", index)):
            if item is None:
                continue
            if item["input_coverage"] == "invalid_or_unknown_tag":
                errors[name + "_invalid_projection_tag"] += 1
            if (
                item["embedding_input"] is not None
                and item["embedding_input"] != source["expected_embedding_input"]
            ):
                errors[name + "_projection_metadata_mismatch"] += 1
            if source["embedding_input"] is not None and item["embedding_input"] != source["embedding_input"]:
                errors[name + "_raw_projection_parity_mismatch"] += 1
    errors["fallback_orphan_ids"] += len(set(fallback) - set(raw))
    errors["unified_orphan_ids"] += len(set(unified) - expected_unified)
    return {k: v for k, v in errors.items() if v}


def audit():
    report = {
        "started_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "read_only_qdrant": True,
        "model_requests": 0,
        "external_destinations": 0,
        "source_or_metadata_writes": 0,
        "vectors_read": False,
        "scope": "Every raw point, its fallback replica and deterministic unified raw-subset point",
        "search_content_normalization": "Existing search extractor trims outer whitespace; raw and fallback text remain byte-identical",
        "page_size": PAGE_SIZE,
        "max_pages_per_collection": MAX_PAGES,
        "passes": [],
    }
    for _ in range(2):
        raw, raw_summary = inventory(RAW)
        fallback, fallback_summary = inventory(FALLBACK)
        unified, unified_summary = inventory(UNIFIED)
        failures = metadata_failures()
        errors = verify_joins(raw, fallback, unified)
        report["passes"].append(
            {
                "collections": {RAW: raw_summary, FALLBACK: fallback_summary, UNIFIED: unified_summary},
                "join_error_counts": errors,
                "metadata": failures,
            }
        )
    first, second = report["passes"]
    stable = all(
        first["collections"][c]["id_payload_sha256"] == second["collections"][c]["id_payload_sha256"]
        for c in (RAW, FALLBACK, UNIFIED)
    )
    counts_stable = all(v["count_stable"] for p in report["passes"] for v in p["collections"].values())
    terminal = all(
        p["collections"][RAW]["index_status"] == {"indexed": p["collections"][RAW]["count_scanned"]}
        for p in report["passes"]
    )
    failures_clear = all(p["metadata"]["failure_count"] == 0 for p in report["passes"])
    joins_match = all(not p["join_error_counts"] for p in report["passes"])
    report.update(
        {
            "two_pass_payload_sets_stable": stable,
            "counts_stable": counts_stable,
            "every_raw_record_indexed": terminal,
            "metadata_failures_zero": failures_clear,
            "all_id_content_projection_joins_match": joins_match,
            "acceptance_passed": stable and counts_stable and terminal and failures_clear and joins_match,
            "completed_at": datetime.datetime.now(datetime.UTC).isoformat(),
            "limitations": [
                "Two matching live scans are convergence evidence, not an atomic database snapshot.",
                "Point/content coverage is not exhaustive semantic coverage; sampled and legacy inputs remain explicitly distinct.",
                "Vector values and semantic answer quality are not evaluated by this read-only audit.",
            ],
        }
    )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = audit()
    except Exception as exc:
        result = {
            "acceptance_passed": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
            "read_only_qdrant": True,
            "model_requests": 0,
        }
    # Evidence is local-only. No transcript contents or per-record IDs are emitted.
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))
    raise SystemExit(0 if result["acceptance_passed"] else 1)
