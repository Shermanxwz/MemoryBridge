from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from memorybridge.config import Settings
from memorybridge.consolidation import CONSOLIDATION_JSON_SCHEMA, extract_facts_with_local_llm
from memorybridge.daily_summary import (
    Conversation,
    ConversationMessage,
    SummaryConfig,
    parse_antigravity_transcript,
    summarize_conversation,
)
from memorybridge.llm_backend import (
    INTERNAL_TASK_MARKER,
    PrimaryLLMConfig,
    PrimaryLLMRunner,
    PrimaryLLMUnavailable,
)


class _FakeProc:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self._stdout = stdout.encode("utf-8")
        self._stderr = stderr.encode("utf-8")
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True


@pytest.mark.asyncio
async def test_primary_agy_runner_enforces_locked_settings_schema_and_full_cleanup(
    tmp_path: Path, monkeypatch
):
    agy_data = tmp_path / "antigravity-cli"
    cid = "11111111-2222-3333-4444-555555555555"
    brain_dir = agy_data / "brain" / cid
    conv_dir = agy_data / "conversations"
    (brain_dir / ".system_generated" / "logs").mkdir(parents=True)
    (brain_dir / ".system_generated" / "logs" / "transcript.jsonl").write_text("{}", encoding="utf-8")
    conv_dir.mkdir(parents=True)
    (conv_dir / f"{cid}.pb").write_bytes(b"pb")

    seen_calls: list[list[str]] = []

    async def fake_exec(*argv, **kwargs):
        cmd = [str(a) for a in argv]
        seen_calls.append(cmd)
        if len(cmd) >= 3 and cmd[1] == "conversations" and cmd[2] == "clean":
            (conv_dir / f"{cid}.pb").unlink(missing_ok=True)
            return _FakeProc(0, stdout="Deleted 1 conversation(s)")
        envelope = {
            "conversation_id": cid,
            "status": "SUCCESS",
            "response": json.dumps({"facts": [{"domain": "infra", "fact_key": "infra.test", "statement": "ok"}]}),
            "structured_output": {"facts": [{"domain": "infra", "fact_key": "infra.test", "statement": "ok"}]},
        }
        return _FakeProc(0, stdout=json.dumps(envelope))

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)

    cfg = PrimaryLLMConfig(
        provider="agy",
        model="claude-sonnet-5-5-low",
        timeout=60.0,
        agy_bin="/usr/local/bin/agy",
        agy_data_dir=agy_data,
    )
    runner = PrimaryLLMRunner(cfg)
    text, structured = await runner.complete("sys", "user text", json_schema=CONSOLIDATION_JSON_SCHEMA)

    assert text
    assert isinstance(structured, dict) and len(structured["facts"]) == 1
    assert runner.primary_calls == 1
    assert runner.disabled_for_run is False

    # Verify CLI flags: model, locked useG1Credits=false + deny tools, marker, json-schema
    run_cmd = seen_calls[0]
    assert "--model" in run_cmd and "claude-sonnet-5-5-low" in run_cmd
    assert "--disable-slash-commands" in run_cmd
    assert "--json-schema" in run_cmd
    prompt_arg = run_cmd[run_cmd.index("-p") + 1]
    assert INTERNAL_TASK_MARKER in prompt_arg
    settings_arg = json.loads(run_cmd[run_cmd.index("--settings") + 1])
    assert settings_arg["useG1Credits"] is False
    assert "command(*)" in settings_arg["permissions"]["deny"]
    assert "mcp(*)" in settings_arg["permissions"]["deny"]

    # Verify BOTH agy clean AND brain/<cid> directory were removed
    assert any(cmd[1:4] == ["conversations", "clean", "-y"] and cmd[4] == cid for cmd in seen_calls)
    assert not brain_dir.exists()
    assert not (conv_dir / f"{cid}.pb").exists()


