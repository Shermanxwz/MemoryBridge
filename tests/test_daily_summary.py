from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from memorybridge.config import Settings
from memorybridge.daily_summary import (
    CompletionCheckpoint,
    Conversation,
    ConversationMessage,
    SummaryConfig,
    _complete,
    _dedupe_messages,
    _load_state,
    _write_state,
    collect_claude_messages,
    group_messages,
    parse_claude_transcript,
    parse_codex_transcript,
    redact_secrets,
    render_message_chunks,
    run_once,
    run_schedule,
    source_digest,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
async def test_summary_resumes_persisted_chunks_after_failure_or_cancellation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, interrupted: bool
):
    messages = [_message("user", "first durable fact " * 20),
                _message("assistant", "second durable fact " * 20, source="other")]
    monkeypatch.setattr("memorybridge.daily_summary.collect_codex_messages", lambda *a: messages)
    monkeypatch.setattr("memorybridge.daily_summary.collect_claude_messages", lambda *a: [])

    async def no_qdrant(*args):
        return []

    calls: list[str] = []

    async def fail_second_call(client, config, system, prompt, tokens):
        calls.append(prompt)
        if len(calls) == 2:
            if interrupted:
                raise asyncio.CancelledError()
            raise httpx.ReadTimeout("upstream interrupted")
        return "retained fact"

    monkeypatch.setattr("memorybridge.daily_summary.collect_qdrant_messages", no_qdrant)
    monkeypatch.setattr("memorybridge.daily_summary._complete", fail_second_call)
    settings = Settings(spool_dir=tmp_path / "spool")
    config = SummaryConfig(cweb_state_dirs=(), state_path=tmp_path / "state.json", max_input_chars=200,
                           max_message_chars=150, source_agents=("codex",))
    target = date(2026, 9, 11)
    if interrupted:
        with pytest.raises(asyncio.CancelledError):
            await run_once(settings, config, target)
    else:
        failed = await run_once(settings, config, target)
        assert failed["errors"] == 1
    state = _load_state(config.state_path)
    assert state["completed"] == {}
    assert len(next(iter(state["in_progress"].values()))["answers"]) == 1
    assert config.state_path.stat().st_mode & 0o777 == 0o600
    assert "first durable fact" not in config.state_path.read_text()
    assert not list((settings.spool_dir / "pending").glob("*.json"))

    resumed_calls: list[str] = []

    async def succeed(client, config, system, prompt, tokens):
        resumed_calls.append(prompt)
        return "retained fact"

    monkeypatch.setattr("memorybridge.daily_summary._complete", succeed)
    result = await run_once(settings, config, target)
    assert result["queued"] == 1
    assert result["errors"] == 0
    assert calls[0] not in resumed_calls
    assert calls[1] in resumed_calls
    assert _load_state(config.state_path)["in_progress"] == {}
    repeat = await run_once(settings, config, target)
    assert repeat["skipped"] == 1
    assert len(list((settings.spool_dir / "pending").glob("*.json"))) == 1


@pytest.mark.asyncio
async def test_checkpoint_reuses_merge_and_final_only_for_exact_request_and_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    calls = []

    async def complete(client, config, system, prompt, tokens):
        calls.append((config.model, prompt, tokens))
        return "summary"

    monkeypatch.setattr("memorybridge.daily_summary._complete", complete)
    path = tmp_path / "state.json"
    state = {"completed": {}, "in_progress": {"key": {"answers": {}}}}
    checkpoint = CompletionCheckpoint(state["in_progress"]["key"], lambda: _write_state(path, state), "test")
    config = SummaryConfig(cweb_state_dirs=(), )
    await checkpoint.complete(None, config, "merge prompt", 64)
    await checkpoint.complete(None, config, "final prompt", 128)
    restored = _load_state(path)
    checkpoint = CompletionCheckpoint(restored["in_progress"]["key"], lambda: None, "test")
    await checkpoint.complete(None, config, "merge prompt", 64)
    await checkpoint.complete(None, config, "final prompt", 128)
    assert len(calls) == 2
    await checkpoint.complete(None, replace(config, model="other-model"), "final prompt", 128)
    await checkpoint.complete(None, config, "changed prompt", 128)
    await checkpoint.complete(None, config, "final prompt", 256)
    assert len(calls) == 5


