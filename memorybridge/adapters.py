from __future__ import annotations

import json
import os
import socket
import sys
from pathlib import Path
from typing import Any

from .config import Settings
from .models import MemoryPut, content_hash
from .spool import LocalSpool


def _codex_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    values = {
        "turn_id": payload.get("turn_id"),
        "model": payload.get("model"),
        "cwd": payload.get("cwd"),
        "permission_mode": payload.get("permission_mode"),
        "hook_event_name": payload.get("hook_event_name"),
    }
    return {key: value for key, value in values.items() if value is not None}


def codex_hook_main() -> None:
    """Codex capture hook: fsync locally only; never wait on MCP or Qdrant.

    UserPromptSubmit and Stop close the hard-crash window by durably capturing the
    current user/assistant turn before SessionEnd. SessionEnd additionally queues
    Codex's persisted transcript as an idempotent reconciliation/backfill source.
    """
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return
        raw_spool = os.getenv("MEMORYBRIDGE_SPOOL_DIR", "").strip()
        spool_root = Path(os.path.expanduser(raw_spool)) if raw_spool else Settings().spool_dir
        spool = LocalSpool(spool_root)
        event = str(payload.get("hook_event_name") or "")
        session_id = str(payload.get("session_id") or "") or None
        turn_id = str(payload.get("turn_id") or "") or None
        device = socket.gethostname()

        if event == "UserPromptSubmit":
            content = payload.get("prompt")
            if isinstance(content, str) and content:
                key = f"codex:{session_id or ''}:{turn_id or ''}:user"
                spool.put(
                    MemoryPut(
                        content=content,
                        source_agent="codex",
                        source_device=device,
                        session_id=session_id,
                        role="user",
                        metadata=_codex_metadata(payload),
                        idempotency_key=key,
                    )
                )
            return

        if event == "Stop":
            content = payload.get("last_assistant_message")
            if isinstance(content, str) and content:
                key = f"codex:{session_id or ''}:{turn_id or ''}:assistant"
                spool.put(
                    MemoryPut(
                        content=content,
                        source_agent="codex",
                        source_device=device,
                        session_id=session_id,
                        role="assistant",
                        metadata=_codex_metadata(payload),
                        idempotency_key=key,
                    )
                )
            return

        if event == "SessionEnd":
            path = payload.get("transcript_path")
            if not isinstance(path, str) or not path:
                return
            spool.queue_transcript(
                agent="codex",
                path=Path(path),
                session_id=session_id,
                source_device=device,
            )
    except Exception:
        # Host hooks are reliability boundaries: a capture bug must never kill Codex.
        # User/assistant turns already captured by earlier hooks remain in local spool;
        # Codex also keeps its transcript for later reconciliation.
        return


def _claude_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    values = {
        "prompt_id": payload.get("prompt_id"),
        "cwd": payload.get("cwd"),
        "permission_mode": payload.get("permission_mode"),
        "hook_event_name": payload.get("hook_event_name"),
        "agent_id": payload.get("agent_id"),
        "agent_type": payload.get("agent_type"),
        "source": payload.get("source"),
    }
    return {key: value for key, value in values.items() if value is not None}


def _claude_turn_key(session_id: str, prompt_id: str | None, content: str, role: str) -> str:
    # Claude Code has no turn_id. prompt_id identifies the turn when present; otherwise the
    # content digest keeps retries of the same hook payload idempotent.
    turn = prompt_id or content_hash(content)
    return f"claude-code:{session_id}:{turn}:{role}"


def _is_task_notification(content: str) -> bool:
    # The host injects background-task completions as user turns; they are machine output, not input.
    return content.lstrip().startswith("<task-notification>")