@pytest.mark.asyncio
async def test_primary_quota_exhaustion_trips_circuit_and_falls_back_to_local_ollama(
    tmp_path: Path, monkeypatch
):
    agy_calls = 0

    async def fake_exec(*argv, **kwargs):
        nonlocal agy_calls
        cmd = [str(a) for a in argv]
        if len(cmd) >= 2 and cmd[1] == "conversations":
            return _FakeProc(0)
        agy_calls += 1
        return _FakeProc(
            1,
            stdout=json.dumps(
                {
                    "conversation_id": "",
                    "status": "ERROR",
                    "error": "RESOURCE_EXHAUSTED: weekly quota limit reached for claude-sonnet-5-5-low",
                }
            ),
        )

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)

    ollama_calls = 0

    async def ollama_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ollama_calls
        ollama_calls += 1
        body = json.loads(request.content.decode("utf-8"))
        assert body["model"] == "qwen3:4b-instruct"
        if "Source record:" in body["messages"][-1]["content"]:
            reply = json.dumps(
                [
                    {
                        "domain": "infra",
                        "fact_key": "infra.host.test",
                        "statement": "主服务器当前运行在 East Region。",
                        "entity_terms": ["East Region"],
                        "supersedes_hint": "RelayHost",
                        "evidence_quote": "主服务器当前运行在 East Region",
                        "confidence": 0.95,
                    }
                ],
                ensure_ascii=False,
            )
        else:
            reply = "摘要：本地兜底模型完成摘要。\n已完成：\n- 完成测试\n关键事实与决定：\n- 无\n未解决/后续：\n- 无"
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    cfg = SummaryConfig(
        model="qwen3:4b-instruct",
        base_url="http://127.0.0.1:11434/v1",
        primary=PrimaryLLMConfig(
            provider="agy",
            model="claude-sonnet-5-5-low",
            agy_data_dir=tmp_path / "agy",
        ),
    )
    runner = PrimaryLLMRunner(cfg.primary)
    conv = Conversation(
        source_agent="codex",
        session_id="s1",
        day=date(2026, 12, 14),
        messages=[
            ConversationMessage(
                timestamp=datetime(2026, 12, 14, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
                role="user",
                content="请帮我验证 MemoryBridge 备份状态。",
                source_agent="codex",
                session_id="s1",
                source_ref="m1",
            )
        ],
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(ollama_handler)) as client:
        summary, calls = await summarize_conversation(conv, cfg, client, primary_runner=runner)
        assert "本地兜底模型完成摘要" in summary
        assert calls == 1
        assert agy_calls == 1
        assert ollama_calls == 1
        assert runner.disabled_for_run is True
        assert runner.fallback_calls == 1

        # Next call (consolidation sharing same runner) MUST bypass agy immediately (circuit open)
        extracted = await extract_facts_with_local_llm(
            "主服务器当前运行在 East Region，旧 RelayHost 已停用。",
            client=client,
            base_url="http://127.0.0.1:11434/v1",
            model="qwen3:4b-instruct",
            primary_runner=runner,
        )
        assert len(extracted) == 1
        assert agy_calls == 1  # Not called again!
        assert ollama_calls == 2
        assert runner.fallback_calls == 2

    # Ensure PrimaryLLMUnavailable is also raised cleanly if called directly after trip
    with pytest.raises(PrimaryLLMUnavailable):
        await runner.complete("sys", "usr")


def test_parse_antigravity_transcript_skips_internal_memorybridge_task(tmp_path: Path):
    transcript = tmp_path / "transcript.jsonl"
    rows = [
        {
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "created_at": "2026-12-14T02:31:00+08:00",
            "content": f"{INTERNAL_TASK_MARKER}\n请整理以下会话...",
            "step_index": 0,
        },
        {
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "status": "DONE",
            "created_at": "2026-12-14T02:31:05+08:00",
            "content": "摘要：这是一条内部摘要结果。",
            "step_index": 1,
        },
    ]
    transcript.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    parsed = parse_antigravity_transcript(transcript, date(2026, 12, 14), ZoneInfo("Asia/Shanghai"), "conv-internal")
    assert parsed == []

    # Normal user conversations that merely mention the marker mid-sentence are still captured.
    normal = tmp_path / "normal.jsonl"
    normal_rows = [
        {
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "status": "DONE",
            "created_at": "2026-12-14T02:32:00+08:00",
            "content": f"顺便问下 {INTERNAL_TASK_MARKER} 过滤逻辑是怎么工作的？",
            "step_index": 0,
        }
    ]
    normal.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in normal_rows) + "\n", encoding="utf-8")
    assert len(parse_antigravity_transcript(normal, date(2026, 12, 14), ZoneInfo("Asia/Shanghai"), "conv-normal")) == 1
    assert Settings().embed_model  # sanity import check