@pytest.mark.asyncio
async def test_schedule_resumes_older_checkpoint_and_stops_on_outage(monkeypatch, tmp_path):
    config = SummaryConfig(cweb_state_dirs=(), state_path=tmp_path / "state.json")
    _write_state(config.state_path, {"completed": {}, "in_progress": {"2026-09-01:codex:s": {}}})
    dates = []

    async def fail(settings, config, target, **kwargs):
        dates.append(target)
        return {"errors": 1, "target_date": str(target)}

    monkeypatch.setattr("memorybridge.daily_summary.run_once", fail)
    results = await run_schedule(Settings(), config, date(2026, 9, 11), 7)
    assert dates == [date(2026, 9, 1)]
    assert len(results) == 1


@pytest.mark.asyncio
async def test_checkpoint_cleanup_expires_only_old_temporary_progress(monkeypatch, tmp_path):
    config = SummaryConfig(cweb_state_dirs=(), state_path=tmp_path / "state.json")
    state = {"completed": {"kept": {"source_digest": "unchanged"}}, "in_progress": {
        "old": {"updated_at": (datetime.now(UTC) - timedelta(days=31)).isoformat(), "answers": {}},
        "recent": {"updated_at": datetime.now(UTC).isoformat(), "answers": {}},
    }}
    _write_state(config.state_path, state)
    monkeypatch.setattr("memorybridge.daily_summary.collect_codex_messages", lambda *a: [])
    monkeypatch.setattr("memorybridge.daily_summary.collect_claude_messages", lambda *a: [])

    async def empty(*args):
        return []

    monkeypatch.setattr("memorybridge.daily_summary.collect_qdrant_messages", empty)
    await run_once(Settings(spool_dir=tmp_path / "spool"), config, date(2026, 9, 11))
    saved = _load_state(config.state_path)
    assert set(saved["in_progress"]) == {"recent"}
    assert saved["completed"] == state["completed"]


def _message(role: str, content: str, *, source: str = "test") -> ConversationMessage:
    return ConversationMessage(
        timestamp=datetime.fromisoformat("2026-09-11T10:00:00+08:00"),
        role=role,
        content=content,
        source_agent="codex",
        session_id="session-1",
        source_ref=source,
    )


def test_redaction_removes_common_credentials_without_removing_model_name():
    text = "model=qwen3:4b-instruct token=secret-value Bearer abcdefghijklmnop sk-proj-1234567890123"
    redacted = redact_secrets(text)
    assert "qwen3:4b-instruct" in redacted
    assert "secret-value" not in redacted
    assert "abcdefghijklmnop" not in redacted
    assert "sk-proj-1234567890123" not in redacted


def test_parse_codex_transcript_extracts_only_user_and_assistant_text(tmp_path: Path):
    path = tmp_path / "rollout.jsonl"
    path.write_text(
        "\n".join(
            [
                '{"type":"session_meta","payload":{"session_id":"s-1"}}',
                '{"type":"response_item","timestamp":"2026-09-11T10:00:00+08:00","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"目标"}]}}',
                '{"type":"response_item","timestamp":"2026-09-11T10:01:00+08:00","payload":{"type":"message","role":"assistant","content":[{"type":"output_text","text":"已完成"}]}}',
                '{"type":"response_item","timestamp":"2026-09-11T10:02:00+08:00","payload":{"type":"message","role":"developer","content":[{"type":"input_text","text":"不要进入摘要"}]}}',
            ]
        ),
        encoding="utf-8",
    )
    messages = parse_codex_transcript(path, date(2026, 9, 11), ZoneInfo("Asia/Shanghai"))
    assert [(item.role, item.content) for item in messages] == [("user", "目标"), ("assistant", "已完成")]
    assert all(item.session_id == "s-1" for item in messages)


def test_grouping_merges_sources_and_deduplicates_codex_hook_copy():
    direct = _message("user", "same prompt", source="codex-file:x:1")
    captured = _message("user", "same prompt", source="qdrant:1")
    other = _message("assistant", "answer", source="qdrant:2")
    groups = group_messages([captured, other, direct], date(2026, 9, 11))
    assert len(groups) == 1
    assert [(item.role, item.content) for item in groups[0].messages] == [
        ("user", "same prompt"),
        ("assistant", "answer"),
    ]


def test_render_message_chunks_bound_each_chunk():
    messages = [_message("user", "x" * 30), _message("assistant", "y" * 30)]
    chunks = render_message_chunks(messages, max_chars=50, max_message_chars=100)
    assert len(chunks) >= 2
    assert all(len(chunk) <= 50 for chunk in chunks)


