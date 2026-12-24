import asyncio
import io
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
from mcp.server import MCPServer

from memorybridge import adapters
from memorybridge.adapters import claude_code_hook_main
from memorybridge.config import Settings, _client_token
from memorybridge.lexical import lexical_rank, tokens
from memorybridge.models import MemoryPut, next_time_ns
from memorybridge.server import build_server, transport_security
from memorybridge.spool import LocalSpool


def test_deterministic_idempotency_id():
    a = MemoryPut(content="x", source_agent="codex", session_id="s", idempotency_key="k")
    b = MemoryPut(content="different", source_agent="codex", session_id="s", idempotency_key="k")
    assert a.deterministic_id() == b.deterministic_id()


def test_sequence_strictly_increases():
    assert next_time_ns(10**30) == 10**30 + 1


def test_lexical_identifier_boost():
    docs = [
        ("1", "set MEMORY_OS_TOKEN in config.toml", "c", {}),
        ("2", "general memory configuration notes", "c", {}),
    ]
    hits = lexical_rank("MEMORY_OS_TOKEN", docs, limit=2)
    assert hits and hits[0].id == "1"


def test_cjk_tokens_have_bigrams():
    assert "记忆" in tokens("记忆索引")


def test_spool_is_idempotent(tmp_path: Path):
    spool = LocalSpool(tmp_path)
    item = MemoryPut(content="hello", source_agent="codex", idempotency_key="same")
    p1 = spool.put(item)
    p2 = spool.put(item)
    assert p1 == p2
    assert len(spool.pending_paths()) == 1


def test_spool_is_owner_only(tmp_path: Path):
    spool = LocalSpool(tmp_path)
    assert stat.S_IMODE(spool.root.stat().st_mode) == 0o700
    assert stat.S_IMODE(spool.pending.stat().st_mode) == 0o700
    assert stat.S_IMODE(spool.sent.stat().st_mode) == 0o700

    pending = spool.put(MemoryPut(content="private", idempotency_key="private"))
    assert stat.S_IMODE(pending.stat().st_mode) == 0o600
    spool.mark_sent(pending)
    assert stat.S_IMODE((spool.sent / pending.name).stat().st_mode) == 0o600

    job = spool.queue_transcript(agent="codex", path=tmp_path / "transcript.jsonl", session_id="s")
    assert stat.S_IMODE(job.stat().st_mode) == 0o600


def test_client_token_file_requires_owner_only(tmp_path: Path, monkeypatch):
    token_file = tmp_path / "memorybridge.token"
    token_file.write_text("device-token\n", encoding="utf-8")
    monkeypatch.delenv("MEMORYBRIDGE_MCP_TOKEN", raising=False)
    monkeypatch.setenv("MEMORYBRIDGE_MCP_TOKEN_FILE", str(token_file))
    token_file.chmod(0o600)
    assert _client_token() == "device-token"
    token_file.chmod(0o644)
    assert _client_token() == ""


