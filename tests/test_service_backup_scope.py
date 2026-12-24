import hashlib
import io
import json
import tarfile

import pytest

from memorybridge.upload_scope import UploadScopeBlocked
from scripts import memorybridge_service_backup as service


def policy(tmp_path, *, count=2):
    data = json.dumps({"schema": 1, "collection": "memorybridge_raw", "allowed_transcript_points": {
        f"approved-{i}": hashlib.sha256(str(i).encode()).hexdigest() for i in range(count)
    }}).encode()
    path = tmp_path / "policy.json"
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    return path, data, digest


def test_fixed_policy_is_in_config_inventory():
    assert service.SCOPE_POLICY_FILE in service.CONFIG_FILES
    assert not any("recovery/identity" in value for value in service.CONFIG_FILES)


def test_policy_snapshot_captures_exact_pinned_bytes(tmp_path):
    path, data, digest = policy(tmp_path)
    captured, evidence = service.policy_snapshot(path, digest)
    assert captured == data
    assert evidence == {"member": service.SCOPE_POLICY_MEMBER, "sha256": digest, "bytes": len(data),
                        "schema": 1, "collection": "memorybridge_raw", "approved_transcript_points": 2}
    actual = service.verify_scope_policy({service.SCOPE_POLICY_MEMBER: data},
                                         {"schema": 2, "upload_scope_policy": evidence}, tmp_path)
    assert actual == evidence


@pytest.mark.parametrize("corruption", ["content", "hash", "count", "bytes", "member", "collection"])
def test_archived_policy_hash_and_scope_are_verified(tmp_path, corruption):
    path, data, digest = policy(tmp_path)
    _, evidence = service.policy_snapshot(path, digest)
    if corruption == "content":
        data += b" "
    elif corruption == "hash":
        evidence["sha256"] = "0" * 64
    elif corruption in ("count", "bytes"):
        evidence["approved_transcript_points" if corruption == "count" else "bytes"] += 1
    else:
        evidence[corruption] = "not-the-approved-value"
    with pytest.raises((ValueError, UploadScopeBlocked)):
        service.verify_scope_policy({service.SCOPE_POLICY_MEMBER: data},
                                    {"schema": 2, "upload_scope_policy": evidence}, tmp_path)


def test_legacy_package_without_policy_is_explicitly_unverified(tmp_path):
    assert service.verify_scope_policy({}, {"schema": 1}, tmp_path) is None


@pytest.mark.parametrize("description,contents", [
    ({"schema": 2}, {}),
    ({"schema": 1}, {service.SCOPE_POLICY_MEMBER: b"{}"}),
    ({"schema": 1, "upload_scope_policy": {}}, {}),
    ({"schema": 2, "upload_scope_policy": {}}, {}),
])
def test_policy_evidence_cannot_be_downgraded_or_omitted(tmp_path, description, contents):
    with pytest.raises(ValueError):
        service.verify_scope_policy(contents, description, tmp_path)


def test_configured_policy_requires_pin_and_exact_path(tmp_path, monkeypatch):
    path, data, digest = policy(tmp_path)
    monkeypatch.setattr(service, "SCOPE_POLICY_FILE", str(path))
    monkeypatch.setenv("MEMORYBRIDGE_BACKUP_UPLOAD_SCOPE_POLICY", str(path))
    monkeypatch.delenv("MEMORYBRIDGE_BACKUP_UPLOAD_SCOPE_POLICY_SHA256", raising=False)
    with pytest.raises(UploadScopeBlocked):
        service.configured_policy_snapshot()
    monkeypatch.setenv("MEMORYBRIDGE_BACKUP_UPLOAD_SCOPE_POLICY_SHA256", digest)
    assert service.configured_policy_snapshot()[0] == data
    monkeypatch.setenv("MEMORYBRIDGE_BACKUP_UPLOAD_SCOPE_POLICY", str(path) + "-unexpected")
    with pytest.raises(ValueError):
        service.configured_policy_snapshot()


def test_changed_policy_during_read_fails_closed(tmp_path, monkeypatch):
    path, data, digest = policy(tmp_path)
    read_policy = service.read_policy

    def mutate_after_validate(file, expected):
        allowed = read_policy(file, expected)
        path.write_bytes(data + b" ")
        return allowed

    monkeypatch.setattr(service, "read_policy", mutate_after_validate)
    with pytest.raises(ValueError, match="changed"):
        service.policy_snapshot(path, digest)


def test_verify_archive_rejects_policy_before_secret_restoration(tmp_path, monkeypatch):
    path = tmp_path / "bad.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        data = json.dumps({"schema": 2, "upload_scope_policy": {}}).encode()
        item = tarfile.TarInfo("manifest.json")
        item.size = len(data)
        archive.addfile(item, io.BytesIO(data))
    monkeypatch.setattr(service, "validate_vault", lambda *args: pytest.fail("must not access secrets"))
    with pytest.raises(ValueError, match="scope policy"):
        service.verify_archive(path, tmp_path)
    assert not (tmp_path / "restored.key").exists()
