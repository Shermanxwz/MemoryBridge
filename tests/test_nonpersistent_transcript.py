from __future__ import annotations

import errno
import io
import json
from pathlib import Path

import pytest

from memorybridge import adapters
from memorybridge.config import Settings
from memorybridge.spool import LocalSpool

MARKER = "MEMORYBRIDGE_TRANSCRIPT_PERSISTENCE"


@pytest.fixture(autouse=True)
def isolated_marker(monkeypatch):
    monkeypatch.delenv(MARKER, raising=False)


def run_hook(monkeypatch, spool_dir, payload, *, codex=False):
    monkeypatch.setattr(adapters, "Settings", lambda: Settings(spool_dir=spool_dir))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    (adapters.codex_hook_main if codex else adapters.claude_code_hook_main)()


def session_end(transcript):
    return {
        "hook_event_name": "SessionEnd",
        "session_id": "private-session",
        "transcript_path": str(transcript),
        "cwd": "/private-project",
        "prompt": "private-prompt",
    }


def read_json(directory):
    return [json.loads(path.read_text()) for path in directory.glob("*.json")]


@pytest.mark.parametrize("marker", [None, "", "false", "0", "NONE", " none ", "persisted"])
def test_unmarked_or_unknown_marker_missing_source_still_queues(monkeypatch, tmp_path, capsys, marker):
    if marker is not None:
        monkeypatch.setenv(MARKER, marker)
    source = tmp_path / "not-yet-flushed.jsonl"
    spool_dir = tmp_path / "spool"
    run_hook(monkeypatch, spool_dir, session_end(source))
    jobs = read_json(spool_dir / "transcript-jobs")
    assert len(jobs) == 1
    assert jobs[0]["path"] == str(source)
    assert capsys.readouterr().err == ""


def test_marked_missing_source_skips_only_new_reference_with_bounded_diagnostic(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(MARKER, "none")
    spool_dir = tmp_path / "spool"
    spool = LocalSpool(spool_dir)
    source = tmp_path / "private-nonpersistent-source.jsonl"
    prior_job = spool.queue_transcript(agent="claude-code", path=source, session_id="private-session")
    prior_bytes = prior_job.read_bytes()
    unrelated = spool.queue_transcript(agent="claude-code", path=tmp_path / "old.jsonl", session_id="old")
    unrelated_bytes = unrelated.read_bytes()
    run_hook(monkeypatch, spool_dir, session_end(source))
    assert prior_job.read_bytes() == prior_bytes
    assert unrelated.read_bytes() == unrelated_bytes
    assert len(read_json(spool.transcript_jobs)) == 2
    assert read_json(spool.pending) == []
    output = capsys.readouterr()
    assert output.out == ""
    assert len(output.err.encode()) < 256
    assert len(output.err.splitlines()) == 1
    assert json.loads(output.err.removeprefix("memorybridge: ")) == {
        "event": "transcript_reference_skipped",
        "agent": "claude-code",
        "hook_event_name": "SessionEnd",
        "reason": "explicit_nonpersistent_missing_source",
    }
    assert "private" not in output.err


@pytest.mark.parametrize("source_kind", ["file", "empty", "directory", "symlink"])
def test_marked_existing_source_still_queues(monkeypatch, tmp_path, capsys, source_kind):
    monkeypatch.setenv(MARKER, "none")
    source = tmp_path / "source.jsonl"
    if source_kind == "directory":
        source.mkdir()
    elif source_kind == "symlink":
        target = tmp_path / "target.jsonl"
        target.write_text("existing source")
        source.symlink_to(target)
    else:
        source.write_text("existing source" if source_kind == "file" else "")
    spool_dir = tmp_path / "spool"
    run_hook(monkeypatch, spool_dir, session_end(source))
    assert len(read_json(spool_dir / "transcript-jobs")) == 1
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("error", [PermissionError(errno.EACCES, "private"), OSError(errno.EIO, "private")])
def test_uncertain_filesystem_result_retains_reference(monkeypatch, tmp_path, error):
    monkeypatch.setenv(MARKER, "none")
    source = tmp_path / "source.jsonl"
    real_stat = Path.stat

    def stat(path, *args, **kwargs):
        if path == source:
            raise error
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    spool_dir = tmp_path / "spool"
    run_hook(monkeypatch, spool_dir, session_end(source))
    assert len(read_json(spool_dir / "transcript-jobs")) == 1


@pytest.mark.parametrize("source", [None, "user", "sdk"])
def test_marked_prompt_and_stop_events_still_capture_idempotently(monkeypatch, tmp_path, source):
    monkeypatch.setenv(MARKER, "none")
    spool_dir = tmp_path / "spool"
    base = {"session_id": "real-chat", "prompt_id": "turn-1", "transcript_path": str(tmp_path / "missing")}
    prompt = {**base, "hook_event_name": "UserPromptSubmit", "prompt": "user content"}
    if source is not None:
        prompt["source"] = source
    stop = {**base, "hook_event_name": "Stop", "last_assistant_message": "assistant content"}
    for payload in [prompt, stop, prompt, stop]:
        run_hook(monkeypatch, spool_dir, payload)
    records = read_json(spool_dir / "pending")
    assert len(records) == 2
    assert {record["role"]: record["content"] for record in records} == {
        "user": "user content", "assistant": "assistant content",
    }


def test_opt_out_does_not_affect_codex_reconciliation(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(MARKER, "none")
    spool_dir = tmp_path / "spool"
    run_hook(monkeypatch, spool_dir, session_end(tmp_path / "missing"), codex=True)
    assert read_json(spool_dir / "transcript-jobs")[0]["agent"] == "codex"
    assert capsys.readouterr().err == ""


def test_payload_fields_never_authorize_opt_out(monkeypatch, tmp_path):
    spool_dir = tmp_path / "spool"
    payload = {**session_end(tmp_path / "missing"), "persistSession": False,
               "transcript_persistence": "none", MARKER: "none", "source": "startup"}
    run_hook(monkeypatch, spool_dir, payload)
    assert len(read_json(spool_dir / "transcript-jobs")) == 1


def test_broken_diagnostic_stream_does_not_break_hook(monkeypatch, tmp_path):
    monkeypatch.setenv(MARKER, "none")

    class BrokenStream:
        def write(self, text):
            raise OSError("closed diagnostic stream")

    monkeypatch.setattr("sys.stderr", BrokenStream())
    spool_dir = tmp_path / "spool"
    run_hook(monkeypatch, spool_dir, session_end(tmp_path / "missing"))
    assert read_json(spool_dir / "transcript-jobs") == []
