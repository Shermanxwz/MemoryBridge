import json
from datetime import UTC, datetime, timedelta

import pytest

from memorybridge.backup_status import load_status, observe_capture, publish, snapshot_evidence


def evidence(age=0):
    return {"collections": {"memorybridge_raw": {
        "verified_at": (datetime.now(UTC) - timedelta(seconds=age)).isoformat(),
        "checksum_verified": True, "sha256": "a" * 64,
    }}, "checks": {"capture": {"verified_at": datetime.now(UTC).isoformat(), "check_passed": True}}}


def test_backup_receipt_failure_preserves_last_good_but_is_unhealthy(tmp_path):
    publish("memorybridge", ok=True, evidence=evidence(), directory=tmp_path)
    assert load_status(tmp_path, ("memorybridge",))["healthy"] is True
    publish("memorybridge", ok=False, directory=tmp_path)
    status = load_status(tmp_path, ("memorybridge",))
    assert status["healthy"] is False
    assert status["jobs"]["memorybridge"]["last_success"]["collections"]


@pytest.mark.parametrize("age", [200000, -600])
def test_backup_receipt_stale_or_future_is_not_healthy(tmp_path, age):
    publish("memorybridge", ok=True, evidence=evidence(age), directory=tmp_path)
    assert load_status(tmp_path, ("memorybridge",))["healthy"] is False


def test_missing_invalid_and_disabled_status(tmp_path):
    assert load_status(tmp_path, ())["healthy"] is None
    assert load_status(tmp_path, ("memorybridge",))["healthy"] is False
    (tmp_path / "memorybridge.json").write_text(json.dumps({"schema": 1, "last_success": ["bad"]}))
    assert load_status(tmp_path, ("memorybridge",))["healthy"] is False
    with pytest.raises(ValueError):
        publish("../escape", ok=False, directory=tmp_path)


def test_snapshot_manifest_requires_matching_hashes_and_collection():
    manifest = {"collection": "raw", "snapshot_name": "raw.snapshot", "actual_size": 10,
                "download_sha256": "a" * 64, "clouddrive2_sha256": "a" * 64,
                "qdrant_checksum": "a" * 64, "verified_at_beijing": datetime.now(UTC).isoformat()}
    assert snapshot_evidence(manifest, "raw")["checksum_verified"]
    manifest["clouddrive2_sha256"] = "b" * 64
    with pytest.raises(ValueError):
        snapshot_evidence(manifest, "raw")


def test_source_freshness_is_not_conflated_with_capture_backlog(tmp_path):
    value = evidence()
    value["checks"]["capture"]["check_passed"] = False
    publish("memorybridge", ok=True, evidence=value, directory=tmp_path)
    result = load_status(tmp_path, ("memorybridge",))
    assert result["source_backups_healthy"] is True
    assert result["capture_healthy"] is False
    assert result["healthy"] is False
    assert result["jobs"]["memorybridge"]["fresh"] is True


def test_capture_diagnoses_missing_source_without_mutation_or_disclosure(tmp_path):
    for name in ("pending", "transcript-jobs", "failed"):
        (tmp_path / name).mkdir()
    job = tmp_path / "transcript-jobs" / "job.json"
    raw = json.dumps({"path": str(tmp_path / "private-session.jsonl")}).encode()
    job.write_bytes(raw)
    result = observe_capture(tmp_path)
    assert result["backlog_reason"] == "missing_transcript_sources"
    assert result["source_reference_health"]["missing"] == 1
    assert result["check_passed"] is False
    assert result["capture_complete"] is False
    assert job.read_bytes() == raw
    assert "private-session" not in json.dumps(result)


def test_capture_source_probe_is_bounded_and_symlinks_are_not_followed(tmp_path):
    for name in ("pending", "transcript-jobs", "failed"):
        (tmp_path / name).mkdir()
    secret = tmp_path / "private.json"
    secret.write_text('{"path":"/private-source"}')
    (tmp_path / "transcript-jobs" / "000.json").symlink_to(secret)
    for index in range(270):
        (tmp_path / "transcript-jobs" / f"job-{index:03d}.json").write_text('{}')
    result = observe_capture(tmp_path)
    assert result["source_reference_health"]["examined"] == 256
    assert result["source_reference_health"]["complete"] is False
    assert result["source_reference_health"]["invalid"] == 256
    assert result["check_passed"] is False
    assert secret.read_text() == '{"path":"/private-source"}'
