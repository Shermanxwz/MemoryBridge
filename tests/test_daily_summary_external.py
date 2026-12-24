from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from memorybridge.config import Settings
from memorybridge.daily_summary import (
    DEFAULT_ANTIGRAVITY_ROOTS,
    DEFAULT_CWEB_STATE_DIRS,
    DEFAULT_DSH_ROOTS,
    DEFAULT_MINIMAX_ROOTS,
    DEFAULT_SOURCE_AGENTS,
    SummaryConfig,
    clean_relayed_user_text,
    collect_antigravity_messages,
    collect_cweb_sandbox_session_ids,
    collect_dsh_messages,
    collect_minimax_messages,
    map_cweb_sandbox_sessions,
    run_once,
)


@pytest.mark.asyncio
async def test_retained_sandbox_cycles_retry_old_archives_without_duplicate_summaries(monkeypatch, tmp_path):
    root = tmp_path / "cweb"
    root.mkdir()
    db = sqlite3.connect(root / "sandbox-history.sqlite")
    db.executescript("CREATE TABLE cycles(id TEXT PRIMARY KEY,group_id TEXT,committed_at INTEGER,digest TEXT);"
                     "CREATE TABLE turns(id TEXT,cycle_id TEXT,group_id TEXT,ordinal INTEGER,started_at REAL,data TEXT);")
    payload = {"items": [{"id": "u", "type": "userMessage", "text": "Keep my project. password=secret12345"},
                         {"id": "a", "type": "agentMessage", "text": "Project files are retained."}]}
    def add_cycle(cid):
        db.execute("INSERT INTO cycles VALUES(?,?,?,?)", (cid, "same", 1700000000000, cid))
        db.execute("INSERT INTO turns VALUES(?,?,?,?,?,?)", (cid, cid, "same", 0, 1700000000, json.dumps(payload)))
        db.commit()
    add_cycle("old")
    config = SummaryConfig(state_path=tmp_path / "state.json", codex_roots=(), claude_roots=(),
        antigravity_roots=(), minimax_roots=(), dsh_roots=(), cweb_state_dirs=(root,))
    settings = Settings(spool_dir=tmp_path / "spool")
    calls = []
    async def no_qdrant(*args, **kwargs):
        return []
    async def summary(group, *args, **kwargs):
        calls.append(group.session_id)
        assert "secret12345" not in " ".join(m.content for m in group.messages)
        if len(calls) == 1:
            raise RuntimeError("local model offline")
        return "Preserve the project files.", 1
    monkeypatch.setattr("memorybridge.daily_summary.collect_qdrant_messages", no_qdrant)
    monkeypatch.setattr("memorybridge.daily_summary.summarize_conversation", summary)
    first = await run_once(settings, config, TARGET)
    assert first["errors"] == 1 and first["queued"] == 0
    assert db.execute("SELECT count(*) FROM turns").fetchone()[0] == 1
    assert (await run_once(settings, config, TARGET))["queued"] == 1
    assert (await run_once(settings, config, TARGET))["queued"] == 0
    add_cycle("new")
    assert (await run_once(settings, config, TARGET))["queued"] == 1
    assert calls == ["cweb-sandbox:old", "cweb-sandbox:old", "cweb-sandbox:new"]
    db.close()