def test_codex_app_server_wrapper_exports_token(tmp_path: Path):
    token_file = tmp_path / "memorybridge.token"
    token_file.write_text("device-token\n", encoding="utf-8")
    token_file.chmod(0o600)
    fake_codex = tmp_path / "codex"
    fake_codex.write_text(
        '#!/bin/sh\n[ "$MEMORYBRIDGE_MCP_TOKEN" = "device-token" ]\n[ "$1" = "app-server" ]\n',
        encoding="utf-8",
    )
    fake_codex.chmod(0o700)
    wrapper = Path(__file__).parents[1] / "scripts/memorybridge_codex_app_server.sh"
    environment = os.environ.copy()
    environment.update(
        {
            "HOME": str(tmp_path),
            "MEMORYBRIDGE_MCP_TOKEN_FILE": str(token_file),
            "MEMORYBRIDGE_CODEX_BIN": str(fake_codex),
        }
    )
    result = subprocess.run(
        ["sh", str(wrapper), "app-server"],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_transcript_job_is_small_and_replaceable(tmp_path: Path):
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("x" * 100000, encoding="utf-8")
    spool = LocalSpool(tmp_path / "spool")
    job1 = spool.queue_transcript(agent="codex", path=transcript, session_id="s")
    job2 = spool.queue_transcript(agent="codex", path=transcript, session_id="s")
    assert job1 == job2
    assert job1.stat().st_size < 4096
    assert len(spool.transcript_job_paths()) == 1


def test_server_constructs_with_declared_mcp_sdk():
    server = build_server(Settings())
    try:
        assert isinstance(server, MCPServer)
    finally:
        asyncio.run(server._memorybridge_service.close())


def test_server_allows_configured_reverse_proxy_host_only():
    settings = Settings(public_mcp_url="https://memory.example.com/memorybridge/mcp")
    security = transport_security(settings)
    assert "memory.example.com" in security.allowed_hosts
    assert "127.0.0.1" in security.allowed_hosts
    assert "untrusted.example.com" not in security.allowed_hosts


def _run_claude_hook(monkeypatch: pytest.MonkeyPatch, spool_dir: Path, payload) -> None:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr(adapters, "Settings", lambda: Settings(spool_dir=spool_dir))
    monkeypatch.setattr("sys.stdin", io.StringIO(raw))
    claude_code_hook_main()


def _pending_records(spool_dir: Path) -> list[dict]:
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted((spool_dir / "pending").glob("*.json"))]


def test_claude_hook_captures_user_and_assistant_turns(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    spool_dir = tmp_path / "spool"
    base = {"session_id": "s1", "prompt_id": "p1", "cwd": "/work", "permission_mode": "default"}
    _run_claude_hook(
        monkeypatch,
        spool_dir,
        {**base, "hook_event_name": "UserPromptSubmit", "prompt": "hello", "source": "sdk"},
    )
    _run_claude_hook(
        monkeypatch,
        spool_dir,
        {**base, "hook_event_name": "Stop", "last_assistant_message": "hi there", "stop_hook_active": False},
    )
    # Replaying the same hook payloads must not create duplicates.
    _run_claude_hook(
        monkeypatch,
        spool_dir,
        {**base, "hook_event_name": "UserPromptSubmit", "prompt": "hello", "source": "sdk"},
    )

    records = {record["role"]: record for record in _pending_records(spool_dir)}
    assert set(records) == {"user", "assistant"}
    user = records["user"]
    assert user["source_agent"] == "claude-code"
    assert user["content"] == "hello"
    assert user["session_id"] == "s1"
    assert user["idempotency_key"] == "claude-code:s1:p1:user"
    assert user["metadata"]["prompt_id"] == "p1"
    assert user["metadata"]["cwd"] == "/work"
    assert user["metadata"]["permission_mode"] == "default"
    assert user["metadata"]["hook_event_name"] == "UserPromptSubmit"
    assert user["metadata"]["source"] == "sdk"
    assert records["assistant"]["idempotency_key"] == "claude-code:s1:p1:assistant"
    assert records["assistant"]["content"] == "hi there"
    assert len(_pending_records(spool_dir)) == 2


@pytest.mark.parametrize("source", ["loop_wakeup", "schedule_wakeup", "poll_event", "system"])
def test_claude_hook_skips_automatic_prompt_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source):
    spool_dir = tmp_path / "spool"
    _run_claude_hook(
        monkeypatch,
        spool_dir,
        {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "auto", "source": source},
    )
    assert _pending_records(spool_dir) == []