def test_source_digest_changes_when_source_changes():
    conversation = Conversation(
        source_agent="codex",
        session_id="s",
        day=date(2026, 9, 11),
        messages=[_message("user", "one")],
    )
    first = source_digest(conversation)
    conversation.messages[0] = _message("user", "two")
    assert source_digest(conversation) != first


class _FakeCompletionResponse:
    def __init__(self, status_code: int, body: dict):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


@pytest.mark.asyncio
async def test_completion_retries_transient_gateway_error_once(monkeypatch: pytest.MonkeyPatch):
    class Client:
        calls = 0

        async def post(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return _FakeCompletionResponse(520, {})
            return _FakeCompletionResponse(
                200, {"choices": [{"message": {"content": "可用"}}]}
            )

    async def no_wait(_delay: float):
        return None

    monkeypatch.setattr("memorybridge.daily_summary.asyncio.sleep", no_wait)
    client = Client()
    result = await _complete(client, SummaryConfig(cweb_state_dirs=(), ), "system", "user", 32)

    assert result == "可用"
    assert client.calls == 2


@pytest.mark.asyncio
async def test_completion_retries_read_timeout_once(monkeypatch: pytest.MonkeyPatch):
    class Client:
        calls = 0

        async def post(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise httpx.ReadTimeout("temporary timeout")
            return _FakeCompletionResponse(
                200, {"choices": [{"message": {"content": "可用"}}]}
            )

    async def no_wait(_delay: float):
        return None

    monkeypatch.setattr("memorybridge.daily_summary.asyncio.sleep", no_wait)
    client = Client()
    result = await _complete(client, SummaryConfig(cweb_state_dirs=(), ), "system", "user", 32)

    assert result == "可用"
    assert client.calls == 2


@pytest.mark.asyncio
async def test_completion_does_not_retry_permanent_http_error(monkeypatch: pytest.MonkeyPatch):
    class Client:
        calls = 0

        async def post(self, *args, **kwargs):
            self.calls += 1
            return _FakeCompletionResponse(401, {})

    async def no_wait(_delay: float):
        return None

    monkeypatch.setattr("memorybridge.daily_summary.asyncio.sleep", no_wait)
    client = Client()
    with pytest.raises(RuntimeError, match="HTTP 401"):
        await _complete(client, SummaryConfig(cweb_state_dirs=(), ), "system", "user", 32)
    assert client.calls == 1


@pytest.mark.asyncio
async def test_run_once_queues_one_idempotent_summary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    codex_root = tmp_path / "codex"
    codex_root.mkdir()
    transcript = codex_root / "rollout.jsonl"
    transcript.write_text(
        "\n".join(
            [
                '{"type":"session_meta","payload":{"session_id":"s-1"}}',
                '{"type":"response_item","timestamp":"2026-09-11T10:00:00+08:00","payload":{"role":"user","content":[{"type":"input_text","text":"目标"}]}}',
                '{"type":"response_item","timestamp":"2026-09-11T10:01:00+08:00","payload":{"role":"assistant","content":[{"type":"output_text","text":"已完成"}]}}',
            ]
        ),
        encoding="utf-8",
    )

    async def no_qdrant_messages(*args, **kwargs):
        return []

    async def fake_summary(*args, **kwargs):
        return "测试摘要", 1

    monkeypatch.setattr("memorybridge.daily_summary.collect_qdrant_messages", no_qdrant_messages)
    monkeypatch.setattr("memorybridge.daily_summary.summarize_conversation", fake_summary)
    settings = Settings(spool_dir=tmp_path / "spool")
    config = SummaryConfig(cweb_state_dirs=(),
        state_path=tmp_path / "state.json",
        codex_roots=(codex_root,),
        claude_roots=(),
        source_agents=("codex",),
    )
    target = date(2026, 9, 11)

    first = await run_once(settings, config, target)
    second = await run_once(settings, config, target)

    assert first["queued"] == 1
    assert second["queued"] == 0
    assert second["skipped"] == 1
    assert len(list((tmp_path / "spool" / "pending").glob("*.json"))) == 1


def _claude_line(**fields) -> str:
    return json.dumps(fields, ensure_ascii=False)


@pytest.mark.parametrize("failed_probe", ["is_file", "is_dir", "rglob"])
def test_collect_claude_messages_skips_unreadable_roots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failed_probe: str
):
    blocked = tmp_path / "private"
    blocked.mkdir()
    readable = tmp_path / "readable"
    readable.mkdir()
    (readable / "session.jsonl").write_text(
        _claude_line(
            type="user",
            sessionId="accessible-session",
            timestamp="2026-09-11T10:00:00+08:00",
            message={"role": "user", "content": "available prompt"},
        ),
        encoding="utf-8",
    )
    original = getattr(Path, failed_probe)

    if failed_probe == "rglob":
        def probe(path, *args, **kwargs):
            if path == blocked:
                raise PermissionError("optional transcript root is inaccessible")
            yield from original(path, *args, **kwargs)
    else:
        def probe(path, *args, **kwargs):
            if path == blocked:
                raise PermissionError("optional transcript root is inaccessible")
            return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, failed_probe, probe)
    messages = collect_claude_messages((blocked, readable), date(2026, 9, 11), ZoneInfo("Asia/Shanghai"))
    assert [(item.session_id, item.content) for item in messages] == [
        ("accessible-session", "available prompt")
    ]