@pytest.mark.asyncio
async def test_http_primary_vercel_completion_schema_and_hard_trip(tmp_path: Path, monkeypatch):
    key_file = tmp_path / "vercel.key"
    key_file.write_text("test-key-not-real\n", encoding="utf-8")
    key_file.chmod(0o600)
    monkeypatch.setenv("MEMORYBRIDGE_SUMMARY_PRIMARY_PROVIDER", "vercel")
    monkeypatch.setenv("MEMORYBRIDGE_SUMMARY_PRIMARY_MODEL", "deepseek/deepseek-v4.1-flash")
    monkeypatch.setenv("MEMORYBRIDGE_SUMMARY_PRIMARY_BASE_URL", "https://ai-gateway.vercel.sh/v1/")
    monkeypatch.setenv("MEMORYBRIDGE_SUMMARY_PRIMARY_API_KEY_FILE", str(key_file))
    cfg = PrimaryLLMConfig.from_environment()
    assert cfg.enabled and cfg.is_http
    assert cfg.label == "vercel/deepseek/deepseek-v4.1-flash"
    assert cfg.base_url == "https://ai-gateway.vercel.sh/v1"

    # Group/world-readable key files are refused (primary disabled -> local fallback).
    key_file.chmod(0o644)
    assert PrimaryLLMConfig.from_environment().enabled is False
    key_file.chmod(0o600)

    seen: list[dict] = []
    real_client = httpx.AsyncClient

    def make_client(status: int, content: str):
        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append({"url": str(request.url), "auth": request.headers.get("authorization"),
                         "body": json.loads(request.content)})
            if status >= 400:
                return httpx.Response(status, json={"error": {"message": "insufficient credit"}})
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

        def factory(*a, **kw):
            kw.pop("transport", None)
            return real_client(*a, transport=httpx.MockTransport(handler), **kw)
        return factory

    monkeypatch.setattr(httpx, "AsyncClient", make_client(200, '```json\n{"facts": []}\n```'))
    runner = PrimaryLLMRunner(cfg)
    text, structured = await runner.complete("sys", "user", json_schema=CONSOLIDATION_JSON_SCHEMA)
    assert structured == {"facts": []}
    assert seen[-1]["url"] == "https://ai-gateway.vercel.sh/v1/chat/completions"
    assert seen[-1]["auth"] == "Bearer test-key-not-real"
    assert seen[-1]["body"]["response_format"] == {"type": "json_object"}
    assert seen[-1]["body"]["reasoning_effort"] == "none"
    assert "tools" not in seen[-1]["body"]
    assert INTERNAL_TASK_MARKER in seen[-1]["body"]["messages"][0]["content"]
    assert runner.primary_calls == 1

    # 400 rejection of reasoning_effort retries cleanly without reasoning_effort
    compat_seen: list[dict] = []

    def make_seq_client(responses: list[httpx.Response]):
        idx = {"i": 0}

        async def handler(request: httpx.Request) -> httpx.Response:
            compat_seen.append(json.loads(request.content))
            resp = responses[min(idx["i"], len(responses) - 1)]
            idx["i"] += 1
            return resp

        def factory(*a, **kw):
            kw.pop("transport", None)
            return real_client(*a, transport=httpx.MockTransport(handler), **kw)
        return factory

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        make_seq_client([
            httpx.Response(400, json={"error": {"message": "unsupported param reasoning_effort"}}),
            httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "ok-compat"}}]}),
        ]),
    )
    text_compat, _ = await runner.complete("sys", "user")
    assert text_compat == "ok-compat"
    assert compat_seen[0].get("reasoning_effort") == "none"
    assert "reasoning_effort" not in compat_seen[1]
    assert runner.primary_failures == 0

    # Empty content / length truncation retries with expanded max_tokens (>= 4096)
    compat_seen.clear()
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        make_seq_client([
            httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {"content": ""}}]}),
            httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "ok-retry"}}]}),
        ]),
    )
    text_retry, _ = await runner.complete("sys", "user")
    assert text_retry == "ok-retry"
    assert compat_seen[1]["max_tokens"] >= 4096
    assert runner.primary_failures == 0

    monkeypatch.setattr(httpx, "AsyncClient", make_client(402, ""))
    with pytest.raises(PrimaryLLMUnavailable):
        await runner.complete("sys", "user")
    assert runner.disabled_for_run is True
    assert SummaryConfig(primary=cfg).effective_model == "vercel/deepseek/deepseek-v4.1-flash"
