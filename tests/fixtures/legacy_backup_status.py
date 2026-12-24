"""Small, local, non-secret receipts for externally managed cloud backups.

The MCP request path never accesses a network filesystem or Docker. Backup jobs
publish receipts only after verification; failed attempts preserve last-good
evidence but immediately turn health red. Files are atomic and job-specific.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SAFE_JOB = re.compile(r"[a-z][a-z0-9-]{0,63}\Z")
DEFAULT_DIR = Path("/var/lib/memorybridge/archive/backup-status")


def now() -> str:
    return datetime.now(UTC).isoformat()


def read_receipt(path: Path) -> dict[str, Any]:
    if path.is_symlink() or path.stat().st_size > 65536:
        raise ValueError("invalid backup receipt")
    value = json.loads(path.read_text())
    if not isinstance(value, dict) or value.get("schema") != 1:
        raise ValueError("invalid backup receipt schema")
    return value


def publish(job: str, *, ok: bool, evidence: dict | None = None,
            directory: Path = DEFAULT_DIR) -> None:
    if not SAFE_JOB.fullmatch(job):
        raise ValueError("invalid backup job")
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o755)
    target = directory / f"{job}.json"
    try:
        previous = read_receipt(target).get("last_success")
    except (OSError, ValueError):
        previous = None
    receipt = {"schema": 1, "job": job, "attempt_at": now(),
               "status": "success" if ok else "failed", "last_success": previous}
    if ok:
        if not evidence:
            raise ValueError("successful backup requires evidence")
        receipt["last_success"] = {"recorded_at": now(), **evidence}
    fd, name = tempfile.mkstemp(prefix=f".{job}-", dir=directory)
    try:
        with os.fdopen(fd, "w") as output:
            os.fchmod(output.fileno(), 0o644)  # Receipts must contain no credentials.
            json.dump(receipt, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, target)
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        Path(name).unlink(missing_ok=True)


def snapshot_evidence(manifest: dict, collection: str) -> dict:
    checksum = manifest.get("download_sha256")
    if (manifest.get("collection") != collection or not isinstance(checksum, str)
            or not re.fullmatch(r"[0-9a-f]{64}", checksum)
            or manifest.get("clouddrive2_sha256") != checksum
            or manifest.get("qdrant_checksum") != checksum
            or not str(manifest.get("snapshot_name", "")).endswith(".snapshot")):
        raise ValueError("unverified snapshot manifest")
    stamp = str(manifest["verified_at_beijing"])
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if parsed.tzinfo is None or (parsed - datetime.now(UTC)).total_seconds() > 300:
        raise ValueError("invalid verification timestamp")
    return {"verified_at": stamp, "snapshot": manifest["snapshot_name"],
            "sha256": checksum, "bytes": int(manifest["actual_size"]),
            "checksum_verified": True, "storage": "clouddrive-mounted-cloud"}


def load_status(directory: Path, jobs: tuple[str, ...], *, max_age: int = 129600) -> dict:
    results = {}
    for job in jobs:
        try:
            if not SAFE_JOB.fullmatch(job):
                raise ValueError("invalid job")
            receipt = read_receipt(directory / f"{job}.json")
            if receipt.get("job") != job:
                raise ValueError("job mismatch")
            evidence = receipt.get("last_success") or {}
            if not isinstance(evidence, dict) or not isinstance(evidence.get("collections", {}), dict):
                raise ValueError("invalid backup evidence")
            entries = list(evidence.get("collections", {}).values())
            entries.extend(evidence.get("checks", {}).values())
            if evidence.get("assets"):
                entries.append(evidence["assets"])
            stamps = [datetime.fromisoformat(item["verified_at"].replace("Z", "+00:00"))
                      for item in entries]
            age = max((datetime.now(UTC) - stamp).total_seconds() for stamp in stamps)
            fresh = (all(-300 <= (datetime.now(UTC) - stamp).total_seconds() <= max_age for stamp in stamps)
                     and all(item.get("checksum_verified") or item.get("check_passed") for item in entries))
            results[job] = {**receipt, "fresh": fresh, "age_seconds": max(0, round(age)),
                            "healthy": receipt["status"] == "success" and fresh}
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            results[job] = {"status": "missing_or_invalid", "fresh": False, "healthy": False}
    return {"configured": bool(jobs), "healthy": all(row["healthy"] for row in results.values())
            if jobs else None, "max_age_seconds": max_age, "jobs": results}
