"""Standing workspace consent never becomes unrestricted transcript export."""
import hashlib
import json
import os
import stat
import uuid

import pytest

from memorybridge import upload_scope as scope
from scripts import memorybridge_service_backup as service


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    projects = tmp_path / "projects"
    projects.mkdir()
    workspace = "/srv/claude-workspaces"
    folder = projects / "-srv-claude-workspaces"
    folder.mkdir()
    session = str(uuid.uuid4())
    source = folder / (session + ".jsonl")
    source.write_text(json.dumps({"type": "user", "cwd": workspace, "sessionId": session}) + "\n")
    source.chmod(0o600)
    rule = {"source_agent": "claude-code", "source_device": "test-host",
            "projects_root": str(projects), "workspace_root": workspace, "owner_uids": [os.geteuid()]}
    document = {"schema": 2, "collection": "memorybridge_raw", "allowed_transcript_points": {"pinned": "a" * 64},
                "persistent_transcript_rules": [rule]}
    point = {"id": "new", "payload": {"seq": 2, "content_hash": "b" * 64, "role": "transcript",
             "source_agent": "claude-code", "source_device": "test-host", "session_id": session,
             "metadata": {"source_file": source.name, "chunk_index": 0, "chunk_count": 1}}}

    # Portable fixture boundary: pytest's /tmp ancestor is deliberately writable.
    def safe_directory(path, owners):
        assert path.is_relative_to(tmp_path)
        for directory in (path, *path.parents):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid not in owners or info.st_mode & 0o022:
                return False
            if directory == tmp_path:
                return True
        return False
    monkeypatch.setattr(scope, "_safe_directory", safe_directory)

    def observe():
        path = tmp_path / "policy.json"
        data = json.dumps(document).encode()
        path.write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        def api(*args):
            assert "content" not in args[2]["with_payload"]["include"]
            return {"result": {"points": [point], "next_page_offset": None}}
        return scope.observe_scope(api, "memorybridge_raw", path, digest)
    return document, point, source, observe


def test_new_persisted_session_and_continuation_are_covered(fixture):
    _, point, _, observe = fixture
    assert observe()["check_passed"]
    point["id"] = "next-chunk"
    point["payload"]["metadata"].update(chunk_index=7, chunk_count=8)
    point["payload"]["content_hash"] = "c" * 64
    assert observe()["check_passed"]


@pytest.mark.parametrize("field,value", [("source_agent", "other"), ("source_device", "other"),
                                        ("role", "user"), ("session_id", "../other")])
def test_wrong_origin_or_session_is_blocked(fixture, field, value):
    _, point, _, observe = fixture
    point["payload"][field] = value
    assert not observe()["check_passed"]


@pytest.mark.parametrize("field,value", [("source_file", "other.jsonl"), ("chunk_index", -1),
                                        ("chunk_count", True), ("chunk_index", 1)])
def test_invalid_chunk_metadata_is_blocked(fixture, field, value):
    _, point, _, observe = fixture
    point["payload"]["metadata"][field] = value
    assert not observe()["check_passed"]


@pytest.mark.parametrize("case", ["missing", "symlink", "directory", "writable", "wrong-cwd",
                                 "wrong-session", "invalid-json", "no-header", "unsafe-parent"])
def test_missing_or_unsafe_real_source_is_blocked(fixture, case):
    _, _, source, observe = fixture
    original = source.read_bytes()
    if case in {"missing", "symlink", "directory"}:
        source.unlink()
        if case == "symlink":
            other = source.parent / "other"
            other.write_bytes(original)
            source.symlink_to(other)
        elif case == "directory":
            source.mkdir()
    elif case == "writable":
        source.chmod(0o666)
    elif case == "unsafe-parent":
        source.parent.chmod(0o777)
    elif case == "wrong-cwd":
        source.write_text(original.decode().replace("/srv/claude-workspaces", "/opt/codex-monitor"))
    elif case == "wrong-session":
        row = json.loads(original)
        row["sessionId"] = str(uuid.uuid4())
        source.write_text(json.dumps(row) + "\n")
    else:
        source.write_bytes(b"bad\n" if case == "invalid-json" else b"{}\n")
    assert not observe()["check_passed"]


def test_exact_grants_do_not_allow_changed_hash(fixture):
    _, point, _, observe = fixture
    point["id"] = "pinned"
    assert not observe()["check_passed"]
    point["payload"]["content_hash"] = "a" * 64
    assert observe()["check_passed"]


@pytest.mark.parametrize("case", ["empty", "broad-root", "agent", "uid", "extra-field", "schema1"])
def test_invalid_standing_policy_fails_closed(fixture, case):
    doc, _, _, observe = fixture
    rule = doc["persistent_transcript_rules"][0]
    if case == "empty":
        doc["persistent_transcript_rules"] = []
    elif case == "broad-root":
        rule["workspace_root"] = "/"
    elif case == "agent":
        rule["source_agent"] = "*"
    elif case == "uid":
        rule["owner_uids"] = [True]
    elif case == "extra-field":
        rule["unknown"] = True
    else:
        doc["schema"] = 1
    assert observe()["reason"] == "upload_scope_policy_missing_invalid_or_changed"


def test_service_archive_preserves_standing_scope_evidence(fixture):
    doc, _, source, _ = fixture
    path = source.parent / "policy.json"
    raw = json.dumps(doc).encode()
    path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    captured, evidence = service.policy_snapshot(path, digest)
    assert captured == raw and evidence["schema"] == 2
    assert evidence["persistent_transcript_rules"] == doc["persistent_transcript_rules"]
    assert service.verify_scope_policy({service.SCOPE_POLICY_MEMBER: raw},
                                      {"schema": 2, "upload_scope_policy": evidence}, source.parent) == evidence