@pytest.mark.asyncio
async def test_sandbox_archive_checks_content_not_completion_time(monkeypatch, tmp_path):
    from datetime import datetime

    from memorybridge.daily_summary import ConversationMessage
    root = tmp_path / "cweb"
    root.mkdir()
    (root / "sandbox-sessions.json").write_text(json.dumps({"sessions": {"cycle": {}}}))
    config = SummaryConfig(state_path=tmp_path / "state.json", codex_roots=(), claude_roots=(),
        antigravity_roots=(), minimax_roots=(), dsh_roots=(), cweb_state_dirs=(root,))
    settings = Settings(spool_dir=tmp_path / "spool")
    stamp = datetime(2026, 9, 11, 12, tzinfo=ZONE)
    messages = [ConversationMessage(stamp, "user", "保留真实项目文件", "codex", "cycle", "codex-file:u")]
    async def captured(*args, **kwargs): return list(messages)
    calls = []
    async def summary(group, *args, **kwargs):
        calls.append([m.content for m in group.messages])
        return "保留项目。", 1
    monkeypatch.setattr("memorybridge.daily_summary.collect_qdrant_messages", captured)
    monkeypatch.setattr("memorybridge.daily_summary.summarize_conversation", summary)
    assert (await run_once(settings, config, TARGET))["queued"] == 1
    messages.clear()
    (root / "sandbox-sessions.json").write_text(json.dumps({"sessions": {}}))
    with sqlite3.connect(root / "sandbox-history.sqlite") as db:
        db.executescript("CREATE TABLE cycles(id TEXT PRIMARY KEY,group_id TEXT,committed_at INTEGER,digest TEXT);"
                        "CREATE TABLE turns(id TEXT,cycle_id TEXT,group_id TEXT,ordinal INTEGER,started_at REAL,data TEXT);")
        db.execute("INSERT INTO cycles VALUES(?,?,?,?)", ("cycle", "cycle", stamp.timestamp()*1000+90000000, "immutable"))
        payload = {"items": [{"id":"u", "type":"userMessage", "text":"保留真实项目文件"},
                             {"id":"a", "type":"agentMessage", "text":"后来补齐的重要结论"}]}
        db.execute("INSERT INTO turns VALUES(?,?,?,?,?,?)", ("turn", "cycle", "cycle", 0, stamp.timestamp(), json.dumps(payload)))
    result = await run_once(settings, config, TARGET + timedelta(days=20))
    assert result["queued"] == 1, "late archived text must not be skipped by wall clock completion time"
    assert calls[-1] == ["后来补齐的重要结论"], "already summarized text must not be extracted again"
    assert (await run_once(settings, config, TARGET + timedelta(days=21)))["queued"] == 0


ZONE = ZoneInfo("Asia/Shanghai")
TARGET = date(2026, 9, 11)

HANDOFF = (
    "[前序轮次（由 OpenAI GPT 在同一工作区执行）摘要：\n用户：旧问题\n助手：旧回答，含 [链接] 文本]\n\n"
    "[前序轮次（由 agy/gemini-4-argon 在同一工作区执行）摘要：\n用户：另一个\n动作：命令: ls\n助手：好的]\n\n"
)


def _line(**fields) -> str:
    return json.dumps(fields, ensure_ascii=False)


def _write_agy(root: Path, session: str, rows: list[str], name: str = "transcript_full.jsonl") -> Path:
    logs = root / session / ".system_generated" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / name
    path.write_text("\n".join(rows), encoding="utf-8")
    return path


def _agy_rows(user_text: str, reply: str) -> list[str]:
    return [
        _line(step_index=0, source="USER_EXPLICIT", type="USER_INPUT", status="DONE",
              created_at="2026-09-11T02:00:00Z", content=user_text),
        _line(step_index=1, source="MODEL", type="PLANNER_RESPONSE", status="DONE",
              created_at="2026-09-11T02:00:05Z", content="", thinking="secret plan",
              tool_calls=[{"name": "run_command"}]),
        _line(step_index=2, source="MODEL", type="GENERIC", status="DONE",
              created_at="2026-09-11T02:00:06Z", content="tool output"),
        _line(step_index=3, source="SYSTEM", type="SYSTEM_MESSAGE", status="DONE",
              created_at="2026-09-11T02:00:07Z", content="system notice"),
        _line(step_index=4, source="MODEL", type="PLANNER_RESPONSE", status="DONE",
              created_at="2026-09-11T02:01:00Z", content=reply),
        _line(step_index=5, source="USER_EXPLICIT", type="USER_INPUT", status="DONE",
              created_at="2026-09-12T02:00:00Z", content="<USER_REQUEST>\n次日\n</USER_REQUEST>"),
    ]


