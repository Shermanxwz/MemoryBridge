"""Small, local, non-secret receipts for externally managed cloud backups.

The MCP request path never accesses a network filesystem or Docker. Backup jobs
publish receipts only after verification; failed attempts preserve last-good
evidence but immediately turn health red. Files are atomic and job-specific.
"""
from __future__ import annotations

import json
import os
import re
import stat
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
    if evidence is not None:
        receipt["attempt_evidence"] = evidence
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
            or manifest.get("qdrant_checksum") != checksum
            or not str(manifest.get("snapshot_name", "")).endswith(".snapshot")
            or Path(str(manifest.get("snapshot_name", ""))).name != manifest.get("snapshot_name")
            or type(manifest.get("actual_size")) is not int or manifest["actual_size"] <= 0
            or ("qdrant_reported_size" in manifest and
                (type(manifest["qdrant_reported_size"]) is not int
                 or manifest["qdrant_reported_size"] != manifest["actual_size"]))):
        raise ValueError("unverified snapshot manifest")
    encrypted = manifest.get("encryption")
    artifact_evidence = {}
    if encrypted is not None:
        artifact = manifest.get("artifact_name")
        artifact_checksum = manifest.get("artifact_sha256")
        if (manifest.get("schema") != 3 or not isinstance(encrypted, dict)
                or encrypted.get("format") != "age" or encrypted.get("readback_decrypted") is not True
                or artifact != manifest["snapshot_name"] + ".age"
                or not isinstance(artifact_checksum, str)
                or not re.fullmatch(r"[0-9a-f]{64}", artifact_checksum)
                or manifest.get("clouddrive2_sha256") != artifact_checksum
                or type(manifest.get("artifact_size")) is not int or manifest["artifact_size"] <= 0
                or encrypted.get("plaintext_sha256") != checksum
                or type(encrypted.get("plaintext_size")) is not int
                or encrypted["plaintext_size"] != manifest["actual_size"]
                or not isinstance(encrypted.get("recipient_fingerprint"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", encrypted["recipient_fingerprint"])):
            raise ValueError("unverified encrypted snapshot manifest")
        artifact_evidence = {"artifact": artifact, "artifact_sha256": artifact_checksum,
                             "artifact_bytes": manifest["artifact_size"], "encryption": "age",
                             "decrypted_readback_verified": True}
    elif (manifest.get("schema") == 3 or any(key in manifest for key in
            ("artifact_name", "artifact_sha256", "artifact_size"))
            or manifest.get("clouddrive2_sha256") != checksum):
        raise ValueError("unverified plaintext snapshot manifest")
    scope = manifest.get("upload_scope")
    if scope is not None:
        if (encrypted is None or not isinstance(scope, dict) or scope.get("check_passed") is not True
                or scope.get("snapshot_sha256") != checksum
                or scope.get("verification_scope") != "isolated_snapshot_allowlist"
                or not isinstance(scope.get("policy_sha256"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", scope["policy_sha256"])):
            raise ValueError("unverified snapshot upload scope")
        artifact_evidence["upload_scope"] = {
            key: scope[key] for key in ("check_passed", "snapshot_sha256", "policy_sha256", "verification_scope")}
    stamp = str(manifest["verified_at_beijing"])
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if parsed.tzinfo is None or (parsed - datetime.now(UTC)).total_seconds() > 300:
        raise ValueError("invalid verification timestamp")
    return {"verified_at": stamp, "snapshot": manifest["snapshot_name"],
            "sha256": checksum, "bytes": int(manifest["actual_size"]),
            "checksum_verified": True, "storage": "clouddrive-mounted-cloud",
            "verification_scope": "mounted-readback-only",
            "provider_persistence_verified": False, **artifact_evidence}


def _source_reference_health(root: Path, total: int, *, limit: int = 256) -> dict:
    """Bounded metadata-only diagnosis; never return paths or transcript contents."""
    result = {"available": 0, "missing": 0, "unreadable": 0, "invalid": 0,
              "examined": 0, "total": total, "complete": False}
    try:
        jobs = sorted((root / "transcript-jobs").glob("*.json"))[:limit]
        for path in jobs:
            result["examined"] += 1
            try:
                descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(descriptor, "rb") as source:
                    info = os.fstat(source.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
                        result["invalid"] += 1
                        continue
                    job = json.loads(source.read(65537))
                value = job.get("path") if isinstance(job, dict) else None
                if not isinstance(value, str) or not value.startswith("/") or "\x00" in value:
                    result["invalid"] += 1
                    continue
                try:
                    meta = Path(value).stat()
                    result["available" if stat.S_ISREG(meta.st_mode) else "invalid"] += 1
                except FileNotFoundError:
                    result["missing"] += 1
                except OSError:
                    result["unreadable"] += 1
            except (ValueError, TypeError, OSError):
                result["invalid"] += 1
    except OSError:
        return result
    result["complete"] = result["examined"] == total
    return result


def observe_capture(root: Path) -> dict:
    """Observe queue health, not a capture barrier or proof of protected bytes.

    References do not contain the source transcript. Even a preserved queue is
    not proof that the referenced source exists or that it has been backed up.
    Counts are live observations and can race writers, so zero is never promoted
    to an end-to-end capture-complete assertion.
    """
    counts: dict[str, int] = {}
    try:
        for name in ("pending", "transcript-jobs", "failed"):
            directory = root / name
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError("missing or unsafe spool directory")
            counts[name] = sum(1 for path in directory.iterdir() if path.name.endswith(".json"))
    except (OSError, ValueError):
        return {"verified_at": now(), "check_passed": False, "state": "unknown",
                "capture_complete": False, "unresolved_queue_protected": False}
    drained = not any(counts.values())
    source_health = _source_reference_health(root, counts["transcript-jobs"])
    reason = None
    if not drained:
        reason = ("missing_transcript_sources" if source_health["complete"]
                  and source_health["missing"] == counts["transcript-jobs"] > 0
                  and not counts["pending"] and not counts["failed"] else "mixed_or_unresolved_backlog")
    return {"verified_at": now(), "check_passed": drained,
            "state": "observed_empty" if drained else "backlog",
            "backlog_reason": reason, "source_reference_health": source_health,
            "counts": counts, "capture_complete": False,
            "unresolved_queue_protected": False,
            "observation_scope": "non_atomic_queue_counts_only"}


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
            checks = evidence.get("checks", {})
            if not isinstance(checks, dict):
                raise ValueError("invalid checks evidence")
            # Capture is included in checks for compatibility with older readers,
            # which must fail closed. New readers expose source durability and
            # capture health independently without pretending capture is done.
            entries.extend(item for key, item in checks.items()
                           if not (job == "memorybridge" and key == "capture"))
            if evidence.get("assets"):
                entries.append(evidence["assets"])
            if not entries or not all(isinstance(item, dict) for item in entries):
                raise ValueError("missing backup evidence")
            stamps = [datetime.fromisoformat(item["verified_at"].replace("Z", "+00:00"))
                      for item in entries]
            age = max((datetime.now(UTC) - stamp).total_seconds() for stamp in stamps)
            fresh = (all(-300 <= (datetime.now(UTC) - stamp).total_seconds() <= max_age for stamp in stamps)
                     and all(item.get("checksum_verified") is True or item.get("check_passed") is True
                             for item in entries))
            source_healthy = receipt["status"] == "success" and fresh
            capture = evidence.get("capture", checks.get("capture"))
            capture_healthy = None
            if job == "memorybridge":
                capture_healthy = False
                if isinstance(capture, dict) and capture.get("check_passed") is True:
                    stamp = datetime.fromisoformat(capture["verified_at"].replace("Z", "+00:00"))
                    capture_healthy = -300 <= (datetime.now(UTC) - stamp).total_seconds() <= max_age
            results[job] = {**receipt, "fresh": fresh, "age_seconds": max(0, round(age)),
                            "source_backup_healthy": source_healthy,
                            "capture_healthy": capture_healthy,
                            "capture_complete": False,
                            "healthy": source_healthy and capture_healthy is not False}
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            results[job] = {"status": "missing_or_invalid", "fresh": False, "healthy": False}
    return {"configured": bool(jobs), "healthy": all(row["healthy"] for row in results.values())
            if jobs else None,
            "source_backups_healthy": all(row.get("source_backup_healthy") is True for row in results.values())
            if jobs else None,
            "capture_healthy": results.get("memorybridge", {}).get("capture_healthy"),
            "max_age_seconds": max_age, "jobs": results}
