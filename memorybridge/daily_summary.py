"""Daily, local conversation summaries for MemoryBridge.

The summarizer is deliberately outside the capture and indexing reliability path:
capture keeps writing to the local spool even when the language model is down, and
this module only queues a derived summary after the source conversation is already
available locally.  The default run summarizes the previous local calendar day.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .config import Settings
from .grounding import DEFAULT_SUMMARY_HINTS
from .llm_backend import (
    INTERNAL_TASK_MARKER,
    PrimaryLLMConfig,
    PrimaryLLMRunner,
    PrimaryLLMUnavailable,
)
from .models import MemoryPut, utc_now
from .qdrant import QdrantHTTP
from .spool import LocalSpool

DEFAULT_MODEL = "qwen3:4b-instruct"
DEFAULT_BASE_URL = "http://127.0.0.1:11434/v1"
DEFAULT_STATE_PATH = "/var/lib/memorybridge/daily-summary/state.json"
DEFAULT_SOURCE_AGENTS = ("codex", "hermes", "openclaw", "claude-code", "antigravity", "minimax", "dsh", "dots", "muse", "gemini")
DEFAULT_CODEX_ROOTS = (
    str(Path.home() / ".codex/sessions"),
    str(Path.home() / ".codex/archived_sessions"),
)
DEFAULT_CLAUDE_ROOTS = (
    "/var/lib/claude-official-web/.claude/projects",
    str(Path.home() / ".claude/projects"),
)
# Owner-only local homes.  Codex Web collection scopes keep their own homes and
# are intentionally not included, mirroring the Codex root selection above.
DEFAULT_ANTIGRAVITY_ROOTS = (str(Path.home() / ".gemini/antigravity-cli/brain"),)
DEFAULT_MINIMAX_ROOTS = (str(Path.home() / ".minimax/v2/sessions"),)
DEFAULT_DSH_ROOTS = (str(Path.home() / ".dsh/sessions"),)
DEFAULT_DOTS_STATE_PATHS = ("/var/lib/codex-web-dots/state.json",)
DEFAULT_MUSE_STATE_PATHS = ("/var/lib/codex-web-muse-mcp/state.json",)
DEFAULT_GEMINI_STATE_PATHS = ("/var/lib/codex-web-gemini/state.json",)
DEFAULT_CWEB_STATE_DIRS = (str(Path.home() / ".local/state/codex-app-server-web"),)
DEFAULT_MAX_SCAN = 100_000
DEFAULT_MAX_SESSIONS = 200
DEFAULT_CHUNK_CHARS = 2_000
DEFAULT_MAX_MESSAGE_CHARS = 900
DEFAULT_MAX_SESSION_CHARS = 3_600
DEFAULT_MAX_USER_MESSAGE_CHARS = 400
DEFAULT_MAX_ASSISTANT_MESSAGE_CHARS = 280
DEFAULT_MAX_TOKENS = 340
DEFAULT_CHUNK_TOKENS = 96
DEFAULT_TIMEOUT = 240.0
DEFAULT_LOOKBACK_DAYS = 7
SUMMARY_RETRYABLE_HTTP_STATUSES = frozenset({
    408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524,
})
SUMMARY_COMPLETION_ATTEMPTS = 2
CHECKPOINT_RETENTION_DAYS = 30

_TEXT_ITEM_TYPES = {"input_text", "output_text", "text"}
_ROLES = {"user", "assistant"}

# These patterns are intentionally conservative.  The model should receive useful
# prose and project names, but not bearer values, private keys, or password-like
# assignments copied into a conversation.
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----",
    re.IGNORECASE | re.DOTALL,
)
_BEARER_RE = re.compile(r"(?i)(\b(?:bearer|basic)\s+)[^\s,;]+")
_ASSIGNMENT_RE = re.compile(
    r"(?ix)"
    r"(\b(?:api[_-]?key|access[_-]?key|access[_-]?token|auth[_-]?token|bearer[_-]?token|"
    r"password|passwd|passphrase|secret|token|credential|口令|密码)\b\s*(?:=|:|是|为)\s*)"
    r"(['\"]?)([^\s,'\"`;)}\]]{4,})(\2)?"
)
_OPENAI_KEY_RE = re.compile(r"\b(?:sk|sk-proj)-[A-Za-z0-9_-]{12,}")
_GITHUB_TOKEN_RE = re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")
_SLACK_TOKEN_RE = re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b")


@dataclass(frozen=True, slots=True)
class ConversationMessage:
    timestamp: datetime
    role: str
    content: str
    source_agent: str
    session_id: str | None
    source_ref: str


@dataclass(slots=True)
class Conversation:
    source_agent: str
    session_id: str | None
    day: date
    messages: list[ConversationMessage] = field(default_factory=list)
    archive_digest: str | None = None

    @property
    def key(self) -> str:
        return f"{self.day.isoformat()}:{self.source_agent}:{self.session_id or 'day'}"


@dataclass(frozen=True, slots=True)
class SummaryConfig:
    model: str = DEFAULT_MODEL
    base_url: str = DEFAULT_BASE_URL
    api_key: str = ""
    timeout: float = DEFAULT_TIMEOUT
    max_input_chars: int = DEFAULT_CHUNK_CHARS
    max_message_chars: int = DEFAULT_MAX_MESSAGE_CHARS
    max_session_chars: int = DEFAULT_MAX_SESSION_CHARS
    max_user_message_chars: int = DEFAULT_MAX_USER_MESSAGE_CHARS
    max_assistant_message_chars: int = DEFAULT_MAX_ASSISTANT_MESSAGE_CHARS
    max_tokens: int = DEFAULT_MAX_TOKENS
    chunk_tokens: int = DEFAULT_CHUNK_TOKENS
    max_scan: int = DEFAULT_MAX_SCAN
    max_sessions: int = DEFAULT_MAX_SESSIONS
    lookback_days: int = DEFAULT_LOOKBACK_DAYS
    state_path: Path = Path(DEFAULT_STATE_PATH)
    source_agents: tuple[str, ...] = DEFAULT_SOURCE_AGENTS
    codex_roots: tuple[Path, ...] = tuple(Path(value) for value in DEFAULT_CODEX_ROOTS)
    claude_roots: tuple[Path, ...] = tuple(Path(value) for value in DEFAULT_CLAUDE_ROOTS)
    antigravity_roots: tuple[Path, ...] = tuple(Path(value) for value in DEFAULT_ANTIGRAVITY_ROOTS)
    minimax_roots: tuple[Path, ...] = tuple(Path(value) for value in DEFAULT_MINIMAX_ROOTS)
    dsh_roots: tuple[Path, ...] = tuple(Path(value) for value in DEFAULT_DSH_ROOTS)
    dots_state_paths: tuple[Path, ...] = tuple(Path(value) for value in DEFAULT_DOTS_STATE_PATHS)
    muse_state_paths: tuple[Path, ...] = tuple(Path(value) for value in DEFAULT_MUSE_STATE_PATHS)
    gemini_state_paths: tuple[Path, ...] = tuple(Path(value) for value in DEFAULT_GEMINI_STATE_PATHS)
    cweb_state_dirs: tuple[Path, ...] = tuple(Path(value) for value in DEFAULT_CWEB_STATE_DIRS)
    timezone_name: str = "Asia/Shanghai"
    primary: PrimaryLLMConfig = field(default_factory=PrimaryLLMConfig)

    @property
    def effective_model(self) -> str:
        return self.primary.label if self.primary.enabled else self.model

    @classmethod
    def from_environment(cls, settings: Settings) -> SummaryConfig:
        def integer(name: str, default: int) -> int:
            raw = os.getenv(name, "").strip()
            if not raw:
                return default
            try:
                return max(1, int(raw))
            except ValueError:
                return default

        def floating(name: str, default: float) -> float:
            raw = os.getenv(name, "").strip()
            if not raw:
                return default
            try:
                return max(1.0, float(raw))
            except ValueError:
                return default

        agents = tuple(
            item.strip().lower()
            for item in os.getenv(
                "MEMORYBRIDGE_SUMMARY_SOURCE_AGENTS", ",".join(DEFAULT_SOURCE_AGENTS)
            ).split(",")
            if item.strip()
        )
        raw_roots = os.getenv("MEMORYBRIDGE_SUMMARY_CODEX_ROOTS", ",".join(DEFAULT_CODEX_ROOTS))
        roots = tuple(Path(os.path.expanduser(item.strip())) for item in raw_roots.split(",") if item.strip())
        def path_list(name: str, default: Sequence[str]) -> tuple[Path, ...]:
            raw = os.getenv(name, ",".join(default))
            return tuple(Path(os.path.expanduser(item.strip())) for item in raw.split(",") if item.strip())

        claude_roots = path_list("MEMORYBRIDGE_SUMMARY_CLAUDE_ROOTS", DEFAULT_CLAUDE_ROOTS)
        antigravity_roots = path_list("MEMORYBRIDGE_SUMMARY_ANTIGRAVITY_ROOTS", DEFAULT_ANTIGRAVITY_ROOTS)
        minimax_roots = path_list("MEMORYBRIDGE_SUMMARY_MINIMAX_ROOTS", DEFAULT_MINIMAX_ROOTS)
        dsh_roots = path_list("MEMORYBRIDGE_SUMMARY_DSH_ROOTS", DEFAULT_DSH_ROOTS)
        dots_state_paths = path_list("MEMORYBRIDGE_SUMMARY_DOTS_STATE_PATHS", DEFAULT_DOTS_STATE_PATHS)
        muse_state_paths = path_list("MEMORYBRIDGE_SUMMARY_MUSE_STATE_PATHS", DEFAULT_MUSE_STATE_PATHS)
        gemini_state_paths = path_list("MEMORYBRIDGE_SUMMARY_GEMINI_STATE_PATHS", DEFAULT_GEMINI_STATE_PATHS)
        cweb_state_dirs = path_list("MEMORYBRIDGE_SUMMARY_CWEB_STATE_DIRS", DEFAULT_CWEB_STATE_DIRS)
        timezone_name = (
            os.getenv("MEMORYBRIDGE_SUMMARY_TIMEZONE", "Asia/Shanghai").strip() or "Asia/Shanghai"
        )
        state_path = Path(os.path.expanduser(os.getenv("MEMORYBRIDGE_SUMMARY_STATE", DEFAULT_STATE_PATH)))
        return cls(
            model=os.getenv("MEMORYBRIDGE_SUMMARY_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL,
            base_url=(
                os.getenv("MEMORYBRIDGE_SUMMARY_BASE_URL", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
            ).rstrip("/"),
            api_key=os.getenv("MEMORYBRIDGE_SUMMARY_API_KEY", "").strip() or settings.embed_api_key,
            timeout=floating("MEMORYBRIDGE_SUMMARY_TIMEOUT", DEFAULT_TIMEOUT),
            max_input_chars=integer("MEMORYBRIDGE_SUMMARY_CHUNK_CHARS", DEFAULT_CHUNK_CHARS),
            max_message_chars=integer("MEMORYBRIDGE_SUMMARY_MAX_MESSAGE_CHARS", DEFAULT_MAX_MESSAGE_CHARS),
            max_session_chars=integer("MEMORYBRIDGE_SUMMARY_MAX_SESSION_CHARS", DEFAULT_MAX_SESSION_CHARS),
            max_user_message_chars=integer(
                "MEMORYBRIDGE_SUMMARY_MAX_USER_MESSAGE_CHARS", DEFAULT_MAX_USER_MESSAGE_CHARS
            ),
            max_assistant_message_chars=integer(
                "MEMORYBRIDGE_SUMMARY_MAX_ASSISTANT_MESSAGE_CHARS", DEFAULT_MAX_ASSISTANT_MESSAGE_CHARS
            ),
            max_tokens=integer("MEMORYBRIDGE_SUMMARY_MAX_TOKENS", DEFAULT_MAX_TOKENS),
            chunk_tokens=integer("MEMORYBRIDGE_SUMMARY_CHUNK_TOKENS", DEFAULT_CHUNK_TOKENS),
            max_scan=integer("MEMORYBRIDGE_SUMMARY_MAX_SCAN", DEFAULT_MAX_SCAN),
            max_sessions=integer("MEMORYBRIDGE_SUMMARY_MAX_SESSIONS", DEFAULT_MAX_SESSIONS),
            lookback_days=integer("MEMORYBRIDGE_SUMMARY_LOOKBACK_DAYS", DEFAULT_LOOKBACK_DAYS),
            state_path=state_path,
            source_agents=agents or DEFAULT_SOURCE_AGENTS,
            codex_roots=roots,
            claude_roots=claude_roots,
            antigravity_roots=antigravity_roots,
            minimax_roots=minimax_roots,
            dsh_roots=dsh_roots,
            dots_state_paths=dots_state_paths,
            muse_state_paths=muse_state_paths,
            gemini_state_paths=gemini_state_paths,
            cweb_state_dirs=cweb_state_dirs,
            timezone_name=timezone_name,
            primary=PrimaryLLMConfig.from_environment(),
        )


def local_timezone(name: str) -> tzinfo:
    try:
        return ZoneInfo(name)
    except Exception:
        return datetime.now().astimezone().tzinfo or UTC


def parse_timestamp(value: Any, zone: tzinfo, fallback: datetime | None = None) -> datetime | None:
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value, UTC).astimezone(zone)
        except (OverflowError, OSError, ValueError):
            return fallback
    if not isinstance(value, str) or not value.strip():
        return fallback
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return fallback
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    return parsed.astimezone(zone)


def redact_secrets(text: str) -> str:
    """Remove common credential forms before text reaches the summarizer."""
    if not text:
        return ""
    redacted = _PRIVATE_KEY_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    redacted = _BEARER_RE.sub(r"\1[REDACTED]", redacted)

    def replace_assignment(match: re.Match[str]) -> str:
        return f"{match.group(1)}[REDACTED]"

    redacted = _ASSIGNMENT_RE.sub(replace_assignment, redacted)
    redacted = _OPENAI_KEY_RE.sub("[REDACTED_API_KEY]", redacted)
    redacted = _GITHUB_TOKEN_RE.sub("[REDACTED_GITHUB_TOKEN]", redacted)
    redacted = _SLACK_TOKEN_RE.sub("[REDACTED_SLACK_TOKEN]", redacted)
    return redacted


def _content_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if not isinstance(item, dict):
                continue
            if item.get("type") in _TEXT_ITEM_TYPES and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(part for part in parts if part)
    if isinstance(value, dict) and isinstance(value.get("text"), str):
        return value["text"]
    return ""


def _jsonl_files(roots: Sequence[Path]) -> Iterator[Path]:
    seen: set[Path] = set()
    for root in roots:
        try:
            if root.is_file() and root.suffix == ".jsonl":
                resolved = root.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    yield root
                continue
            if not root.is_dir():
                continue
            for path in root.rglob("*.jsonl"):
                try:
                    resolved = path.resolve()
                    if resolved in seen or not path.is_file():
                        continue
                except OSError:
                    continue
                seen.add(resolved)
                yield path
        except OSError:
            # Optional transcript roots may belong to another runtime user.
            # Both initial probes and lazy directory traversal can fail.
            continue


def parse_codex_transcript(
    path: Path,
    target: date,
    zone: tzinfo,
) -> list[ConversationMessage]:
    """Extract only user/assistant text from a Codex JSONL transcript."""
    try:
        fallback = datetime.fromtimestamp(path.stat().st_mtime, zone)
    except OSError:
        fallback = datetime.now(zone)
    session_id: str | None = None
    rows: list[tuple[datetime, str, str, int]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line_number, line in enumerate(handle, start=1):
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                payload = row.get("payload")
                if not isinstance(payload, dict):
                    continue
                if row.get("type") == "session_meta":
                    raw_sid = payload.get("session_id")
                    raw_id = payload.get("id")
                    value = raw_sid or raw_id
                    if isinstance(value, str) and value:
                        session_id = value
                    continue
                role = payload.get("role")
                if role not in _ROLES:
                    continue
                content = _content_text(payload.get("content"))
                if not content.strip():
                    continue
                timestamp = parse_timestamp(row.get("timestamp") or payload.get("timestamp"), zone, fallback)
                if timestamp is None or timestamp.date() != target:
                    continue
                rows.append((timestamp, role, content, line_number))
    except OSError:
        return []
    resolved_session = session_id or path.stem
    return [
        ConversationMessage(
            timestamp=timestamp,
            role=role,
            content=content,
            source_agent="codex",
            session_id=resolved_session,
            source_ref=f"codex-file:{path.name}:{line_number}",
        )
        for timestamp, role, content, line_number in rows
    ]


def collect_codex_messages(
    roots: Sequence[Path],
    target: date,
    zone: tzinfo,
) -> list[ConversationMessage]:
    messages: list[ConversationMessage] = []
    for path in _jsonl_files(roots):
        messages.extend(
            parse_codex_transcript(path, target, zone)
        )
    return messages


def parse_claude_transcript(
    path: Path,
    target: date,
    zone: tzinfo,
) -> list[ConversationMessage]:
    """Extract only user/assistant text from a Claude Code JSONL transcript.

    Tool calls/results, thinking blocks, sidechain (sub-agent) and meta entries are skipped.
    """
    try:
        fallback = datetime.fromtimestamp(path.stat().st_mtime, zone)
    except OSError:
        fallback = datetime.now(zone)
    rows: list[tuple[datetime, str, str, int, str | None]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line_number, line in enumerate(handle, start=1):
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                role = row.get("type")
                if role not in _ROLES:
                    continue
                if row.get("isSidechain") is True or row.get("isMeta") is True:
                    continue
                message = row.get("message")
                if not isinstance(message, dict):
                    continue
                content = _content_text(message.get("content"))
                if not content.strip():
                    continue
                timestamp = parse_timestamp(row.get("timestamp"), zone, fallback)
                if timestamp is None or timestamp.date() != target:
                    continue
                session_value = row.get("sessionId")
                session_id = session_value if isinstance(session_value, str) and session_value else None
                rows.append((timestamp, role, content, line_number, session_id))
    except OSError:
        return []
    return [
        ConversationMessage(
            timestamp=timestamp,
            role=role,
            content=content,
            source_agent="claude-code",
            session_id=session_id or path.stem,
            source_ref=f"claude-file:{path.name}:{line_number}",
        )
        for timestamp, role, content, line_number, session_id in rows
    ]


def collect_claude_messages(
    roots: Sequence[Path],
    target: date,
    zone: tzinfo,
) -> list[ConversationMessage]:
    messages: list[ConversationMessage] = []
    for path in _jsonl_files(roots):
        messages.extend(
            parse_claude_transcript(path, target, zone)
        )
    return messages


# Codex Web relays earlier turns from other engines into Antigravity/MiniMax
# prompts.  Those relayed summaries already belong to their own source sessions,
# so only the user's actual request is kept for these external transcripts.
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
_HANDOFF_BLOCK_RE = re.compile(
    r"\[(?:前序轮次（由 [^\n]*? 在同一工作区执行）摘要：|已压缩的前序[^\n]*?（Compacted Context）：)"
    r".*?\](?=\n\n|\s*\Z)",
    re.DOTALL,
)
_SETTINGS_SNAPSHOT_RE = re.compile(
    r"Current user-maintained [\w-]+ settings \(revision \d+\)\.\s*"
    r"(?:This snapshot supersedes earlier settings from this source\.[^\n]*\s*)?"
    r"(?:No saved content is currently configured in this scope\.[^\n]*\s*)?"
)
_RELAY_WRAPPER_RE = re.compile(
    r"^\s*【转交消息】(?:附注：)?以下是原始内容：\s*"
)


def clean_relayed_user_text(text: str) -> str:
    """Return only the user's own request from an Antigravity/MiniMax user turn."""
    if not text:
        return ""
    match = _USER_REQUEST_RE.search(text)
    value = match.group(1) if match else text
    value = _SYSTEM_REMINDER_RE.sub("", value)
    value = _HANDOFF_BLOCK_RE.sub("", value)
    value = _SETTINGS_SNAPSHOT_RE.sub("", value)
    value = _RELAY_WRAPPER_RE.sub("", value)
    return re.sub(r"\n{3,}", "\n\n", value).strip()


