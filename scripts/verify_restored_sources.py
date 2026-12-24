#!/usr/bin/env python3
"""Read-only canonical inventory. Does not print memory contents or credentials."""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import sqlite3
import urllib.request
from pathlib import Path


def request(base, method, path, data=None):
    body = None if data is None else json.dumps(data).encode()
    req = urllib.request.Request(base + path, data=body, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as response:
        return json.load(response)["result"]


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def fingerprint(base, collection, scratch_path=None):
    before = request(base, "POST", f"/collections/{collection}/points/count", {"exact": True})["count"]
    offset = None
    visited = set()
    payload_digest = hashlib.sha256()
    vector_digest = hashlib.sha256()
    id_digest = hashlib.sha256()
    sequences = []
    allocation_clocks = []
    ack_cursors = []
    if scratch_path is not None and Path(scratch_path).exists():
        raise RuntimeError("Refuse to overwrite existing inventory sort evidence")
    database = sqlite3.connect(str(scratch_path) if scratch_path is not None else ':memory:')
    if scratch_path is not None:
        Path(scratch_path).chmod(0o600)
    database.execute("PRAGMA cache_size=-2048")
    database.execute("CREATE TABLE points (id_type TEXT, id_text TEXT, id_blob BLOB, payload BLOB, vector BLOB, PRIMARY KEY(id_type,id_text))")
    scanned_count = 0
    while True:
        body = {"limit": 128, "with_payload": True, "with_vector": True}
        if offset is not None:
            body["offset"] = offset
        response = request(base, "POST", f"/collections/{collection}/points/scroll", body)
        for point in response["points"]:
            key = (type(point["id"]).__name__, str(point["id"]))
            scanned_count += 1
            payload = point.get("payload") or {}
            try:
                database.execute("INSERT INTO points VALUES(?,?,?,?,?)", (
                    *key, canonical(point["id"]),
                    canonical({"id": point["id"], "payload": payload}),
                    canonical({"id": point["id"], "vector": point.get("vector")})))
            except sqlite3.IntegrityError as exc:
                raise RuntimeError("Duplicate point id during inventory") from exc
            if isinstance(payload.get("seq"), int):
                sequences.append(payload["seq"])
            if payload.get("kind") == "sequence_clock":
                allocation_clocks.append(int(payload.get("last_seq", 0)))
            if payload.get("kind") == "consumer_ack":
                ack_cursors.append(int(payload.get("cursor", 0)))
        database.commit()
        offset = response.get("next_page_offset")
        if offset is None:
            break
        key = canonical(offset)
        if key in visited:
            raise RuntimeError("Repeated pagination cursor")
        visited.add(key)
    for id_blob, payload_blob, vector_blob in database.execute("SELECT id_blob,payload,vector FROM points ORDER BY id_type COLLATE BINARY,id_text COLLATE BINARY"):
        id_digest.update(id_blob + b"\n")
        payload_digest.update(payload_blob + b"\n")
        vector_digest.update(vector_blob + b"\n")
    database.close()
    if not scanned_count:
        id_digest.update(b"\n")
    after = request(base, "POST", f"/collections/{collection}/points/count", {"exact": True})["count"]
    return {
        "count_before": before, "scanned_count": scanned_count, "count_after": after,
        "count_stable": before == after == scanned_count,
        "point_id_payload_sha256": payload_digest.hexdigest(),
        "point_id_vector_sha256": vector_digest.hexdigest(),
        "id_sha256": id_digest.hexdigest(),
        "seq_count": len(sequences), "seq_unique": len(set(sequences)),
        "seq_min": min(sequences, default=None), "seq_max": max(sequences, default=None),
        "sequence_clock_count": len(allocation_clocks),
        "allocation_clock": max(allocation_clocks, default=None),
        "consumer_ack_count": len(ack_cursors),
        "consumer_ack_max_cursor": max(ack_cursors, default=None),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:6333")
    parser.add_argument("--collections", nargs="+", default=["memorybridge_raw", "memorybridge_meta", "legacy_memory"])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.url not in {"http://127.0.0.1:6333", "http://localhost:6333"}:
        parser.error("Only local Qdrant endpoints are allowed")
    result = {"schema": 1, "algorithm": "sorted-id canonical JSONL UTF-8; JSON sort_keys separators comma colon; SHA256",
              "started_at": datetime.datetime.now(datetime.UTC).isoformat(), "collections": {}}
    for collection in args.collections:
        result["collections"][collection] = fingerprint(args.url, collection, args.output.with_name(args.output.stem + "." + collection + ".sort.sqlite3"))
    raw = result["collections"].get("memorybridge_raw", {})
    meta = result["collections"].get("memorybridge_meta", {})
    seq_max, allocation = raw.get("seq_max"), meta.get("allocation_clock")
    result["clock_ge_raw_maxseq"] = allocation >= seq_max if allocation is not None and seq_max is not None else None
    result["completed_at"] = datetime.datetime.now(datetime.UTC).isoformat()
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    args.output.chmod(0o600)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
