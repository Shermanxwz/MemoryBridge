from datetime import date, datetime

import httpx
import pytest

from memorybridge.config import Settings
from memorybridge.daily_summary import (
    ConversationMessage,
    SummaryConfig,
    _complete,
    render_message_chunks,
    run_once,
)


@pytest.mark.parametrize("chunk_chars,message_chars", [(1200, 900), (3600, 1800)])
def test_partition_budget_preserves_all_redacted_unicode_input(chunk_chars, message_chars):
    content = "中文🙂αβγ" * 1201
    message = ConversationMessage(
        timestamp=datetime.fromisoformat("2026-09-11T10:00:00+08:00"),
        role="user", content=content, source_agent="codex",
        session_id="resource-test", source_ref="synthetic",
    )
    chunks = render_message_chunks(
        [message], max_chars=chunk_chars, max_message_chars=message_chars,
    )
    assert all(len(chunk) <= chunk_chars for chunk in chunks)
    prefix = "[10:00:00] user: "
    reconstructed = "".join(
        chunk.replace(prefix, "").replace("\n\n", "") for chunk in chunks
    )
    assert reconstructed == content
    assert message.content == content


@pytest.mark.asyncio
async def test_failed_summary_retry_checkpoints_only_success_and_never_duplicates(monkeypatch, tmp_path):
    message = ConversationMessage(
        timestamp=datetime.fromisoformat("2026-09-11T10:00:00+08:00"),
        role="user", content="complete original remains", source_agent="codex",
        session_id="resource-test", source_ref="synthetic",
    )
    calls = 0

    async def collect(*_args, **_kwargs):
        return [message]

    async def summarize(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("synthetic")
        return "successful summary", 3

    monkeypatch.setattr("memorybridge.daily_summary.collect_qdrant_messages", collect)
    monkeypatch.setattr("memorybridge.daily_summary.summarize_conversation", summarize)
    settings = Settings(spool_dir=tmp_path / "spool")
    config = SummaryConfig(
        state_path=tmp_path / "state.json", codex_roots=(), claude_roots=(),
        source_agents=("codex",), max_input_chars=1200, max_message_chars=900,
    )
    target = date(2026, 9, 11)
    failed = await run_once(settings, config, target)
    assert failed["errors"] == 1 and failed["queued"] == 0
    assert not list((tmp_path / "spool" / "pending").glob("*.json"))
    succeeded = await run_once(settings, config, target)
    replayed = await run_once(settings, config, target)
    assert succeeded["queued"] == 1
    assert replayed["queued"] == 0 and replayed["skipped"] == 1
    assert calls == 2
    assert len(list((tmp_path / "spool" / "pending").glob("*.json"))) == 1
    assert message.content == "complete original remains"


@pytest.mark.asyncio
async def test_exhausted_completion_timeout_stops_after_two_attempts(monkeypatch):
    class Client:
        calls = 0

        async def post(self, *_args, **_kwargs):
            self.calls += 1
            raise httpx.ReadTimeout("synthetic")

    sleeps = []

    async def record_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("memorybridge.daily_summary.asyncio.sleep", record_sleep)
    client = Client()
    with pytest.raises(httpx.ReadTimeout):
        await _complete(client, SummaryConfig(), "synthetic", "synthetic", 64)
    assert client.calls == 2
    assert sleeps == [1]