def _minimax_session(root: Path, name: str, session_id: str, rows: list[dict]) -> Path:
    directory = root / "2026" / "09" / "11" / name
    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text(json.dumps({"sessionId": session_id}), encoding="utf-8")
    path = directory / "messages.jsonl"
    path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8")
    return path


def _mm(role: str, content, ms: int) -> dict:
    return {"message_id": f"m-{ms}", "message": {"role": role, "content": content, "timestamp": ms}}


# 2026-09-11 10:00:00 +08:00 in epoch milliseconds.
MS = 1_789_092_000_000


def test_clean_relayed_user_text_keeps_only_user_request():
    raw = (
        "<USER_REQUEST>\n" + HANDOFF + "真正的问题\n</USER_REQUEST>\n"
        "<ADDITIONAL_METADATA>\nThe current local time is: x\n</ADDITIONAL_METADATA>"
    )
    assert clean_relayed_user_text(raw) == "真正的问题"

    minimax = (
        "<system-reminder>\nUse tool_search\n</system-reminder>\n\n<system-reminder>\nctx\n</system-reminder>\n"
        "Current user-maintained collection-wide settings (revision 0).\n\n"
        "This snapshot supersedes earlier settings from this source. Apply them.\n\n"
        "No saved content is currently configured in this scope. Previously saved entries are gone.\n\n"
        "[已压缩的前序多模型会话摘要（Compacted Context）：\n早期内容]\n\n" + HANDOFF + "最终请求"
    )
    assert clean_relayed_user_text(minimax) == "最终请求"
    assert clean_relayed_user_text("普通文本 [不是摘要]") == "普通文本 [不是摘要]"


def test_collect_antigravity_extracts_user_and_final_replies(tmp_path: Path):
    root = tmp_path / "brain"
    user = "<USER_REQUEST>\n" + HANDOFF + "检查备份\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nt\n</ADDITIONAL_METADATA>"
    _write_agy(root, "conv-1", _agy_rows(user, "备份正常"))
    # Truncated compact copy must be ignored when the full transcript exists.
    _write_agy(root, "conv-1", _agy_rows("<USER_REQUEST>\n截断\n</USER_REQUEST>", "截断"), "transcript.jsonl")
    # Only a compact transcript: still used.
    _write_agy(root, "conv-2", _agy_rows("<USER_REQUEST>\n第二个\n</USER_REQUEST>", "回复二"), "transcript.jsonl")
    (root / "not-a-conversation").mkdir()

    messages = collect_antigravity_messages((tmp_path / "missing", root), TARGET, ZONE)

    by_session = {}
    for item in messages:
        by_session.setdefault(item.session_id, []).append((item.role, item.content))
        assert item.source_agent == "antigravity"
        assert item.source_ref.startswith("antigravity-file:")
    assert by_session == {
        "conv-1": [("user", "检查备份"), ("assistant", "备份正常")],
        "conv-2": [("user", "第二个"), ("assistant", "回复二")],
    }


def test_collect_minimax_extracts_text_only_with_millisecond_timestamps(tmp_path: Path):
    root = tmp_path / "sessions"
    _minimax_session(root, "10-00-00-000-session_abc", "mvs_abc", [
        _mm("user", [{"type": "text", "text": "<system-reminder>\nx\n</system-reminder>\n\n" + HANDOFF + "修复登录"}], MS),
        _mm("assistant", [{"type": "thinking", "thinking": "hidden"}, {"type": "toolCall", "name": "bash"}], MS + 1),
        _mm("toolResult", [{"type": "text", "text": "tool output"}], MS + 2),
        {"message": {"role": "custom", "content": "<system-reminder>budget</system-reminder>", "timestamp": MS + 3}},
        _mm("assistant", [{"type": "text", "text": "已修复"}], MS + 4),
        _mm("user", [{"type": "text", "text": "前一天"}], MS - 86_400_000),
    ])

    messages = collect_minimax_messages((root,), TARGET, ZONE)

    assert [(m.role, m.content) for m in messages] == [("user", "修复登录"), ("assistant", "已修复")]
    assert {m.session_id for m in messages} == {"mvs_abc"}
    assert all(m.source_agent == "minimax" for m in messages)
    assert messages[0].timestamp.hour == 10