def test_parse_claude_transcript_extracts_only_user_and_assistant_text(tmp_path: Path):
    path = tmp_path / "3f2a.jsonl"
    path.write_text(
        "\n".join(
            [
                _claude_line(
                    type="user",
                    sessionId="claude-s-1",
                    timestamp="2026-09-11T10:00:00+08:00",
                    message={"role": "user", "content": "目标是什么"},
                ),
                _claude_line(
                    type="assistant",
                    sessionId="claude-s-1",
                    timestamp="2026-09-11T10:01:00+08:00",
                    message={
                        "role": "assistant",
                        "content": [
                            {"type": "thinking", "thinking": "private reasoning"},
                            {"type": "text", "text": "已完成"},
                            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
                        ],
                    },
                ),
                _claude_line(
                    type="user",
                    sessionId="claude-s-1",
                    timestamp="2026-09-11T10:02:00+08:00",
                    message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"}]},
                ),
                _claude_line(
                    type="assistant",
                    sessionId="claude-s-1",
                    isSidechain=True,
                    timestamp="2026-09-11T10:03:00+08:00",
                    message={"role": "assistant", "content": [{"type": "text", "text": "subagent chatter"}]},
                ),
                _claude_line(
                    type="user",
                    sessionId="claude-s-1",
                    isMeta=True,
                    timestamp="2026-09-11T10:04:00+08:00",
                    message={"role": "user", "content": "meta caveat"},
                ),
                _claude_line(
                    type="assistant",
                    sessionId="claude-s-1",
                    timestamp="2026-09-10T23:00:00+08:00",
                    message={"role": "assistant", "content": [{"type": "text", "text": "yesterday"}]},
                ),
                _claude_line(type="summary", summary="not a message"),
                "{not json",
            ]
        ),
        encoding="utf-8",
    )

    messages = parse_claude_transcript(path, date(2026, 9, 11), ZoneInfo("Asia/Shanghai"))

    assert [(item.role, item.content) for item in messages] == [
        ("user", "目标是什么"),
        ("assistant", "已完成"),
    ]
    assert all(item.source_agent == "claude-code" for item in messages)
    assert all(item.session_id == "claude-s-1" for item in messages)
    assert [item.source_ref for item in messages] == [
        "claude-file:3f2a.jsonl:1",
        "claude-file:3f2a.jsonl:2",
    ]


def test_parse_claude_transcript_falls_back_to_file_stem_for_session(tmp_path: Path):
    path = tmp_path / "abc-session.jsonl"
    path.write_text(
        _claude_line(
            type="user",
            timestamp="2026-09-11T10:00:00+08:00",
            message={"role": "user", "content": "hi"},
        ),
        encoding="utf-8",
    )
    messages = parse_claude_transcript(path, date(2026, 9, 11), ZoneInfo("Asia/Shanghai"))
    assert len(messages) == 1
    assert messages[0].session_id == "abc-session"