def _claude_transcript_is_explicitly_nonpersistent(path: Path) -> bool:
    # Opt out only at an explicitly nonpersistent producer. A missing transcript
    # alone may just be waiting for the runtime's final flush. Existing sources
    # and uncertain filesystem outcomes must keep their reconciliation reference.
    if os.environ.get("MEMORYBRIDGE_TRANSCRIPT_PERSISTENCE") != "none":
        return False
    try:
        path.stat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def claude_code_hook_main() -> None:
    """Claude Code capture hook: fsync locally only; never wait on MCP or Qdrant.

    Mirrors codex_hook_main. UserPromptSubmit captures human/SDK prompts (automatic
    wakeups and system-injected prompts are skipped), Stop captures the assistant
    reply, and SessionEnd queues the persisted transcript as a reconciliation source.
    """
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return
        raw_spool = os.getenv("MEMORYBRIDGE_SPOOL_DIR", "").strip()
        spool_root = Path(os.path.expanduser(raw_spool)) if raw_spool else Settings().spool_dir
        spool = LocalSpool(spool_root)
        event = str(payload.get("hook_event_name") or "")
        session_id = str(payload.get("session_id") or "") or None
        prompt_id_value = payload.get("prompt_id")
        prompt_id = str(prompt_id_value) if prompt_id_value else None
        device = socket.gethostname()

        if event == "UserPromptSubmit":
            source = payload.get("source")
            if source is not None and source not in ("user", "sdk"):
                return
            content = payload.get("prompt")
            if isinstance(content, str) and content and not _is_task_notification(content):
                spool.put(
                    MemoryPut(
                        content=content,
                        source_agent="claude-code",
                        source_device=device,
                        session_id=session_id,
                        role="user",
                        metadata=_claude_metadata(payload),
                        idempotency_key=_claude_turn_key(session_id or "", prompt_id, content, "user"),
                    )
                )
            return

        if event == "Stop":
            content = payload.get("last_assistant_message")
            if isinstance(content, str) and content:
                spool.put(
                    MemoryPut(
                        content=content,
                        source_agent="claude-code",
                        source_device=device,
                        session_id=session_id,
                        role="assistant",
                        metadata=_claude_metadata(payload),
                        idempotency_key=_claude_turn_key(session_id or "", prompt_id, content, "assistant"),
                    )
                )
            return

        if event == "SessionEnd":
            path = payload.get("transcript_path")
            if not isinstance(path, str) or not path:
                return
            transcript_path = Path(path)
            if _claude_transcript_is_explicitly_nonpersistent(transcript_path):
                # Fixed-size, metadata-only diagnostic: never include payloads,
                # paths, session IDs, prompts, responses, or environment values.
                print(
                    'memorybridge: {"event":"transcript_reference_skipped",'
                    '"agent":"claude-code","hook_event_name":"SessionEnd",'
                    '"reason":"explicit_nonpersistent_missing_source"}',
                    file=sys.stderr,
                )
                return
            spool.queue_transcript(
                agent="claude-code",
                path=transcript_path,
                session_id=session_id,
                source_device=device,
            )
    except Exception:
        # Host hooks are reliability boundaries: a capture bug must never break Claude Code.
        return



def _dsh_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    values = {
        "turn_id": payload.get("turn_id"),
        "model": payload.get("model"),
        "cwd": payload.get("cwd"),
        "hook_event_name": payload.get("hook_event_name"),
    }
    return {key: value for key, value in values.items() if value is not None}


def dsh_hook_main() -> None:
    """DeepSeek Harness (dsh) capture hook: fsync locally only; never block agent loop."""
    try:
        from .daily_summary import clean_relayed_user_text

        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return
        raw_spool = os.getenv("MEMORYBRIDGE_SPOOL_DIR", "").strip()
        spool_root = Path(os.path.expanduser(raw_spool)) if raw_spool else Settings().spool_dir
        spool = LocalSpool(spool_root)
        event = str(payload.get("hook_event_name") or "")
        session_id = str(payload.get("session_id") or "") or None
        turn_id = str(payload.get("turn_id") or "") or None
        device = socket.gethostname()

        if event == "UserPromptSubmit":
            raw = payload.get("prompt")
            if not isinstance(raw, str):
                return
            content = clean_relayed_user_text(raw).strip()
            if not content or content in ("/plan", "/plan off") or content.startswith("上游流响应超时已自动重连"):
                return
            digest = content_hash(content)
            key = f"dsh:{session_id or ''}:{turn_id or digest}:user:{digest[:16]}"
            spool.put(
                MemoryPut(
                    content=content,
                    source_agent="dsh",
                    source_device=device,
                    session_id=session_id,
                    role="user",
                    metadata=_dsh_metadata(payload),
                    idempotency_key=key,
                )
            )
            return

        if event == "Stop":
            raw = payload.get("last_assistant_message")
            if not isinstance(raw, str):
                return
            content = raw.strip()
            if not content:
                return
            digest = content_hash(content)
            key = f"dsh:{session_id or ''}:{turn_id or digest}:assistant:{digest[:16]}"
            spool.put(
                MemoryPut(
                    content=content,
                    source_agent="dsh",
                    source_device=device,
                    session_id=session_id,
                    role="assistant",
                    metadata=_dsh_metadata(payload),
                    idempotency_key=key,
                )
            )
    except Exception:
        return