def test_default_config_covers_external_agents():
    assert {"antigravity", "minimax"} <= set(DEFAULT_SOURCE_AGENTS)
    assert DEFAULT_ANTIGRAVITY_ROOTS == (str(Path.home() / ".gemini/antigravity-cli/brain"),)
    assert DEFAULT_MINIMAX_ROOTS == (str(Path.home() / ".minimax/v2/sessions"),)


def test_environment_overrides_external_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("MEMORYBRIDGE_SUMMARY_ANTIGRAVITY_ROOTS", f"{tmp_path}/a, {tmp_path}/b")
    monkeypatch.setenv("MEMORYBRIDGE_SUMMARY_MINIMAX_ROOTS", "")
    config = SummaryConfig.from_environment(Settings())
    assert config.antigravity_roots == (tmp_path / "a", tmp_path / "b")
    assert config.minimax_roots == ()


@pytest.mark.asyncio
async def test_run_once_summarizes_external_sessions_and_skips_probes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    brain = tmp_path / "brain"
    long_reply = "已完成排查：" + "细节" * 100
    _write_agy(brain, "conv-real", _agy_rows("<USER_REQUEST>\n排查问题\n</USER_REQUEST>", long_reply))
    _write_agy(brain, "conv-probe", _agy_rows("<USER_REQUEST>\n只回复OK\n</USER_REQUEST>", "OK"))
    # Long probe instructions with a tiny reply are still probes.
    probe = "Read-only connection test. Only call memory_status once. " * 6
    _write_agy(brain, "conv-long-probe", _agy_rows(f"<USER_REQUEST>\n{probe}\n</USER_REQUEST>", "MCP_OK"))
    sessions = tmp_path / "sessions"
    _minimax_session(sessions, "s1", "mvs_real", [
        _mm("user", [{"type": "text", "text": "整理配置"}], MS),
        _mm("assistant", [{"type": "text", "text": long_reply}], MS + 1),
    ])

    async def no_qdrant_messages(*args, **kwargs):
        return []

    summarized: list[str] = []

    async def fake_summary(conversation, *args, **kwargs):
        summarized.append(f"{conversation.source_agent}:{conversation.session_id}")
        return "摘要", 1

    monkeypatch.setattr("memorybridge.daily_summary.collect_qdrant_messages", no_qdrant_messages)
    monkeypatch.setattr("memorybridge.daily_summary.summarize_conversation", fake_summary)
    settings = Settings(spool_dir=tmp_path / "spool")
    config = SummaryConfig(cweb_state_dirs=(),
        state_path=tmp_path / "state.json",
        codex_roots=(),
        claude_roots=(),
        antigravity_roots=(brain,),
        minimax_roots=(sessions,),
        source_agents=("codex", "antigravity", "minimax"),
    )

    first = await run_once(settings, config, TARGET)
    second = await run_once(settings, config, TARGET)

    assert first["antigravity_messages"] == 6
    assert first["minimax_messages"] == 2
    assert first["trivial_skipped"] == 2
    assert first["queued"] == 2
    assert sorted(summarized) == ["antigravity:conv-real", "minimax:mvs_real"]
    assert second["queued"] == 0 and second["skipped"] == 2

    state_completed = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["completed"]
    for probe_sid in ("conv-probe", "conv-long-probe"):
        rec = state_completed[f"2026-09-11:antigravity:{probe_sid}"]
        assert rec["trivial_skipped"] is True
        assert rec["completion_calls"] == 0
        assert rec["completed_at"] and rec["source_digest"]

    # If a trivial session later grows >= 200 assistant reply chars on the same day, it must be summarized.
    _write_agy(
        brain,
        "conv-probe",
        [
            *_agy_rows("<USER_REQUEST>\n只回复OK\n</USER_REQUEST>", "OK"),
            _line(step_index=6, source="MODEL", type="PLANNER_RESPONSE", status="DONE",
                  created_at="2026-09-11T02:02:00Z", content="补充长回复：" + ("详情" * 110)),
        ],
    )
    third = await run_once(settings, config, TARGET)
    assert third["queued"] == 1
    assert third["updated"] == 1
    assert summarized[-1] == "antigravity:conv-probe"

    # Disabled sources are not scanned at all.
    disabled = await run_once(settings, SummaryConfig(cweb_state_dirs=(),
        state_path=tmp_path / "state2.json", codex_roots=(), claude_roots=(),
        antigravity_roots=(brain,), minimax_roots=(sessions,), source_agents=("codex",),
    ), TARGET)
    assert disabled["antigravity_messages"] == 0 and disabled["minimax_messages"] == 0