def test_dedupe_prefers_claude_file_over_qdrant_copy():
    file_copy = ConversationMessage(
        timestamp=datetime.fromisoformat("2026-09-11T10:00:00+08:00"),
        role="user",
        content="same prompt",
        source_agent="claude-code",
        session_id="s",
        source_ref="claude-file:x.jsonl:1",
    )
    qdrant_copy = ConversationMessage(
        timestamp=datetime.fromisoformat("2026-09-11T10:00:01+08:00"),
        role="user",
        content="same prompt",
        source_agent="claude-code",
        session_id="s",
        source_ref="qdrant:point-1",
    )
    kept = _dedupe_messages([qdrant_copy, file_copy])
    assert [item.source_ref for item in kept] == ["claude-file:x.jsonl:1"]


@pytest.mark.asyncio
async def test_run_once_summarizes_claude_transcripts_and_tolerates_missing_roots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    claude_root = tmp_path / "claude-projects" / "-work"
    claude_root.mkdir(parents=True)
    (claude_root / "sess-1.jsonl").write_text(
        "\n".join(
            [
                _claude_line(
                    type="user",
                    sessionId="sess-1",
                    timestamp="2026-09-11T10:00:00+08:00",
                    message={"role": "user", "content": "claude goal"},
                ),
                _claude_line(
                    type="assistant",
                    sessionId="sess-1",
                    timestamp="2026-09-11T10:01:00+08:00",
                    message={"role": "assistant", "content": [{"type": "text", "text": "claude done"}]},
                ),
            ]
        ),
        encoding="utf-8",
    )

    async def no_qdrant_messages(*args, **kwargs):
        return []

    async def fake_summary(*args, **kwargs):
        return "Claude 摘要", 1

    monkeypatch.setattr("memorybridge.daily_summary.collect_qdrant_messages", no_qdrant_messages)
    monkeypatch.setattr("memorybridge.daily_summary.summarize_conversation", fake_summary)
    settings = Settings(spool_dir=tmp_path / "spool")
    config = SummaryConfig(cweb_state_dirs=(),
        state_path=tmp_path / "state.json",
        codex_roots=(tmp_path / "no-codex",),
        claude_roots=(tmp_path / "no-such-claude-root", tmp_path / "claude-projects"),
        source_agents=("codex", "claude-code"),
    )
    target = date(2026, 9, 11)

    first = await run_once(settings, config, target)
    second = await run_once(settings, config, target)

    assert first["claude_messages"] == 2
    assert first["queued"] == 1
    assert second["queued"] == 0
    assert len(list((tmp_path / "spool" / "pending").glob("*.json"))) == 1


def test_default_summary_config_includes_claude_code():
    from memorybridge.daily_summary import DEFAULT_CLAUDE_ROOTS, DEFAULT_SOURCE_AGENTS

    assert "claude-code" in DEFAULT_SOURCE_AGENTS
    assert "/var/lib/claude-official-web/.claude/projects" in DEFAULT_CLAUDE_ROOTS
    assert str(Path.home() / ".claude/projects") in DEFAULT_CLAUDE_ROOTS

@pytest.mark.asyncio
async def test_run_once_resummarizes_when_source_changes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    codex_root = tmp_path / "codex"
    codex_root.mkdir()
    transcript = codex_root / "rollout.jsonl"

    def session_line() -> str:
        return json.dumps({"type": "session_meta", "payload": {"session_id": "s-1"}})

    def turn(role: str, text: str, stamp: str) -> str:
        kind = "input_text" if role == "user" else "output_text"
        return json.dumps(
            {
                "type": "response_item",
                "timestamp": stamp,
                "payload": {"type": "message", "role": role, "content": [{"type": kind, "text": text}]},
            },
            ensure_ascii=False,
        )

    lines = [
        session_line(),
        turn("user", "目标", "2026-09-11T10:00:00+08:00"),
        turn("assistant", "已完成", "2026-09-11T10:01:00+08:00"),
    ]
    transcript.write_text("\n".join(lines), encoding="utf-8")

    async def no_qdrant_messages(*args, **kwargs):
        return []

    async def fake_summary(*args, **kwargs):
        return "测试摘要", 1

    monkeypatch.setattr("memorybridge.daily_summary.collect_qdrant_messages", no_qdrant_messages)
    monkeypatch.setattr("memorybridge.daily_summary.summarize_conversation", fake_summary)
    settings = Settings(spool_dir=tmp_path / "spool")
    config = SummaryConfig(cweb_state_dirs=(),
        state_path=tmp_path / "state.json",
        codex_roots=(codex_root,),
        claude_roots=(),
        source_agents=("codex",),
    )
    target = date(2026, 9, 11)

    first = await run_once(settings, config, target)
    assert first["queued"] == 1
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    (entry,) = state["completed"].values()
    assert entry["source_message_count"] == 2
    first_digest = entry["source_digest"]

    # A late message lands in the same session after the summary completed.
    lines.append(turn("user", "补充", "2026-09-11T10:02:00+08:00"))
    transcript.write_text("\n".join(lines), encoding="utf-8")

    second = await run_once(settings, config, target)
    assert second["queued"] == 1
    assert second["updated"] == 1
    assert second["skipped"] == 0
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    (entry,) = state["completed"].values()
    assert entry["source_message_count"] == 3
    assert entry["source_digest"] != first_digest

    # Unchanged sources are skipped again after the resummarize.
    third = await run_once(settings, config, target)
    assert third["queued"] == 0
    assert third["skipped"] == 1

    assert len(list((tmp_path / "spool" / "pending").glob("*.json"))) == 2