def _antigravity_transcripts(roots: Sequence[Path]) -> Iterator[tuple[Path, str]]:
    seen: set[Path] = set()
    for root in roots:
        try:
            if not root.is_dir():
                continue
            for logs in sorted(root.glob("*/.system_generated/logs")):
                # The compact transcript truncates long fields; prefer the full one.
                for name in ("transcript_full.jsonl", "transcript.jsonl"):
                    candidate = logs / name
                    try:
                        if not candidate.is_file():
                            continue
                        resolved = candidate.resolve()
                    except OSError:
                        continue
                    if resolved not in seen:
                        seen.add(resolved)
                        yield candidate, logs.parent.parent.name
                    break
        except OSError:
            continue


def parse_antigravity_transcript(
    path: Path,
    target: date,
    zone: tzinfo,
    session_id: str | None = None,
) -> list[ConversationMessage]:
    """Extract user requests and final model replies from an Antigravity transcript.

    Tool calls, tool output, thinking and system notices are skipped.
    """
    resolved_session = session_id or path.parent.parent.parent.name
    messages: list[ConversationMessage] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line_number, line in enumerate(handle, start=1):
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict) or row.get("status") not in (None, "DONE"):
                    continue
                kind, source = row.get("type"), row.get("source")
                if kind == "USER_INPUT" and source == "USER_EXPLICIT":
                    role = "user"
                elif kind == "PLANNER_RESPONSE" and source == "MODEL":
                    role = "assistant"
                else:
                    continue
                raw = row.get("content")
                if not isinstance(raw, str):
                    continue
                if role == "user" and raw.lstrip().startswith(INTERNAL_TASK_MARKER):
                    # Never capture MemoryBridge's own internal headless agy summarizer/consolidation prompts.
                    return []
                content = clean_relayed_user_text(raw) if role == "user" else raw.strip()
                if not content:
                    continue
                timestamp = parse_timestamp(row.get("created_at"), zone)
                if timestamp is None or timestamp.date() != target:
                    continue
                step = row.get("step_index")
                ref = step if isinstance(step, int) else f"l{line_number}"
                messages.append(
                    ConversationMessage(
                        timestamp=timestamp,
                        role=role,
                        content=content,
                        source_agent="antigravity",
                        session_id=resolved_session,
                        source_ref=f"antigravity-file:{resolved_session}:{ref}",
                    )
                )
    except OSError:
        return []
    return messages