def _dsh_session(root: Path, session_id: str, events: list[dict], *, compress: bool = True) -> Path:
    import subprocess
    directory = root / "--root--" / session_id
    directory.mkdir(parents=True, exist_ok=True)
    raw_lines = "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n"
    if compress:
        out = directory / "session.v4.jsonl.zstd"
        subprocess.run(["zstd", "-q", "-f", "-o", str(out)], input=raw_lines.encode("utf-8"), check=True)
        return out
    out = directory / "session.v4.jsonl"
    out.write_text(raw_lines, encoding="utf-8")
    return out


def test_collect_dsh_extracts_human_user_and_assistant_text_and_dedupes_forks(tmp_path: Path):
    root = tmp_path / "dsh_sessions"
    events_parent = [
        {"type": "session", "version": 4, "id": "dsh-sess-1", "createdAt": MS},
        {"type": "user/message", "seq": 1, "time": MS, "data": {
            "id": "u-1", "role": "user", "source": {"kind": "user"},
            "content": [{"type": "text", "text": HANDOFF + "检查 dsh 记忆同步"}],
        }},
        {"type": "user/message", "seq": 2, "time": MS + 1, "data": {
            "id": "u-ctx", "role": "user", "source": {"kind": "time-context"},
            "content": [{"type": "text", "text": "Time sampled while preparing turn 1"}],
        }},
        {"type": "user/message", "seq": 3, "time": MS + 2, "data": {
            "id": "u-plan", "role": "user", "source": {"kind": "user"},
            "content": [{"type": "text", "text": "/plan off"}],
        }},
        {"type": "assistant/message", "seq": 4, "time": MS + 3, "data": {
            "turn": 1, "step": 1,
            "message": {"id": "a-think", "role": "assistant", "content": [{"type": "reasoning", "text": "internal"}]},
        }},
        {"type": "assistant/message", "seq": 5, "time": MS + 4, "data": {
            "turn": 1, "step": 2,
            "message": {"id": "a-1", "role": "assistant", "content": [
                {"type": "reasoning", "text": "plan"},
                {"type": "text", "text": "已完成 dsh 原生会话解析：" + "正常" * 110},
            ]},
        }},
    ]
    _dsh_session(root, "dsh-sess-1", events_parent, compress=True)
    # Forked child inherits u-1 and a-1 then adds u-2 / a-2
    events_fork = events_parent + [
        {"type": "session/end-seed", "seq": 6, "time": MS + 5, "data": {"inherited": True}},
        {"type": "user/message", "seq": 7, "time": MS + 10, "data": {
            "id": "u-2", "role": "user", "source": {"kind": "user"},
            "content": [{"type": "text", "text": "继续验证压缩去重"}],
        }},
        {"type": "assistant/message", "seq": 8, "time": MS + 11, "data": {
            "turn": 2, "step": 1,
            "message": {"id": "a-2", "role": "assistant", "content": [{"type": "text", "text": "去重通过：" + "确认" * 110}]},
        }},
    ]
    _dsh_session(root, "dsh-sess-fork", events_fork, compress=True)

    assert "dsh" in DEFAULT_SOURCE_AGENTS
    assert DEFAULT_DSH_ROOTS == (str(Path.home() / ".dsh/sessions"),)

    msgs = collect_dsh_messages((root,), TARGET, ZONE)
    assert [(m.role, m.content[:10]) for m in msgs] == [
        ("user", "检查 dsh 记忆同"),
        ("assistant", "已完成 dsh 原生"),
        ("user", "继续验证压缩去重"),
        ("assistant", "去重通过：确认确认确"),
    ]