@pytest.mark.parametrize(
    "prompt",
    [
        "<task-notification>\n<task-id>t1</task-id>\n<status>completed</status>\n</task-notification>",
        "\n  <task-notification><task-id>t1</task-id></task-notification>",
    ],
)
def test_claude_hook_skips_task_notification_prompts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, prompt: str
):
    spool_dir = tmp_path / "spool"
    _run_claude_hook(
        monkeypatch,
        spool_dir,
        {"hook_event_name": "UserPromptSubmit", "session_id": "s4", "prompt": prompt},
    )
    assert _pending_records(spool_dir) == []
    # A human prompt that only mentions the tag mid-text is still captured.
    human_prompt = "why did <task-notification> appear?"
    _run_claude_hook(
        monkeypatch,
        spool_dir,
        {"hook_event_name": "UserPromptSubmit", "session_id": "s4", "prompt": human_prompt},
    )
    assert [record["content"] for record in _pending_records(spool_dir)] == [human_prompt]


@pytest.mark.parametrize("source", [None, "user", "sdk"])
def test_claude_hook_captures_human_and_sdk_prompts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source):
    spool_dir = tmp_path / "spool"
    payload = {"hook_event_name": "UserPromptSubmit", "session_id": "s1", "prompt": "do it"}
    if source is not None:
        payload["source"] = source
    _run_claude_hook(monkeypatch, spool_dir, payload)
    records = _pending_records(spool_dir)
    assert len(records) == 1
    assert records[0]["content"] == "do it"


def test_claude_hook_idempotency_key_falls_back_to_content_hash(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from memorybridge.models import content_hash

    spool_dir = tmp_path / "spool"
    _run_claude_hook(
        monkeypatch,
        spool_dir,
        {"hook_event_name": "UserPromptSubmit", "session_id": "s2", "prompt": "no id here"},
    )
    _run_claude_hook(
        monkeypatch,
        spool_dir,
        {"hook_event_name": "Stop", "session_id": "s2", "last_assistant_message": "reply"},
    )
    records = {record["role"]: record for record in _pending_records(spool_dir)}
    digest_user = content_hash("no id here")
    digest_assistant = content_hash("reply")
    assert records["user"]["idempotency_key"] == f"claude-code:s2:{digest_user}:user"
    assert records["assistant"]["idempotency_key"] == f"claude-code:s2:{digest_assistant}:assistant"
    assert "prompt_id" not in records["user"]["metadata"]


def test_claude_session_end_queues_transcript_job(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    spool_dir = tmp_path / "spool"
    transcript = tmp_path / "session.jsonl"
    transcript.write_text('{"type":"user"}\n', encoding="utf-8")
    _run_claude_hook(
        monkeypatch,
        spool_dir,
        {
            "hook_event_name": "SessionEnd",
            "session_id": "s3",
            "reason": "other",
            "transcript_path": str(transcript),
        },
    )
    jobs = [json.loads(path.read_text(encoding="utf-8")) for path in (spool_dir / "transcript-jobs").glob("*.json")]
    assert len(jobs) == 1
    assert jobs[0]["agent"] == "claude-code"
    assert jobs[0]["path"] == str(transcript)
    assert jobs[0]["session_id"] == "s3"
    assert _pending_records(spool_dir) == []


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json {",
        "[1, 2, 3]",
        '"just a string"',
        '{"hook_event_name": "UserPromptSubmit", "prompt": 42}',
        '{"hook_event_name": "Stop", "last_assistant_message": null}',
        '{"hook_event_name": "SessionEnd", "transcript_path": 7}',
        '{"hook_event_name": "PreToolUse"}',
    ],
)
def test_claude_hook_never_raises_on_bad_input(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str):
    spool_dir = tmp_path / "spool"
    _run_claude_hook(monkeypatch, spool_dir, raw)
    assert _pending_records(spool_dir) == []


def test_claude_hook_never_raises_when_spool_is_unavailable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    def broken_settings():
        raise RuntimeError("boom")

    monkeypatch.setattr(adapters, "Settings", broken_settings)
    monkeypatch.setattr("sys.stdin", io.StringIO('{"hook_event_name": "Stop", "last_assistant_message": "x"}'))
    claude_code_hook_main()