def collect_antigravity_messages(
    roots: Sequence[Path],
    target: date,
    zone: tzinfo,
) -> list[ConversationMessage]:
    messages: list[ConversationMessage] = []
    for path, session_id in _antigravity_transcripts(roots):
        messages.extend(
            parse_antigravity_transcript(
                path, target, zone, session_id
            )
        )
    return messages


def _minimax_message_files(roots: Sequence[Path]) -> Iterator[Path]:
    seen: set[Path] = set()
    for root in roots:
        try:
            if not root.is_dir():
                continue
            for path in root.rglob("messages.jsonl"):
                try:
                    resolved = path.resolve()
                    if resolved in seen or not path.is_file():
                        continue
                except OSError:
                    continue
                seen.add(resolved)
                yield path
        except OSError:
            continue


def _minimax_manifest_info(path: Path) -> tuple[str, str | None]:
    try:
        manifest = json.loads((path.parent / "manifest.json").read_text(encoding="utf-8"))
        if isinstance(manifest, dict):
            value = manifest.get("sessionId")
            cwd = manifest.get("cwd") or manifest.get("workingDirectory")
            sid = value if isinstance(value, str) and value else path.parent.name
            return sid, (cwd if isinstance(cwd, str) and cwd else None)
    except (OSError, ValueError):
        pass
    return path.parent.name, None


def parse_minimax_transcript(
    path: Path,
    target: date,
    zone: tzinfo,
) -> list[ConversationMessage]:
    """Extract only user/assistant text from a MiniMax Code session ``messages.jsonl``.

    Thinking blocks, tool calls, tool results and runtime reminders are skipped.
    """
    session_id, cwd = _minimax_manifest_info(path)
    messages: list[ConversationMessage] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line_number, line in enumerate(handle, start=1):
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                message = row.get("message") if isinstance(row, dict) else None
                if not isinstance(message, dict):
                    continue
                role = message.get("role")
                if role not in _ROLES:
                    continue
                content = _content_text(message.get("content"))
                if role == "user":
                    content = clean_relayed_user_text(content)
                content = content.strip()
                if not content:
                    continue
                stamp = message.get("timestamp")
                if isinstance(stamp, (int, float)) and stamp > 100_000_000_000:
                    stamp = stamp / 1000  # epoch milliseconds
                timestamp = parse_timestamp(stamp, zone)
                if timestamp is None or timestamp.date() != target:
                    continue
                messages.append(
                    ConversationMessage(
                        timestamp=timestamp,
                        role=role,
                        content=content,
                        source_agent="minimax",
                        session_id=session_id,
                        source_ref=f"minimax-file:{path.parent.name}:{line_number}",
                    )
                )
    except OSError:
        return []
    return messages


def collect_minimax_messages(
    roots: Sequence[Path],
    target: date,
    zone: tzinfo,
) -> list[ConversationMessage]:
    messages: list[ConversationMessage] = []
    for path in _minimax_message_files(roots):
        messages.extend(
            parse_minimax_transcript(path, target, zone)
        )
    return messages


# Codex Web regularly opens Antigravity/MiniMax sessions for login and
# connectivity probes ("reply OK", "call memory_status once").  Their prompts can
# be long, but the agent's replies stay tiny, so the reply size is the signal.
_DSH_LOG_RE = re.compile(r"^session\.v(\d+)\.jsonl(\.zstd)?\Z")
_DSH_RECONNECT_PREFIX = "上游流响应超时已自动重连"
_DSH_MAX_DECOMPRESSED_BYTES = 128 * 1024 * 1024


def _dsh_session_files(roots: Sequence[Path]) -> Iterator[Path]:
    seen_dirs: set[Path] = set()
    for root in roots:
        try:
            if not root.is_dir():
                continue
            candidates_by_dir: dict[Path, list[tuple[int, int, Path]]] = {}
            for path in root.rglob("session.v*.jsonl*"):
                match = _DSH_LOG_RE.match(path.name)
                if not match:
                    continue
                try:
                    if path.is_symlink() or not path.is_file():
                        continue
                    parent = path.parent.resolve()
                except OSError:
                    continue
                version = int(match.group(1))
                is_zstd = 1 if match.group(2) else 0
                candidates_by_dir.setdefault(parent, []).append((version, is_zstd, path))
            for parent in sorted(candidates_by_dir):
                if parent in seen_dirs:
                    continue
                seen_dirs.add(parent)
                best = max(candidates_by_dir[parent], key=lambda item: (item[0], item[1]))[2]
                yield best
        except OSError:
            continue


def _read_dsh_lines(path: Path) -> list[str]:
    if path.name.endswith(".zstd"):
        import subprocess
        result = subprocess.run(
            ["zstd", "-dc", "--", str(path)],
            check=False,
            capture_output=True,
            timeout=30,
        )
        if result.returncode != 0 or len(result.stdout) > _DSH_MAX_DECOMPRESSED_BYTES:
            return []
        return result.stdout.decode("utf-8", errors="replace").splitlines()
    if path.stat().st_size > _DSH_MAX_DECOMPRESSED_BYTES:
        return []
    return path.read_text(encoding="utf-8", errors="replace").splitlines()


def _dsh_assistant_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
    return "\n\n".join(parts).strip()


def parse_dsh_transcript(
    path: Path,
    target: date,
    zone: tzinfo,
) -> list[ConversationMessage]:
    """Extract human user requests and final assistant replies from a native dsh v4 session log."""
    session_id = path.parent.name
    messages: list[ConversationMessage] = []
    try:
        lines = _read_dsh_lines(path)
    except Exception:
        return []
    for line_number, line in enumerate(lines, start=1):
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        kind = row.get("type")
        if kind == "session":
            raw_id = row.get("id")
            if isinstance(raw_id, str) and raw_id.strip():
                session_id = raw_id.strip()
            continue
        data = row.get("data")
        if not isinstance(data, dict):
            continue
        if kind == "user/message":
            source = data.get("source")
            if not isinstance(source, dict) or source.get("kind") != "user":
                continue
            content = clean_relayed_user_text(_content_text(data.get("content"))).strip()
            if not content or content in ("/plan", "/plan off") or content.startswith(_DSH_RECONNECT_PREFIX):
                continue
            role = "user"
            msg_id = data.get("id")
        elif kind == "assistant/message":
            message = data.get("message")
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            content = _dsh_assistant_text(message.get("content"))
            if not content:
                continue
            role = "assistant"
            msg_id = message.get("id")
        else:
            continue
        stamp = row.get("time")
        if isinstance(stamp, (int, float)) and stamp > 100_000_000_000:
            stamp = stamp / 1000
        timestamp = parse_timestamp(stamp, zone)
        if timestamp is None or timestamp.date() != target:
            continue
        if isinstance(msg_id, str) and msg_id.strip():
            ref = f"dsh-file:{msg_id.strip()}"
        else:
            digest = hashlib.sha256(f"{row.get('time')}:{role}:{content}".encode("utf-8", errors="replace")).hexdigest()[:24]
            ref = f"dsh-file:{digest}"
        messages.append(
            ConversationMessage(
                timestamp=timestamp,
                role=role,
                content=content,
                source_agent="dsh",
                session_id=session_id,
                source_ref=ref,
            )
        )
    return messages


def collect_dsh_messages(
    roots: Sequence[Path],
    target: date,
    zone: tzinfo,
) -> list[ConversationMessage]:
    seen_refs: set[str] = set()
    messages: list[ConversationMessage] = []
    for path in _dsh_session_files(roots):
        for item in parse_dsh_transcript(path, target, zone):
            if item.source_ref in seen_refs:
                continue
            seen_refs.add(item.source_ref)
            messages.append(item)
    return messages

EXTERNAL_SOURCE_AGENTS = frozenset({"antigravity", "minimax", "dsh"})
EXTERNAL_MIN_REPLY_CHARS = 200


def _is_trivial_external(conversation: Conversation) -> bool:
    if conversation.source_agent not in EXTERNAL_SOURCE_AGENTS:
        return False
    replies = sum(len(m.content) for m in conversation.messages if m.role == "assistant")
    return replies < EXTERNAL_MIN_REPLY_CHARS


