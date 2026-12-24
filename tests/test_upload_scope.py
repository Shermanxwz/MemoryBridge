from __future__ import annotations

import hashlib
import json

import pytest

from memorybridge.upload_scope import UploadScopeBlocked, enforce_scope_window, observe_scope


def policy(tmp_path, allowed=None):
    path = tmp_path / "scope.json"
    data = json.dumps({"schema": 1, "collection": "memorybridge_raw",
                       "allowed_transcript_points": allowed or {"one": "a" * 64}}).encode()
    path.write_bytes(data)
    return path, hashlib.sha256(data).hexdigest()


def point(key="one", digest="a" * 64, role="transcript", seq=1, **extra):
    return {"id": key, "payload": {"seq": seq, "content_hash": digest, "role": role,
                                    "session_id": "approved", "metadata": {}, **extra}}


def observe(tmp_path, rows, *, mutate=None, offset=None):
    path, digest = policy(tmp_path)
    if mutate:
        mutate(path)
    def api(method, route, body):
        assert "content" not in body["with_payload"]["include"]
        return {"result": {"points": rows, "next_page_offset": offset}}
    return observe_scope(api, "memorybridge_raw", path, digest)


def test_approved_transcript_and_ordinary_capture(tmp_path):
    result = observe(tmp_path, [point(), point("ordinary", role="user", seq=2)])
    assert result["check_passed"] and result["source_count"] == 2
    assert result["transcript_count"] == 1
    enforce_scope_window(result, result)


@pytest.mark.parametrize("rows", [[point("new")], [point(digest="b" * 64)],
                                  [point(digest="b" * 64, role="user")],
                                  [point("new", role="unknown", metadata={"chunk_index": 0})]])
def test_new_or_changed_transcripts_never_learn_scope(tmp_path, rows):
    result = observe(tmp_path, rows)
    assert not result["check_passed"] and result["unapproved_count"] == 1
    with pytest.raises(UploadScopeBlocked, match="unapproved_full_transcript"):
        enforce_scope_window(result, result)


@pytest.mark.parametrize("mutation", [lambda p: p.unlink(), lambda p: p.write_text("{}"),
                                     lambda p: p.write_text(p.read_text() + " ")])
def test_missing_invalid_tampered_policy_fails_closed(tmp_path, mutation):
    result = observe(tmp_path, [point()], mutate=mutation)
    assert not result["check_passed"]
    assert result["reason"] == "upload_scope_policy_missing_invalid_or_changed"


def test_no_pinned_policy_digest_fails_closed(tmp_path):
    path, _ = policy(tmp_path)
    result = observe_scope(lambda *a: None, "memorybridge_raw", path, "")
    assert result["reason"] == "upload_scope_policy_digest_required"


@pytest.mark.parametrize("rows", [[point(), point()], [point(seq=True)],
                                  [point(metadata="invalid")], [point(digest="invalid")]])
def test_invalid_source_observation_fails_closed(tmp_path, rows):
    assert not observe(tmp_path, rows)["check_passed"]


def test_pagination_loop_fails_closed(tmp_path):
    assert not observe(tmp_path, [point()], offset="loop")["check_passed"]


def test_sequence_or_source_change_blocks_nonatomic_window(tmp_path):
    first = observe(tmp_path, [point()])
    later = observe(tmp_path, [point(seq=2)])
    assert first["check_passed"] and later["check_passed"]
    with pytest.raises(UploadScopeBlocked, match="changed_during_snapshot"):
        enforce_scope_window(first, later)


def test_provider_error_is_sanitized(tmp_path):
    path, digest = policy(tmp_path)
    def api(*args):
        raise RuntimeError("private response content")
    result = observe_scope(api, "memorybridge_raw", path, digest)
    assert result == {"check_passed": False, "reason": "upload_scope_observation_failed"}