def test_dsh_hook_main_writes_clean_spool_entries(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    import io

    from memorybridge.adapters import dsh_hook_main

    spool_dir = tmp_path / "spool"
    monkeypatch.setenv("MEMORYBRIDGE_SPOOL_DIR", str(spool_dir))
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "dsh-123",
        "turn_id": "t-1",
        "model": "cwx_newapi/qwen3.8-27b",
        "prompt": "<USER_REQUEST>\n" + HANDOFF + "测试原生钩子写入\n</USER_REQUEST>",
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    dsh_hook_main()
    pending = list((spool_dir / "pending").glob("*.json"))
    assert len(pending) == 1
    saved = json.loads(pending[0].read_text(encoding="utf-8"))
    assert saved["source_agent"] == "dsh"
    assert saved["role"] == "user"
    assert saved["content"] == "测试原生钩子写入"


@pytest.mark.asyncio
async def test_run_once_unifies_active_and_archived_cweb_sandbox_without_duplicate_summaries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    import shutil

    codex_root = tmp_path / "codex_sessions" / "2026" / "09" / "11"
    codex_root.mkdir(parents=True)
    agy_root = tmp_path / "agy_brain"
    dsh_root = tmp_path / "dsh_sessions"
    minimax_root = tmp_path / "minimax_sessions"
    cweb_state = tmp_path / "cweb-state"
    (cweb_state / "external-turns").mkdir(parents=True)

    # Active sandbox thread + bound AGY + DSH + MiniMax session IDs
    (cweb_state / "sandbox-sessions.json").write_text(json.dumps({
        "version": 1,
        "sessions": {
            "tid-sandbox-codex": {"mode": "ephemeral", "createdAt": 1, "lastActiveAt": 1},
        },
    }), encoding="utf-8")
    (cweb_state / "external-turns" / "tid-sandbox-codex.json").write_text(json.dumps({
        "agySessionId": "agy-sandbox-1",
        "dshSessionId": "dsh-sandbox-1",
        "externalTurns": [{"sessionId": "mcode-sandbox-1"}],
    }), encoding="utf-8")

    # Write sandbox AGY session, sandbox MiniMax session, & normal AGY session on target day
    long_reply_sandbox = "已记录沙箱配置方案：" + ("x" * 240)
    long_reply_normal = "常规生产问题根因分析与验证通过：" + ("y" * 240)
    _write_agy(agy_root, "agy-sandbox-1", _agy_rows("<USER_REQUEST>\n沙箱对话按同日规范化提取\n</USER_REQUEST>", long_reply_sandbox))
    _write_agy(agy_root, "agy-normal-1", _agy_rows("<USER_REQUEST>\n常规重要对话\n</USER_REQUEST>", long_reply_normal))
    mm_path = _minimax_session(minimax_root, "mm-sandbox", "mcode-sandbox-1", [
        _mm("user", "沙箱 mcode 消息", MS),
        _mm("assistant", "沙箱回复：" + ("z" * 240), MS + 1000),
    ])

    exempt = collect_cweb_sandbox_session_ids((cweb_state,))
    assert exempt == {"tid-sandbox-codex", "agy-sandbox-1", "dsh-sandbox-1", "mcode-sandbox-1"}
    assert map_cweb_sandbox_sessions((cweb_state,)) == {
        "tid-sandbox-codex": "tid-sandbox-codex",
        "agy-sandbox-1": "tid-sandbox-codex",
        "dsh-sandbox-1": "tid-sandbox-codex",
        "mcode-sandbox-1": "tid-sandbox-codex",
    }
    assert DEFAULT_CWEB_STATE_DIRS == (str(Path.home() / ".local/state/codex-app-server-web"),)

    settings = Settings(spool_dir=tmp_path / "spool", qdrant_url="http://127.0.0.1:9")
    cfg = SummaryConfig(
        codex_roots=(codex_root,),
        claude_roots=(),
        antigravity_roots=(agy_root,),
        minimax_roots=(minimax_root,),
        dsh_roots=(dsh_root,),
        cweb_state_dirs=(cweb_state,),
        state_path=tmp_path / "summary-state.json",
    )

    async def no_qdrant(*args, **kwargs):
        return []

    summarized: list[tuple[str, str, date, int]] = []

    async def fake_summary(group, *args, **kwargs):
        summarized.append((group.source_agent, str(group.session_id), group.day, len(group.messages)))
        return "已提炼核心决定。", 1

    monkeypatch.setattr("memorybridge.daily_summary.collect_qdrant_messages", no_qdrant)
    monkeypatch.setattr("memorybridge.daily_summary.summarize_conversation", fake_summary)

    # 1) While active on TARGET, sandbox turns across engines unify onto cweb-sandbox:tid-sandbox-codex
    dry = await run_once(settings, cfg, TARGET, dry_run=True)
    assert dry["sandbox_exempt_skipped"] == 0
    assert dry["sandbox_active_groups"] == 1
    assert dry["groups_found"] == 2
    by_sid = {g["session_id"]: g for g in dry["groups"]}
    assert set(by_sid) == {"cweb-sandbox:tid-sandbox-codex", "agy-normal-1"}
    assert by_sid["cweb-sandbox:tid-sandbox-codex"]["messages"] == 4

    # 2) Run actual 03:05 extraction while active -> both summarized once
    active_run = await run_once(settings, cfg, TARGET, dry_run=False)
    assert active_run["queued"] == 2
    assert len(summarized) == 2

    # 3) Simulate 24h cleanup: remove active engine transcripts/sandbox entry & write archive sqlite
    shutil.rmtree(agy_root / "agy-sandbox-1")
    shutil.rmtree(mm_path.parent)
    (cweb_state / "sandbox-sessions.json").write_text(json.dumps({"version": 1, "sessions": {}}), encoding="utf-8")
    db = sqlite3.connect(cweb_state / "sandbox-history.sqlite")
    db.executescript(
        "CREATE TABLE cycles(id TEXT PRIMARY KEY, group_id TEXT NOT NULL, committed_at INTEGER NOT NULL, digest TEXT NOT NULL);"
        "CREATE TABLE turns(id TEXT PRIMARY KEY, cycle_id TEXT NOT NULL, group_id TEXT NOT NULL, ordinal INTEGER NOT NULL, started_at REAL NOT NULL, data TEXT NOT NULL);"
    )
    archived_payload = {
        "items": [
            {"id": "u1", "type": "userMessage", "text": "沙箱对话按同日规范化提取"},
            {"id": "a1", "type": "agentMessage", "text": long_reply_sandbox},
        ]
    }
    db.execute("INSERT INTO cycles VALUES(?,?,?,?)", ("tid-sandbox-codex", "tid-sandbox-codex", MS + 90_000_000, "d1"))
    db.execute(
        "INSERT INTO turns VALUES(?,?,?,?,?,?)",
        ("t-1", "tid-sandbox-codex", "tid-sandbox-codex", 0, MS / 1000, json.dumps(archived_payload)),
    )
    db.commit()
    db.close()

    before = len(summarized)
    after_target = await run_once(settings, cfg, TARGET, dry_run=False)
    after_next = await run_once(settings, cfg, TARGET + timedelta(days=1), dry_run=False)
    assert after_target["queued"] == 0
    assert after_next["queued"] == 0
    assert len(summarized) == before, "archived day already summarized while active must not duplicate"