def test_cweb_sandbox_readonly_wal_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """WAL-mode sandbox-history.sqlite on a ReadOnlyPaths mount must fall back to a temp copy."""
    import sqlite3

    from memorybridge.daily_summary import collect_cweb_sandbox_archives, map_cweb_sandbox_sessions

    state_dir = tmp_path / "cweb-state"
    state_dir.mkdir(mode=0o700)
    (state_dir / "sandbox-sessions.json").write_text(json.dumps({"sessions": {"sb-1": {}}}), encoding="utf-8")
    db_path = state_dir / "sandbox-history.sqlite"
    with sqlite3.connect(db_path) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE cycles (id TEXT PRIMARY KEY, committed_at INTEGER, digest TEXT)")
        db.execute("CREATE TABLE turns (cycle_id TEXT, id TEXT, ordinal INTEGER, started_at INTEGER, data TEXT)")
        db.execute("INSERT INTO cycles VALUES ('cyc-1', 1789120000000, 'dig-1')")
        turn_data = json.dumps({"items": [{"id": "m1", "type": "userMessage", "text": "readonly wal test"}]})
        db.execute("INSERT INTO turns VALUES ('cyc-1', 't1', 0, 1789120000000, ?)", (turn_data,))
        db.commit()

    real_connect = sqlite3.connect
    calls = {"ro_direct": 0, "tmp_copy": 0}

    def simulated_ro_connect(target, *args, **kwargs):
        if isinstance(target, str) and target.startswith(db_path.as_uri()):
            calls["ro_direct"] += 1
            raise sqlite3.OperationalError("unable to open database file")
        calls["tmp_copy"] += 1
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr("memorybridge.daily_summary.sqlite3.connect", simulated_ro_connect)

    mapping = map_cweb_sandbox_sessions((state_dir,))
    assert mapping.get("cyc-1") == "cyc-1"
    assert mapping.get("sb-1") == "sb-1"

    config = SummaryConfig(state_path=tmp_path / "state.json", cweb_state_dirs=(state_dir,))
    groups = collect_cweb_sandbox_archives(config, ZoneInfo("Asia/Shanghai"), date(2026, 9, 12))
    assert len(groups) == 1
    assert groups[0].session_id == "cweb-sandbox:cyc-1"
    assert groups[0].messages[0].content == "readonly wal test"
    assert calls["ro_direct"] >= 2
    assert calls["tmp_copy"] >= 2


def test_distill_message_content_strips_code_tables_and_preserves_conclusions():
    from memorybridge.daily_summary import distill_message_content

    noisy = (
        "<think>internal chain of thought</think>\n"
        "结论：已修复每日摘要超时问题。\n"
        "```python\n" + "\n".join(f"x_{i} = {i} * 100" for i in range(40)) + "\n```\n"
        "| 项目 | 状态 |\n|---|---|\n| daily_summary | 已修复 |\n"
        "token=super-secret-value\n"
        "下一步：观察明早 02:30 定时运行。"
    )
    out = distill_message_content(noisy, role="assistant", max_chars=280)
    assert "internal chain" not in out
    assert "super-secret-value" not in out
    assert "结论：已修复每日摘要超时问题" in out
    assert "[代码块:python," in out
    assert "下一步：观察明早 02:30 定时运行" in out
    assert len(out) <= 280