def _payload_content(payload: dict[str, Any]) -> str:
    for key in ("content", "text", "memory", "summary", "message"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


async def collect_qdrant_messages(
    settings: Settings,
    target: date,
    zone: tzinfo,
    source_agents: Sequence[str],
    max_scan: int,
) -> list[ConversationMessage]:
    """Read already-captured Hermes/OpenClaw/Codex messages from raw storage."""
    client = QdrantHTTP(settings.qdrant_url, settings.qdrant_api_key, timeout=60)
    try:
        if not await client.collection_exists(settings.write_collection):
            return []
        messages: list[ConversationMessage] = []
        source_set = {item.lower() for item in source_agents}
        offset: str | int | None = None
        scanned = 0
        while scanned < max_scan:
            points, next_offset = await client.scroll(
                settings.write_collection,
                limit=min(500, max_scan - scanned),
                offset=offset,
            )
            if not points:
                break
            for point in points:
                scanned += 1
                payload = point.get("payload") or {}
                agent = str(payload.get("source_agent") or "").strip().lower()
                role = str(payload.get("role") or "").strip().lower()
                if agent not in source_set or role not in _ROLES:
                    continue
                session_value = payload.get("session_id")
                session_id = str(session_value) if session_value else None
                content = _payload_content(payload)
                if not content.strip():
                    continue
                created = parse_timestamp(payload.get("created_at"), zone)
                if created is None or created.date() != target:
                    continue
                point_id = str(point.get("id") or hashlib.sha256(content.encode()).hexdigest()[:16])
                messages.append(
                    ConversationMessage(
                        timestamp=created,
                        role=role,
                        content=content,
                        source_agent=agent,
                        session_id=session_id,
                        source_ref=f"qdrant:{point_id}",
                    )
                )
            if next_offset is None or not points:
                break
            offset = next_offset
        return messages
    finally:
        await client.close()


_FILE_REF_PREFIXES = ("codex-file:", "claude-file:", "antigravity-file:", "minimax-file:", "dsh-file:")


def _dedupe_messages(messages: Iterable[ConversationMessage]) -> list[ConversationMessage]:
    ordered = sorted(messages, key=lambda item: (item.timestamp, item.source_ref))
    file_hashes = {
        (item.role, hashlib.sha256(item.content.encode("utf-8", errors="replace")).hexdigest())
        for item in ordered
        if item.source_ref.startswith(_FILE_REF_PREFIXES)
    }
    seen_refs: set[str] = set()
    result: list[ConversationMessage] = []
    for item in ordered:
        if item.source_ref in seen_refs:
            continue
        digest = hashlib.sha256(item.content.encode("utf-8", errors="replace")).hexdigest()
        if item.source_ref.startswith("qdrant:") and (item.role, digest) in file_hashes:
            continue
        seen_refs.add(item.source_ref)
        result.append(item)
    return result


def group_messages(messages: Iterable[ConversationMessage], target: date) -> list[Conversation]:
    groups: dict[tuple[str, str], Conversation] = {}
    for message in messages:
        agent = message.source_agent.lower()
        session_key = message.session_id or f"day:{target.isoformat()}"
        key = (agent, session_key)
        group = groups.setdefault(
            key,
            Conversation(source_agent=agent, session_id=message.session_id, day=target),
        )
        group.messages.append(message)
    for group in groups.values():
        group.messages = _dedupe_messages(group.messages)
    return sorted(groups.values(), key=lambda item: item.key)


_THINK_BLOCK_RE = re.compile(r"(?is)<think>.*?</think>")
_ENV_BOILERPLATE_RE = re.compile(r"(?is)<(?:environment_context|turn_aborted|permissions instructions)>.*?</(?:environment_context|turn_aborted|permissions instructions)>")
_FENCED_CODE_RE = re.compile(r"```([A-Za-z0-9_+-]*)\n(.*?)```", re.DOTALL)
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$")
_HRULE_RE = re.compile(r"^\s*[-*_]{3,}\s*$")
_UPLOAD_NOTICE_RE = re.compile(
    r"附件已保存到当前工作区（保留\s*\d+\s*天），请读取以下路径：\s*(?:\n\s*-\s*\S+)*",
    re.MULTILINE,
)
_FILE_LINK_RE = re.compile(r"\[([^\]]{1,80})\]\(file://[^)]+\)")
_LONG_URL_RE = re.compile(r"https?://\S{90,}")
_SIGNAL_LINE_RE = re.compile(
    r"(?i)(^\s*(?:#{1,4}\s+|[-*•]\s+|\d+\.\s+)|"
    r"(?:结论|摘要|总结|已完成|已修复|已部署|已上线|已清理|已停用|已合并|已验证|关键决定|决定|根因|下一步|未解决|注意|警告|失败|报错|"
    r"summary|conclusion|completed|fixed|deployed|decision|root cause|next step|blocked|error))"
)


def _trim_at_boundary(text: str, limit: int) -> str:
    """Trim text cleanly without cutting mid-word, mid-timestamp (08:30), or mid-identifier."""
    cleaned = (text or "").strip()
    if limit <= 0 or len(cleaned) <= limit:
        return cleaned
    window = cleaned[:limit]
    # Prefer cutting at sentence or newline boundary in the back half of the window.
    min_cut = max(1, int(limit * 0.55))
    for sep in ("\n", "。", "；", "！", "？", ". ", "; ", "，", ", ", " "):
        idx = window.rfind(sep)
        if idx >= min_cut:
            end = idx + (1 if sep in {"。", "；", "！", "？"} else 0)
            return window[:end].rstrip()
    # Avoid splitting inside an ASCII token / timestamp / device ID like "08:30" or "f51767b701".
    cut = limit
    while cut > min_cut and cleaned[cut - 1].isascii() and (cleaned[cut - 1].isalnum() or cleaned[cut - 1] in ":_-./"):
        cut -= 1
    if cut > min_cut:
        return cleaned[:cut].rstrip()
    return window.rstrip()


_PROMPT_ECHO_LINE_RE = re.compile(
    r"^(?:[-*•]\s*)?(?:规则|输出规则)[:：].*(?:专有名词|原文拼写|原文精确拼写|原文保留|已完成|总字数|凭据|私密值|思考过程)"
)
_INLINE_PROMPT_ECHO_RE = re.compile(
    r"\s+(?:规则|输出规则)[:：][^\n]*(?:专有名词|原文拼写|原文精确拼写|原文保留|总字数|凭据或私密值|思考过程)[^\n]*$"
)


def sanitize_summary_output(text: str) -> str:
    """Clean prompt-rule echoes, mid-sentence cutoffs, and unclosed backticks."""
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    lines: list[str] = []
    for raw_line in cleaned.splitlines():
        line = _INLINE_PROMPT_ECHO_RE.sub("", raw_line).rstrip()
        if _PROMPT_ECHO_LINE_RE.match(line.strip()):
            continue
        lines.append(line)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return ""

    # Drop a clearly truncated final bullet when max_tokens cut off mid-clause.
    if len(lines) >= 2:
        last = lines[-1].strip()
        is_bullet = last.startswith(("-", "*", "•"))
        body = last.lstrip("-*• ").strip()
        ends_complete = bool(re.search(r"[。！？.!?）】」』`'\")]$", body))
        dangling_ending = bool(
            re.search(r"(?:[、，,：:/（(\[`—\-]|的|与|和|及|在|对|为|并|将|是|或|以|有|需|未|已|实|热[A-Za-z0-9]*)$", body)
        )
        unclosed_tick = (body.count("`") % 2) == 1
        if is_bullet and (not body or len(body) <= 2 or unclosed_tick or (not ends_complete and dangling_ending)):
            lines.pop()
            # If removing the dangling bullet left an empty section heading at the end, add "- 无".
            while lines and not lines[-1].strip():
                lines.pop()
            if lines and re.match(r"^(?:已完成|关键事实与决定|未解决/后续)[:：]\s*$", lines[-1].strip()):
                lines.append("- 无")

    # Fix any remaining odd backtick count on the final line.
    if lines and (lines[-1].count("`") % 2) == 1:
        lines[-1] = lines[-1].rstrip("`") + "`"
    return "\n".join(lines).strip()


def _collapse_code_fence(match: re.Match[str]) -> str:
    lang = (match.group(1) or "code").strip()
    body = match.group(2) or ""
    if len(body) <= 120:
        return match.group(0)
    lines = body.count("\n") + 1
    return f"[代码块:{lang}, {lines}行已略]"


def distill_message_content(content: str, *, role: str, max_chars: int) -> str:
    """Deterministically strip low-signal noise (code dumps, tables, upload boilerplate)
    while keeping user intent and assistant conclusions intact for fast local CPU summarization.
    """
    text = redact_secrets(content or "")
    text = _THINK_BLOCK_RE.sub("", text)
    text = _ENV_BOILERPLATE_RE.sub("", text)
    text = _UPLOAD_NOTICE_RE.sub("[用户上传附件]", text)
    text = _FENCED_CODE_RE.sub(_collapse_code_fence, text)
    text = _FILE_LINK_RE.sub(r"\1", text)
    text = _LONG_URL_RE.sub("[长链接已略]", text)

    cleaned_lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or _TABLE_SEP_RE.match(line) or _HRULE_RE.match(line):
            continue
        # Compress markdown table rows into compact semicolon text.
        if line.startswith("|") and line.endswith("|") and line.count("|") >= 3:
            cells = [cell.strip() for cell in line.strip("|").split("|") if cell.strip()]
            line = " / ".join(cells)
            if not line:
                continue
        line = re.sub(r"\s{2,}", " ", line)
        cleaned_lines.append(line)

    if not cleaned_lines:
        return ""

    joined = "\n".join(cleaned_lines)
    if max_chars <= 0 or len(joined) <= max_chars:
        return joined

    if role == "user":
        head_budget = max(40, int(max_chars * 0.72))
        tail_budget = max(20, max_chars - head_budget - 5)
        head = _trim_at_boundary(joined, head_budget)
        tail = joined[-tail_budget:].lstrip()
        return head + " […] " + tail

    # Assistant turns often contain multi-kilobyte status reports; prioritize headings,
    # conclusions, bullets and final summary lines before dropping verbose middle prose.
    selected: list[tuple[int, str]] = []
    used = 0
    seen: set[int] = set()

    def try_add(idx: int) -> bool:
        nonlocal used
        if idx in seen:
            return False
        candidate = cleaned_lines[idx]
        line_cap = max(120, max_chars // 2)
        if len(candidate) > line_cap:
            candidate = _trim_at_boundary(candidate, line_cap - 1) + "…"
        extra = len(candidate) + (1 if selected else 0)
        if used + extra > max_chars:
            return False
        seen.add(idx)
        selected.append((idx, candidate))
        used += extra
        return True

    # 1. Always preserve first line (lead conclusion) and last line (final status).
    try_add(0)
    if len(cleaned_lines) > 1:
        try_add(len(cleaned_lines) - 1)
    # 2. Next prefer headings, decisions, and bullet outcomes.
    for idx, line in enumerate(cleaned_lines):
        if _SIGNAL_LINE_RE.search(line):
            try_add(idx)
            if used >= max_chars - 24:
                break
    # 3. Fill any remaining budget in chronological order.
    if used < max_chars - 32:
        for idx in range(len(cleaned_lines)):
            try_add(idx)
            if used >= max_chars - 24:
                break

    if not selected:
        return joined[: max_chars - 1].rstrip() + "…"
    selected.sort(key=lambda item: item[0])
    return "\n".join(line for _, line in selected)


def compact_messages_for_summary(
    messages: Sequence[ConversationMessage],
    *,
    max_session_chars: int,
    max_user_chars: int,
    max_assistant_chars: int,
) -> list[ConversationMessage]:
    """Compress each turn and bound total session input so even marathon 300-turn
    sessions stay within a tight, predictable local CPU call budget (1-4 calls).
    """
    distilled: list[ConversationMessage] = []
    for msg in messages:
        limit = max_user_chars if msg.role == "user" else max_assistant_chars
        compact = distill_message_content(msg.content, role=msg.role, max_chars=limit)
        if not compact:
            continue
        distilled.append(replace(msg, content=compact))

    if not distilled or max_session_chars <= 0:
        return distilled

    total = sum(len(m.content) + 20 for m in distilled)
    if total <= max_session_chars:
        return distilled

    # Preserve chronological arc: opening context (20%), evenly-sampled middle
    # milestones (35%, favoring user prompts), and closing outcomes (45%).
    n = len(distilled)
    keep_indices: set[int] = set()
    used = 0

    def msg_cost(idx: int) -> int:
        return len(distilled[idx].content) + 20

    head_cap = int(max_session_chars * 0.22)
    tail_cap = int(max_session_chars * 0.45)

    head_used = 0
    for idx in range(n):
        c = msg_cost(idx)
        if idx > 0 and head_used + c > head_cap:
            break
        keep_indices.add(idx)
        head_used += c
        used += c

    tail_used = 0
    for idx in range(n - 1, -1, -1):
        if idx in keep_indices:
            break
        c = msg_cost(idx)
        if tail_used > 0 and tail_used + c > tail_cap:
            break
        keep_indices.add(idx)
        tail_used += c
        used += c

    middle = [idx for idx in range(n) if idx not in keep_indices]
    remaining = max(0, max_session_chars - used)
    if middle and remaining > 60:
        # Prefer user turns in the middle, paired with adjacent assistant outcome if space permits.
        user_mid = [idx for idx in middle if distilled[idx].role == "user"]
        pool = user_mid if user_mid else middle
        avg_cost = max(60, sum(msg_cost(i) for i in pool) // max(1, len(pool)))
        target_picks = max(1, remaining // avg_cost)
        step = max(1.0, len(pool) / target_picks)
        pos = 0.0
        while int(pos) < len(pool) and remaining > 40:
            idx = pool[int(pos)]
            c = msg_cost(idx)
            if idx not in keep_indices and c <= remaining:
                keep_indices.add(idx)
                remaining -= c
                nxt = idx + 1
                if (
                    nxt < n
                    and nxt not in keep_indices
                    and distilled[nxt].role == "assistant"
                    and msg_cost(nxt) <= remaining
                ):
                    keep_indices.add(nxt)
                    remaining -= msg_cost(nxt)
            pos += step

    ordered = sorted(keep_indices)
    out: list[ConversationMessage] = []
    prev_idx = -1
    for idx in ordered:
        if prev_idx >= 0 and idx - prev_idx > 1:
            skipped = idx - prev_idx - 1
            out.append(
                ConversationMessage(
                    timestamp=distilled[idx].timestamp,
                    role="assistant",
                    content=f"[…中间略去 {skipped} 条细节往返…]",
                    source_agent=distilled[idx].source_agent,
                    session_id=distilled[idx].session_id,
                    source_ref=f"omitted:{prev_idx}:{idx}",
                )
            )
        out.append(distilled[idx])
        prev_idx = idx
    return out


def _safe_message_content(content: str, max_chars: int) -> str:
    value = redact_secrets(content).strip()
    if len(value) <= max_chars:
        return value
    return value[:max_chars] + "\n[…本条消息已截断…]"


def render_message_chunks(
    messages: Sequence[ConversationMessage], *, max_chars: int, max_message_chars: int
) -> list[str]:
    blocks: list[str] = []
    for message in messages:
        stamp = message.timestamp.strftime("%H:%M:%S")
        prefix = f"[{stamp}] {message.role}: "
        content = redact_secrets(message.content).strip()
        if not content:
            continue
        segment_limit = max(1, min(max_message_chars, max_chars - len(prefix)))
        for start in range(0, len(content), segment_limit):
            block = prefix + content[start : start + segment_limit]
            blocks.append(block[:max_chars])
    chunks: list[str] = []
    current: list[str] = []
    current_size = 0
    for block in blocks:
        size = len(block)
        if current and current_size + size + 2 > max_chars:
            chunks.append("\n\n".join(current))
            current = []
            current_size = 0
        current.append(block)
        current_size += size + 2
    if current:
        chunks.append("\n\n".join(current))
    return chunks


def source_digest(conversation: Conversation) -> str:
    digest = hashlib.sha256()
    for message in conversation.messages:
        digest.update(message.role.encode("utf-8"))
        digest.update(b"\0")
        digest.update(redact_secrets(message.content).strip().encode("utf-8", errors="replace"))
        digest.update(b"\0")
    return digest.hexdigest()


def sandbox_message_fingerprint(message: ConversationMessage) -> str:
    text = message.role + "\0" + redact_secrets(message.content).strip()
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def pending_sandbox_messages(group: Conversation, previous: dict[str, Any]) -> tuple[Conversation, dict[str, int]]:
    """Count covered redacted texts, independent of native IDs and archive timestamps.

    Legacy time-only receipts cannot prove coverage: re-extract once rather than
    silently losing text. Persist coverage only after the durable spool write.
    """
    covered = Counter({k: v for k, v in previous.get("message_fingerprints", {}).items()
                       if isinstance(v, int) and v > 0})
    current: Counter[str] = Counter()
    pending = []
    for message in group.messages:
        key = sandbox_message_fingerprint(message)
        current[key] += 1
        if current[key] > covered[key]:
            pending.append(message)
    return replace(group, messages=pending), dict(covered | current)


SYSTEM_PROMPT = """你是 MemoryBridge 的本地会话整理器。你的任务是把 AI 客户端会话压缩成可检索的长期记忆。
只根据输入内容总结，严禁臆测或编造未出现的信息。不要复述凭据、口令、令牌、私钥或完整的工具输出；如果输入中出现敏感值，用“已脱敏”概括。
专有名词、项目名、店铺名、时间点与设备 ID 必须严格按原文精确拼写，禁止改写（常见实体：{entity_hints}）。
凡涉及用户的设备与项目，按原文保留所有权和责任归属。
优先保留：用户目标、关键事实、已经完成的修改、重要配置/约束、未解决问题和下一步。输出简洁中文，每条完整收尾，不要输出思考过程。""".format(
    entity_hints=os.getenv("MEMORYBRIDGE_ENTITY_HINTS", DEFAULT_SUMMARY_HINTS),
)


def chunk_prompt(conversation: Conversation, chunk: str, index: int, total: int) -> str:
    return (
        f"这是 {conversation.day.isoformat()} 的 {conversation.source_agent} 会话片段 "
        f"（第 {index}/{total} 段）。\n"
        "请用 2-4 条简短要点提取这一段中值得保留的事实、决策、已完成工作、未完成事项和后续动作，"
        "专有名词、时间点和设备 ID 按原文精确保留。"
        "如果没有实质信息，写“无实质信息”。\n\n"
        f"{chunk}"
    )


def final_prompt(conversation: Conversation, material: str) -> str:
    session = conversation.session_id or "同日未标识会话"
    return (
        f"请整理 {conversation.day.isoformat()} 的 {conversation.source_agent} 会话。会话标识：{session}。\n"
        "请严格按以下结构输出：\n"
        "摘要：一到两句概括\n"
        "已完成：\n- ...\n"
        "关键事实与决定：\n- ...\n"
        "未解决/后续：\n- ...\n"
        "规则：只要材料中出现已执行、已修复、已部署、已验证或已确认的动作，必须写入“已完成”（禁止写“无”）；"
        "真正没有内容的栏目才写“无”。每栏 1-3 条简短要点，总字数控制在 220 字以内，确保每一条句末完整收尾。"
        "专有名词、店铺名、时间点按原文精确拼写。不要输出凭据或私密值。\n\n"
        f"会话材料：\n{material}"
    )


def merge_prompt(conversation: Conversation, material: str) -> str:
    return (
        f"这是 {conversation.day.isoformat()} 的 {conversation.source_agent} 会话的多个片段摘要。\n"
        "请合并为更短的事实清单，保留目标、决定、已完成工作和未解决事项，不要臆测，"
        "不要输出凭据或私密值。\n\n"
        f"{material}"
    )


def _completion_text(body: dict[str, Any]) -> str:
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get("message") if isinstance(first.get("message"), dict) else first
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        )
    return ""


async def _complete(
    client: httpx.AsyncClient,
    config: SummaryConfig,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int,
) -> str:
    headers = {"content-type": "application/json"}
    if config.api_key:
        headers["authorization"] = f"Bearer {config.api_key}"
    request = {
        "model": config.model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.0,
        "max_tokens": max_tokens,
    }
    for attempt in range(SUMMARY_COMPLETION_ATTEMPTS):
        try:
            response = await client.post(
                f"{config.base_url}/chat/completions",
                headers=headers,
                json=request,
            )
        except (httpx.TimeoutException, httpx.NetworkError):
            if attempt + 1 == SUMMARY_COMPLETION_ATTEMPTS:
                raise
            await asyncio.sleep(1)
            continue
        if (
            response.status_code in SUMMARY_RETRYABLE_HTTP_STATUSES
            and attempt + 1 < SUMMARY_COMPLETION_ATTEMPTS
        ):
            await asyncio.sleep(1)
            continue
        break
    if response.status_code >= 400:
        raise RuntimeError(f"summary endpoint returned HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError as exc:
        raise RuntimeError("summary endpoint returned invalid JSON") from exc
    content = redact_secrets(_completion_text(body)).strip()
    content = re.sub(r"(?is)<think>.*?</think>", "", content).strip()
    if not content:
        raise RuntimeError("summary endpoint returned an empty completion")
    return content


async def _complete_with_primary(
    client: httpx.AsyncClient,
    config: SummaryConfig,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int,
    primary_runner: PrimaryLLMRunner | None = None,
) -> str:
    if primary_runner is not None and primary_runner.config.enabled:
        if primary_runner.available:
            try:
                raw_primary, _ = await primary_runner.complete(system_prompt, user_prompt)
                content = redact_secrets(raw_primary).strip()
                content = re.sub(r"(?is)<think>.*?</think>", "", content).strip()
                if content:
                    return content
                raise primary_runner._note_failure("agy_empty_after_sanitize")
            except PrimaryLLMUnavailable as exc:
                primary_runner.record_fallback()
                _progress(
                    "primary_llm_fallback",
                    provider=primary_runner.config.provider,
                    primary_model=primary_runner.model_label,
                    fallback_model=config.model,
                    circuit_open=primary_runner.disabled_for_run,
                    reason=str(exc)[:160],
                )
        else:
            primary_runner.record_fallback()
    return await _complete(client, config, system_prompt, user_prompt, max_tokens)


async def summarize_conversation(
    conversation: Conversation, config: SummaryConfig, client: httpx.AsyncClient,
    *,
    checkpoint: CompletionCheckpoint | None = None,
    primary_runner: PrimaryLLMRunner | None = None,
) -> tuple[str, int]:
    async def complete(prompt: str, max_tokens: int) -> str:
        if checkpoint is not None:
            return await checkpoint.complete(client, config, prompt, max_tokens, primary_runner=primary_runner)
        return await _complete_with_primary(client, config, SYSTEM_PROMPT, prompt, max_tokens, primary_runner)

    # Compact noisy assistant essays/code blocks and cap session budget so local
    # CPU models finish every session in 1-4 predictable calls instead of 50+.
    user_cap = max(config.max_user_message_chars, config.max_message_chars) if config.max_input_chars < 400 else config.max_user_message_chars
    asst_cap = max(config.max_assistant_message_chars, config.max_message_chars) if config.max_input_chars < 400 else config.max_assistant_message_chars
    session_cap = config.max_session_chars if config.max_input_chars >= 400 else max(config.max_session_chars, config.max_input_chars * 4)
    compact_messages = compact_messages_for_summary(
        conversation.messages,
        max_session_chars=session_cap,
        max_user_chars=user_cap,
        max_assistant_chars=asst_cap,
    )
    chunks = render_message_chunks(
        compact_messages,
        max_chars=config.max_input_chars,
        max_message_chars=config.max_message_chars,
    )
    if not chunks:
        return "无实质信息。", 0
    if len(chunks) == 1:
        raw_final = await complete(final_prompt(conversation, chunks[0]), config.max_tokens)
        return sanitize_summary_output(raw_final) or raw_final, 1
    partials: list[str] = []
    for index, chunk in enumerate(chunks, start=1):
        partials.append(
            await complete(chunk_prompt(conversation, chunk, index, len(chunks)), config.chunk_tokens)
        )
    calls = len(chunks)
    compact = [_trim_at_boundary(redact_secrets(value), 420) for value in partials if value.strip()]
    merge_limit = max(400, config.max_input_chars - 250)
    while len(compact) > 1:
        batches: list[str] = []
        current: list[str] = []
        current_size = 0
        for index, value in enumerate(compact, start=1):
            block = f"片段摘要 {index}: {value}"
            if current and current_size + len(block) + 2 > merge_limit:
                batches.append("\n\n".join(current))
                current = []
                current_size = 0
            current.append(block)
            current_size += len(block) + 2
        if current:
            batches.append("\n\n".join(current))
        if len(batches) == 1:
            break
        compact = []
        for batch in batches:
            compact.append(
                await complete(merge_prompt(conversation, batch), config.chunk_tokens)
            )
        calls += len(batches)
    material = "\n\n".join(
        f"片段摘要 {index}:\n{_trim_at_boundary(value, 420)}" for index, value in enumerate(compact, start=1)
    )
    raw_final = await complete(final_prompt(conversation, material), config.max_tokens)
    return sanitize_summary_output(raw_final) or raw_final, calls + 1


def _progress(event: str, **fields: Any) -> None:
    # Do not log prompts, summaries, session IDs, endpoints or credentials.
    print(json.dumps({"event": event, **fields}, ensure_ascii=False, sort_keys=True), flush=True)


@dataclass
class CompletionCheckpoint:
    entry: dict[str, Any]
    save: Callable[[], None]
    label: str
    generated: int = 0
    reused: int = 0

    async def complete(
        self,
        client: httpx.AsyncClient,
        config: SummaryConfig,
        prompt: str,
        max_tokens: int,
        *,
        primary_runner: PrimaryLLMRunner | None = None,
    ) -> str:
        # Bind cached output to the exact request and model, including merge/final
        # stages. Store only a digest and redacted output, never source prompts.
        material = [1, config.base_url, config.effective_model, SYSTEM_PROMPT, prompt, max_tokens, 0.0]
        key = hashlib.sha256(json.dumps(material, ensure_ascii=False).encode()).hexdigest()
        answers = self.entry.setdefault("answers", {})
        answer = answers.get(key)
        if isinstance(answer, str) and answer.strip():
            self.reused += 1
        else:
            answer = await _complete_with_primary(
                client,
                config,
                SYSTEM_PROMPT,
                prompt,
                max_tokens,
                primary_runner,
            )
            answers[key] = answer
            self.entry["updated_at"] = utc_now()
            self.save()
            self.generated += 1
        if (self.generated + self.reused) % 10 == 0 or self.generated + self.reused == 1:
            _progress("summary_progress", session=self.label,
                      generated=self.generated, reused=self.reused, saved=len(answers))
        return answer


def _load_state(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "completed": {}}
    if not isinstance(raw, dict) or not isinstance(raw.get("completed"), dict):
        return {"version": 1, "completed": {}}
    return raw


def _write_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    try:
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError:
        pass


@contextlib.contextmanager
def state_lock(path: Path) -> Iterator[bool]:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as handle:
        os.chmod(lock_path, 0o600)
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _created_at(target: date, zone: tzinfo) -> str:
    return datetime.combine(target, time(23, 59, 59), tzinfo=zone).isoformat()


@contextlib.contextmanager
def _open_readonly_sqlite(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Open a SQLite database read-only, falling back to a private temp copy when WAL lives on ReadOnlyPaths."""
    try:
        db = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        except sqlite3.OperationalError:
            db.close()
            raise
    except sqlite3.OperationalError:
        with tempfile.TemporaryDirectory(prefix="mb-ro-sqlite-") as tmpdir:
            tmp_root = Path(tmpdir)
            dst_db = tmp_root / db_path.name
            shutil.copy2(db_path, dst_db)
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{db_path}{suffix}")
                if sidecar.is_file() and not sidecar.is_symlink():
                    shutil.copy2(sidecar, tmp_root / sidecar.name)
            with contextlib.closing(sqlite3.connect(dst_db.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
                yield db
    else:
        with contextlib.closing(db):
            yield db


def map_cweb_sandbox_sessions(state_dirs: Sequence[Path]) -> dict[str, str]:
    """Map active Codex Web sandbox thread IDs and bound external IDs to canonical thread IDs."""
    mapping: dict[str, str] = {}
    for raw_dir in state_dirs:
        try:
            state_dir = raw_dir if isinstance(raw_dir, Path) else Path(str(raw_dir))
            if state_dir.is_symlink() or not state_dir.is_dir():
                continue
            sandbox_file = state_dir / "sandbox-sessions.json"
            if sandbox_file.is_symlink() or not sandbox_file.is_file():
                continue
            doc = json.loads(sandbox_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        sessions = doc.get("sessions") if isinstance(doc, dict) else None
        if not isinstance(sessions, dict):
            continue
        archive = state_dir / "sandbox-history.sqlite"
        if archive.is_file() and not archive.is_symlink() and state_dir.resolve() == state_dir.absolute():
            with _open_readonly_sqlite(archive) as db:
                for (cycle_id,) in db.execute("SELECT id FROM cycles"):
                    mapping[cycle_id] = cycle_id
        ext_dir = state_dir / "external-turns"
        ext_root = ext_dir.resolve() if ext_dir.is_dir() and not ext_dir.is_symlink() else None
        for raw_tid in sessions:
            tid = str(raw_tid or "").strip()
            if not tid:
                continue
            mapping[tid] = tid
            if ext_root is None:
                continue
            safe_tid = os.path.basename(tid)
            if not safe_tid or safe_tid != tid or safe_tid in {".", ".."}:
                continue
            ledger_file = ext_root / f"{safe_tid}.json"
            try:
                if ledger_file.parent.resolve() != ext_root or ledger_file.is_symlink() or not ledger_file.is_file():
                    continue
                ledger = json.loads(ledger_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(ledger, dict):
                continue
            for key in ("agySessionId", "dshSessionId", "mcodeSessionId"):
                val = str(ledger.get(key) or "").strip()
                if val:
                    mapping[val] = tid
            for turn in ledger.get("externalTurns") or ():
                if not isinstance(turn, dict):
                    continue
                for key in ("sessionId", "engineSessionId", "nativeSessionId", "agySessionId", "dshSessionId", "mcodeSessionId"):
                    val = str(turn.get(key) or "").strip()
                    if val:
                        mapping[val] = tid
    return mapping


def collect_cweb_sandbox_session_ids(state_dirs: Sequence[Path]) -> set[str]:
    """Collect active Codex Web sandbox thread IDs and bound external engine session IDs."""
    return set(map_cweb_sandbox_sessions(state_dirs))


def collect_cweb_sandbox_archives(
    config: SummaryConfig, zone: tzinfo, target: date | None = None
) -> list[Conversation]:
    """Read immutable text cycles by turn date using content receipts, never completion time.

    The Web owns this archive. No native engine database or original tool output
    is read here. Unsummarized days retry cleanly even beyond the normal lookback window.
    """
    completed = _load_state(config.state_path).get("completed", {})
    groups: list[Conversation] = []
    for root in config.cweb_state_dirs:
        db_path = root / "sandbox-history.sqlite"
        if not db_path.exists():
            continue
        if root.is_symlink() or db_path.is_symlink() or root.resolve() != root.absolute():
            raise RuntimeError("unsafe sandbox archive location")
        with _open_readonly_sqlite(db_path) as db:
            # Read only metadata until a day's immutable archive receipt is checked.
            # Completed text may be retained for years; never load it all into RAM.
            buckets: dict[tuple[str, date], dict[str, Any]] = {}
            for cycle_id, committed_at, cycle_digest, turn_id, started_at in db.execute(
                "SELECT t.cycle_id, c.committed_at, c.digest, t.id, t.started_at "
                "FROM turns t JOIN cycles c ON c.id = t.cycle_id "
                "ORDER BY c.committed_at, t.cycle_id, t.started_at, t.ordinal, t.id"
            ):
                try:
                    raw_ts = float(started_at or 0)
                except (TypeError, ValueError):
                    raw_ts = 0.0
                sec = (raw_ts / 1000.0 if raw_ts > 1e12 else raw_ts) if raw_ts > 0 else float(committed_at) / 1000.0
                turn_ts = datetime.fromtimestamp(sec, zone)
                turn_day = turn_ts.date()
                if target is not None and turn_day > target:
                    continue
                key = (cycle_id, turn_day)
                bucket = buckets.setdefault(key, {"digest": cycle_digest, "rows": []})
                bucket["rows"].append((turn_ts, turn_id))

            for (cycle_id, turn_day), bucket in buckets.items():
                session_id = "cweb-sandbox:" + cycle_id
                group = Conversation("cweb-sandbox", session_id, turn_day, archive_digest=bucket["digest"])
                prev = completed.get(group.key)
                if isinstance(prev, dict) and prev.get("archive_digest") == group.archive_digest:
                    continue
                for turn_ts, turn_id in bucket["rows"]:
                    raw = db.execute("SELECT data FROM turns WHERE cycle_id = ? AND id = ?", (cycle_id, turn_id)).fetchone()[0]
                    turn = json.loads(raw)
                    for item in turn.get("items", []):
                        if item.get("type") not in {"userMessage", "agentMessage"}:
                            continue
                        content = redact_secrets(str(item.get("text") or ""))
                        if not content.strip():
                            continue
                        group.messages.append(ConversationMessage(
                            turn_ts,
                            "user" if item["type"] == "userMessage" else "assistant",
                            content,
                            "cweb-sandbox",
                            session_id,
                            f"cweb-archive:{cycle_id}:{item.get('id', '')}",
                        ))
                if group.messages:
                    groups.append(group)
                if len(groups) >= config.max_sessions:
                    return groups
    return groups


def collect_dots_messages(
    state_paths: Sequence[Path],
    target: date,
    zone: tzinfo,
) -> list[ConversationMessage]:
    """Read finalized Codex Web Dots messages for one local date without mutating state.json."""
    found: list[ConversationMessage] = []
    for path in state_paths:
        if not path.is_file() or path.is_symlink():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        raw_msgs = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(raw_msgs, list):
            continue
        for item in raw_msgs:
            if not isinstance(item, dict):
                continue
            if item.get("streaming") is True:
                continue
            role = str(item.get("role") or "").strip().lower()
            if role not in _ROLES:
                continue
            ts = parse_timestamp(item.get("updated_at") or item.get("created_at"), zone)
            if ts is None or ts.date() != target:
                continue
            text = redact_secrets(str(item.get("content") or "")).strip()
            if not text:
                continue
            if item.get("proactive"):
                src_tag = str(item.get("source") or "").strip()
                prefix = f"[主动提醒:{src_tag}] " if src_tag else "[主动提醒] "
                text = prefix + text
            thread_id = str(item.get("thread_id") or "main").strip() or "main"
            msg_id = str(item.get("id") or "")
            found.append(
                ConversationMessage(
                    timestamp=ts,
                    role=role,
                    content=text,
                    source_agent="dots",
                    session_id=f"dots:{thread_id}",
                    source_ref=f"{path.name}:{msg_id or thread_id}",
                )
            )
    found.sort(key=lambda item: (item.timestamp, item.source_ref))
    return found


def collect_muse_messages(
    state_paths: Sequence[Path],
    target: date,
    zone: tzinfo,
) -> list[ConversationMessage]:
    """Read finalized Codex Web Muse MCP messages for one local date without mutating state.json."""
    found: list[ConversationMessage] = []
    for path in state_paths:
        if not path.is_file() or path.is_symlink():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        raw_msgs = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(raw_msgs, list):
            continue
        for item in raw_msgs:
            if not isinstance(item, dict):
                continue
            if item.get("final") is False:
                continue
            role = str(item.get("role") or "").strip().lower()
            if role not in _ROLES:
                continue
            ts = parse_timestamp(item.get("updated_at") or item.get("created_at"), zone)
            if ts is None or ts.date() != target:
                continue
            text = redact_secrets(str(item.get("content") or "")).strip()
            if not text:
                continue
            if item.get("proactive"):
                src_tag = str(item.get("source_label") or item.get("source") or "").strip()
                prefix = f"[主动提醒:{src_tag}] " if src_tag else "[主动提醒] "
                text = prefix + text
            thread_id = str(item.get("thread_id") or "main").strip() or "main"
            msg_id = str(item.get("id") or "")
            found.append(
                ConversationMessage(
                    timestamp=ts,
                    role=role,
                    content=text,
                    source_agent="muse",
                    session_id=f"muse:{thread_id}",
                    source_ref=f"{path.name}:{msg_id or thread_id}",
                )
            )
    found.sort(key=lambda item: (item.timestamp, item.source_ref))
    return found



def collect_gemini_messages(
    state_paths: Sequence[Path],
    target: date,
    zone: tzinfo,
) -> list[ConversationMessage]:
    """Read finalized Codex Web Gemini companion messages for one local date without mutating state.json."""
    found: list[ConversationMessage] = []
    for path in state_paths:
        if not path.is_file() or path.is_symlink():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        raw_msgs = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(raw_msgs, list):
            continue
        for item in raw_msgs:
            if not isinstance(item, dict):
                continue
            if item.get("streaming") is True or item.get("final") is False:
                continue
            role = str(item.get("role") or "").strip().lower()
            if role not in _ROLES:
                continue
            ts = parse_timestamp(item.get("updated_at") or item.get("created_at"), zone)
            if ts is None or ts.date() != target:
                continue
            text = redact_secrets(str(item.get("content") or "")).strip()
            if not text:
                continue
            if item.get("proactive"):
                src_tag = str(item.get("source_label") or item.get("source") or "").strip()
                prefix = f"[主动提醒:{src_tag}] " if src_tag else "[主动提醒] "
                text = prefix + text
            thread_id = str(item.get("thread_id") or "main").strip() or "main"
            msg_id = str(item.get("id") or "")
            found.append(
                ConversationMessage(
                    timestamp=ts,
                    role=role,
                    content=text,
                    source_agent="gemini",
                    session_id=f"gemini:{thread_id}",
                    source_ref=f"{path.name}:{msg_id or thread_id}",
                )
            )
    found.sort(key=lambda item: (item.timestamp, item.source_ref))
    return found


async def run_once(
    settings: Settings,
    config: SummaryConfig,
    target: date,
    *,
    dry_run: bool = False,
    primary_runner: PrimaryLLMRunner | None = None,
) -> dict[str, Any]:
    zone = local_timezone(config.timezone_name)
    allowed = set(config.source_agents)
    codex_messages = collect_codex_messages(config.codex_roots, target, zone)
    claude_messages = collect_claude_messages(config.claude_roots, target, zone)
    antigravity_messages = (
        collect_antigravity_messages(config.antigravity_roots, target, zone)
        if "antigravity" in allowed else []
    )
    minimax_messages = (
        collect_minimax_messages(config.minimax_roots, target, zone) if "minimax" in allowed else []
    )
    dsh_messages = (
        collect_dsh_messages(config.dsh_roots, target, zone) if "dsh" in allowed else []
    )
    dots_messages = (
        collect_dots_messages(config.dots_state_paths, target, zone) if "dots" in allowed else []
    )
    muse_messages = (
        collect_muse_messages(config.muse_state_paths, target, zone) if "muse" in allowed else []
    )
    gemini_messages = (
        collect_gemini_messages(config.gemini_state_paths, target, zone) if "gemini" in allowed else []
    )
    qdrant_error = ""
    try:
        qdrant_messages = await collect_qdrant_messages(
            settings, target, zone, config.source_agents, config.max_scan
        )
    except Exception as exc:
        qdrant_messages = []
        qdrant_error = type(exc).__name__

    messages = []
    for item in (
        *codex_messages,
        *claude_messages,
        *antigravity_messages,
        *minimax_messages,
        *dsh_messages,
        *dots_messages,
        *muse_messages,
        *gemini_messages,
        *qdrant_messages,
    ):
        if item.source_agent not in allowed:
            continue
        messages.append(item)
    sandbox_map = map_cweb_sandbox_sessions(config.cweb_state_dirs)
    if sandbox_map:
        messages = [
            replace(
                item,
                source_agent="cweb-sandbox",
                session_id=f"cweb-sandbox:{sandbox_map[item.session_id]}",
            )
            if item.session_id and item.session_id in sandbox_map
            else item
            for item in messages
        ]
    groups = group_messages(messages, target)
    trivial = [group for group in groups if _is_trivial_external(group)]
    groups = [group for group in groups if not _is_trivial_external(group)]
    sandbox_active_groups = sum(1 for group in groups if group.source_agent == "cweb-sandbox")
    archive_error = ""
    try:
        archives = [
            group
            for group in collect_cweb_sandbox_archives(config, zone, target)
        ]
    except Exception as exc:
        archives = []
        archive_error = type(exc).__name__
    archive_keys = {group.key for group in archives}
    groups = [*archives, *(group for group in groups if group.key not in archive_keys)][: config.max_sessions]
    result: dict[str, Any] = {
        "target_date": target.isoformat(),
        "model": config.effective_model,
        "fallback_model": config.model,
        "codex_messages": len(codex_messages),
        "claude_messages": len(claude_messages),
        "antigravity_messages": len(antigravity_messages),
        "minimax_messages": len(minimax_messages),
        "dsh_messages": len(dsh_messages),
        "dots_messages": len(dots_messages),
        "muse_messages": len(muse_messages),
        "gemini_messages": len(gemini_messages),
        "qdrant_messages": len(qdrant_messages),
        "trivial_skipped": len(trivial),
        "sandbox_exempt_skipped": 0,
        "sandbox_active_groups": sandbox_active_groups,
        "sandbox_archive_groups": len(archives),
        "groups_found": len(groups),
        "queued": 0,
        "skipped": 0,
        "updated": 0,
        "errors": int(bool(qdrant_error)) + int(bool(archive_error)),
        "dry_run": dry_run,
    }
    if qdrant_error:
        result["qdrant_error"] = qdrant_error
    if archive_error:
        result["sandbox_archive_error"] = archive_error
    if dry_run:
        result["groups"] = [
            {
                "source_agent": group.source_agent,
                "session_id": group.session_id,
                "messages": len(group.messages),
                "characters": sum(len(item.content) for item in group.messages),
            }
            for group in groups
        ]
        return result

    with state_lock(config.state_path) as acquired:
        if not acquired:
            result["locked"] = True
            return result
        state = _load_state(config.state_path)
        completed = state.setdefault("completed", {})
        checkpoints = state.setdefault("in_progress", {})
        cutoff = datetime.now(UTC) - timedelta(days=CHECKPOINT_RETENTION_DAYS)
        expired = [key for key, value in checkpoints.items()
                   if (parse_timestamp(value.get("updated_at"), UTC) or cutoff) < cutoff]
        for key in expired:
            del checkpoints[key]
        if expired:
            _write_state(config.state_path, state)
            _progress("summary_checkpoints_expired", count=len(expired))
        trivial_recorded = False
        for tgroup in trivial:
            tdigest = source_digest(tgroup)
            tprev = completed.get(tgroup.key)
            if not isinstance(tprev, dict) or tprev.get("source_digest") != tdigest:
                completed[tgroup.key] = {
                    "completed_at": utc_now(),
                    "source_digest": tdigest,
                    "source_message_count": len(tgroup.messages),
                    "completion_calls": 0,
                    "trivial_skipped": True,
                }
                trivial_recorded = True
        if trivial_recorded:
            _write_state(config.state_path, state)
        spool = LocalSpool(settings.spool_dir)
        runner = primary_runner if primary_runner is not None else PrimaryLLMRunner(config.primary)
        timeout = httpx.Timeout(config.timeout, connect=min(config.timeout, 10.0), write=min(config.timeout, 10.0))
        async with httpx.AsyncClient(timeout=timeout) as client:
            for group in groups:
                digest = source_digest(group)
                previous = completed.get(group.key)
                coverage = None
                if group.source_agent == "cweb-sandbox":
                    group, coverage = pending_sandbox_messages(group, previous if isinstance(previous, dict) else {})
                    if not group.messages:
                        # Only immutable content receipts permit skipping archived text.
                        if group.archive_digest and (previous or {}).get("archive_digest") != group.archive_digest:
                            completed[group.key] = {**(previous or {}), "archive_digest": group.archive_digest}
                            _write_state(config.state_path, state)
                        result["skipped"] += 1
                        continue
                elif isinstance(previous, dict) and previous.get("source_digest") == digest:
                    result["skipped"] += 1
                    continue
                resummarize = isinstance(previous, dict)
                key_digest = hashlib.sha256(group.key.encode("utf-8")).hexdigest()[:32]
                entry = checkpoints.setdefault(group.key, {"updated_at": utc_now(), "answers": {}})
                checkpoint = CompletionCheckpoint(
                    entry, lambda: _write_state(config.state_path, state), key_digest[:12]
                )
                _progress("summary_started", date=target.isoformat(), source=group.source_agent,
                          session=key_digest[:12], messages=len(group.messages),
                          saved=len(entry["answers"]))
                try:
                    p_before = runner.primary_calls
                    f_before = runner.fallback_calls
                    summary, calls = await summarize_conversation(
                        group,
                        config,
                        client,
                        checkpoint=checkpoint,
                        primary_runner=runner,
                    )
                    used_primary = runner.primary_calls > p_before
                    used_fallback = runner.fallback_calls > f_before
                    if used_primary and used_fallback:
                        session_model = f"{runner.model_label}+fallback:{config.model}"
                    elif used_primary:
                        session_model = runner.model_label
                    elif used_fallback or not runner.config.enabled:
                        session_model = config.model
                    else:
                        session_model = config.effective_model
                    content = (
                        f"【每日会话摘要】{group.day.isoformat()}｜来源：{group.source_agent}"
                        f"｜消息数：{len(group.messages)}\n\n{summary}"
                    )
                    memory = MemoryPut(
                        content=content,
                        source_agent="memorybridge-daily-summary",
                        session_id=group.session_id,
                        role="memory",
                        project="MemoryBridge daily summaries",
                        metadata={
                            "summary_kind": "daily_conversation_summary",
                            "summary_date": group.day.isoformat(),
                            "summary_timezone": config.timezone_name,
                            "source_agent": group.source_agent,
                            "source_message_count": len(group.messages),
                            "source_digest": digest,
                            "summarizer_model": session_model,
                            "completion_calls": calls,
                            "capture_scope": "local_captured_conversations",
                        },
                        idempotency_key=f"daily-summary:{group.day.isoformat()}:{key_digest}:{digest[:16]}",
                        created_at=_created_at(group.day, zone),
                    )
                    spool.put(memory)
                    completed[group.key] = {
                        "completed_at": utc_now(),
                        "source_digest": digest,
                        "source_message_count": len(group.messages),
                        "completion_calls": calls,
                        "model": session_model,
                        **({"message_fingerprints": coverage} if coverage is not None else {}),
                        **({"archive_digest": group.archive_digest} if group.archive_digest else {}),
                    }
                    checkpoints.pop(group.key, None)
                    _write_state(config.state_path, state)
                    result["queued"] += 1
                    _progress("summary_queued", date=target.isoformat(), session=key_digest[:12],
                              calls=calls, generated=checkpoint.generated, reused=checkpoint.reused)
                    if resummarize:
                        result["updated"] += 1
                except Exception as exc:
                    result["errors"] += 1
                    result.setdefault("error_types", []).append(type(exc).__name__)
                    _progress("summary_failed", date=target.isoformat(), session=key_digest[:12],
                              error_type=type(exc).__name__, saved=len(entry["answers"]))
                    # A provider outage affects every remaining group.  Stop after
                    # one bounded failure so the daily timer can retry promptly.
                    break
    return result


def _target_date(raw: str | None, zone: tzinfo) -> date:
    if raw:
        return date.fromisoformat(raw)
    return datetime.now(zone).date() - timedelta(days=1)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Summarize locally captured conversations into MemoryBridge")
    parser.add_argument("--date", dest="target_date", help="local date to summarize, YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true", help="scan and report without calling the model or writing")
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=None,
        help="include this many prior local dates; defaults to MEMORYBRIDGE_SUMMARY_LOOKBACK_DAYS",
    )
    return parser


async def run_schedule(
    settings: Settings, config: SummaryConfig, target: date, lookback_days: int,
    *, dry_run: bool = False, primary_runner: PrimaryLLMRunner | None = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    runner = primary_runner if primary_runner is not None else PrimaryLLMRunner(config.primary)
    dates = {target - timedelta(days=offset) for offset in range(lookback_days)}
    # Finish interrupted older dates before starting fresh work. Checkpoints
    # remain eligible beyond the normal seven-day source discovery window.
    for key in _load_state(config.state_path).get("in_progress", {}):
        with contextlib.suppress(ValueError):
            checkpoint_date = date.fromisoformat(key.split(":", 1)[0])
            if target - timedelta(days=CHECKPOINT_RETENTION_DAYS) <= checkpoint_date <= target:
                dates.add(checkpoint_date)
    for scheduled_date in sorted(dates):
        result = await run_once(settings, config, scheduled_date, dry_run=dry_run, primary_runner=runner)
        results.append(result)
        _progress("summary_day_finished", **{key: value for key, value in result.items() if key != "groups"})
        if result.get("errors"):
            break
    return results


def default_last_run_path(state_path: Path = Path(DEFAULT_STATE_PATH)) -> Path:
    return state_path.parent / "last-run.json"


def write_last_run_status(path: Path, aggregate: dict[str, Any]) -> dict[str, Any]:
    """Persist metadata-only telemetry for the most recent daily summary run."""
    consolidation = (aggregate.get("living_truth") or {}).get("consolidation") or {}
    queued = int(aggregate.get("queued", 0) or 0)
    consolidation_accepted = int(consolidation.get("accepted", 0) or 0)
    errors = int(aggregate.get("errors", 0) or 0)
    consolidation_errors = int(consolidation.get("llm_errors", 0) or 0)
    ok = (
        errors == 0
        and consolidation_errors == 0
        and not aggregate.get("living_truth_error")
    )
    record: dict[str, Any] = {
        "schema": 1,
        "finished_at": utc_now(),
        "ok": ok,
        "queued": queued,
        "consolidation_accepted": consolidation_accepted,
        "added": queued,
        "errors": errors,
        "consolidation_errors": consolidation_errors,
        "model": str(aggregate.get("model") or ""),
        "fallback_model": str(aggregate.get("fallback_model") or ""),
        "llm_routing": aggregate.get("llm_routing") or {},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        json.dump(record, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    return record


def main() -> None:
    args = build_parser().parse_args()
    settings = Settings()
    config = SummaryConfig.from_environment(settings)
    zone = local_timezone(config.timezone_name)
    try:
        target = _target_date(args.target_date, zone)
    except ValueError as exc:
        raise SystemExit(f"invalid --date: {exc}") from exc
    lookback_days = max(1, args.lookback_days or config.lookback_days)
    runner = PrimaryLLMRunner(config.primary)

    results = asyncio.run(
        run_schedule(settings, config, target, lookback_days, dry_run=args.dry_run, primary_runner=runner)
    )
    aggregate: dict[str, Any] = {
        "model": config.effective_model,
        "fallback_model": config.model,
        "lookback_days": lookback_days,
        "results": results,
        "queued": sum(int(item.get("queued", 0)) for item in results),
        "skipped": sum(int(item.get("skipped", 0)) for item in results),
        "errors": sum(int(item.get("errors", 0)) for item in results),
    }
    consolidation_enabled = os.getenv("MEMORYBRIDGE_CONSOLIDATION_ENABLED", "true").strip().lower() not in {
        "0", "false", "no", "off",
    }
    if not args.dry_run and consolidation_enabled:
        try:
            from .consolidation import run_consolidation
            from .grounding import run_reality_grounding

            grounding = asyncio.run(run_reality_grounding(settings, sync_local_files=True))
            consolidation = asyncio.run(
                run_consolidation(
                    settings,
                    base_url=config.base_url,
                    model=config.model,
                    api_key=config.api_key,
                    sync_local_files=True,
                    primary_runner=runner,
                )
            )
            aggregate["living_truth"] = {
                "grounding_facts": grounding.get("facts_processed", 0),
                "consolidation": {
                    k: consolidation.get(k)
                    for k in ("records_scanned", "records_selected", "accepted", "kept_higher_authority", "llm_errors")
                },
            }
        except Exception as exc:
            aggregate["living_truth_error"] = type(exc).__name__
    aggregate["llm_routing"] = runner.stats(fallback_model=config.model)
    if not args.dry_run:
        with contextlib.suppress(OSError):
            write_last_run_status(default_last_run_path(config.state_path), aggregate)
    print(json.dumps(aggregate, ensure_ascii=False, sort_keys=True))
    if aggregate["errors"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