def test_compact_messages_bounds_marathon_session_to_predictable_chunk_budget():
    from memorybridge.daily_summary import compact_messages_for_summary

    msgs = []
    for i in range(120):
        role = "user" if i % 2 == 0 else "assistant"
        body = (
            f"用户第 {i} 轮目标：修复组件 {i}"
            if role == "user"
            else f"已完成组件 {i} 的全部排查与重构：" + ("详细日志输出内容 " * 80)
        )
        msgs.append(_message(role, body, source=f"m-{i}"))
    compacted = compact_messages_for_summary(
        msgs,
        max_session_chars=3600,
        max_user_chars=400,
        max_assistant_chars=280,
    )
    chunks = render_message_chunks(compacted, max_chars=2000, max_message_chars=900)
    assert len(chunks) <= 3
    assert "用户第 0 轮目标" in compacted[0].content
    assert "组件 119" in compacted[-1].content or "组件 118" in compacted[-2].content


def test_trim_at_boundary_and_sanitize_summary_output():
    from memorybridge.daily_summary import _trim_at_boundary, sanitize_summary_output

    # Must not chop timestamp "08:30" into "08:" or device ID mid-token.
    ts_text = "每日定时策略复核时间为 00:25 和 08:30 执行 Sponsored Products 复核任务。"
    trimmed = _trim_at_boundary(ts_text, 23)
    assert not trimmed.endswith("08:")
    assert not trimmed.endswith("08")

    # Dangling mid-sentence final bullet and unclosed backtick get cleanly dropped.
    truncated = (
        "摘要：完成了仓库对齐。\n\n"
        "已完成：\n"
        "- 对齐了 ExampleTeam 名下 5 个仓库文档。\n\n"
        "未解决/后续：\n"
        "- 需确认 CloakBrowser 成本结构。\n"
        "- 需将 `summary_zh`、`summary_en"
    )
    cleaned = sanitize_summary_output(truncated)
    assert "summary_en" not in cleaned
    assert "需确认 CloakBrowser 成本结构。" in cleaned

    # Valid complete summary stays intact.
    complete = (
        "摘要：完成广告核查。\n\n"
        "已完成：\n"
        "- 核查 12 个 SP 活动。\n\n"
        "未解决/后续：\n"
        "- 观察明日 08:30 自动执行情况。"
    )
    assert sanitize_summary_output(complete) == complete


def test_sanitize_summary_strips_prompt_rule_echo_and_keeps_business_rules():
    from memorybridge.daily_summary import clean_relayed_user_text, sanitize_summary_output

    leaked = (
        "摘要：ExampleShop 1月2日完成广告复核。\n"
        "已完成：\n"
        "关键事实与决定：\n"
        "- 规则：先审核预算，再开启活动。\n"
        "未解决/后续：\n"
        "- 需核查超额花费原因。\n"
        "规则：已执行动作均列入“已完成”，专有名词如ExampleShop、示例地区、1/1严格按原文拼写。"
    )
    cleaned = sanitize_summary_output(leaked)
    assert "严格按原文拼写" not in cleaned
    # Real business rule bullet must NEVER be stripped.
    assert "- 规则：先审核预算，再开启活动。" in cleaned

    relayed = (
        "【转交消息】附注：以下是原始内容：\n\n"
        "## 结论\n索引已建好，下一步检查分页。"
    )
    assert clean_relayed_user_text(relayed) == "## 结论\n索引已建好，下一步检查分页。"


def test_write_last_run_status_records_clean_telemetry(tmp_path: Path):
    from memorybridge.daily_summary import default_last_run_path, write_last_run_status

    state_path = tmp_path / "daily-summary" / "state.json"
    out_path = default_last_run_path(state_path)
    rec = write_last_run_status(
        out_path,
        {
            "model": "vercel/deepseek/deepseek-v4.1-flash",
            "fallback_model": "qwen3:4b-instruct",
            "queued": 14,
            "errors": 0,
            "living_truth": {"consolidation": {"accepted": 2, "llm_errors": 0}},
            "llm_routing": {"primary_calls": 30, "fallback_calls": 0, "circuit_open": False},
        },
    )
    assert out_path.is_file()
    assert (out_path.stat().st_mode & 0o777) == 0o600
    assert rec["ok"] is True
    assert rec["queued"] == 14
    assert rec["added"] == 14
    assert rec["consolidation_accepted"] == 2
    saved = json.loads(out_path.read_text(encoding="utf-8"))
    assert saved["ok"] is True
    assert saved["llm_routing"]["primary_calls"] == 30






