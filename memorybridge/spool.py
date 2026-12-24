from __future__ import annotations

import asyncio
import errno
import fcntl
import hashlib
import heapq
import json
import os
import stat
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from .config import Settings
from .models import MemoryPut


def _file_version(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """Identify the generation read, including in-place edits and atomic replacements."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _same_file(path: Path, version: tuple[int, int, int, int, int]) -> bool:
    try:
        return _file_version(path.stat()) == version
    except OSError:
        return False


def _ordered_json_paths(directory: Path, *, reverse: bool = False) -> list[Path]:
    stamped = []
    for path in directory.glob("*.json"):
        try:
            stamped.append((path.stat().st_mtime_ns, path))
        except FileNotFoundError:
            continue  # Concurrent completion or quarantine is not a listing failure.
    return [path for _, path in sorted(stamped, key=lambda item: item[0], reverse=reverse)]


@contextmanager
def _file_lock(path: Path, *, blocking: bool = True) -> Iterator[bool]:
    """Keep lock inodes persistent; replacing/unlinking a lock would split its users."""
    with path.open("a") as fh:
        os.fchmod(fh.fileno(), 0o600)
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _fsync_dir(path: Path) -> None:
    """Best-effort directory fsync so an atomic rename survives a sudden power loss."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class LocalSpool:
    """Crash-safe local write fallback: one atomic JSON file per unsent memory."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.pending = root / "pending"
        self.sent = root / "sent"
        self.failed = root / "failed"
        self.transcript_jobs = root / "transcript-jobs"
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        self.pending.mkdir(parents=True, exist_ok=True)
        self.sent.mkdir(parents=True, exist_ok=True)
        self.failed.mkdir(parents=True, exist_ok=True)
        self.transcript_jobs.mkdir(parents=True, exist_ok=True)
        for directory in (self.pending, self.sent, self.failed, self.transcript_jobs):
            os.chmod(directory, 0o700)
            # Tighten receipts/jobs created by an older version on service startup.
            for child in directory.iterdir():
                try:
                    info = child.lstat()
                    if stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) != 0o600:
                        os.chmod(child, 0o600)
                except FileNotFoundError:
                    pass  # Another producer/consumer may have just moved this entry.

    def put(self, memory: MemoryPut) -> Path:
        event_id = memory.idempotency_key or uuid.uuid4().hex
        safe_id = hashlib.sha256(event_id.encode()).hexdigest()
        path = self.pending / f"{safe_id}.json"
        if path.exists() or (self.sent / path.name).exists():
            return path
        tmp = self.pending / f".{safe_id}.{uuid.uuid4().hex}.tmp"
        payload = memory.model_dump(mode="json")
        try:
            with tmp.open("x", encoding="utf-8") as fh:
                os.fchmod(fh.fileno(), 0o600)
                json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            _fsync_dir(self.pending)
        finally:
            tmp.unlink(missing_ok=True)
        return path

    def pending_paths(self) -> list[Path]:
        return _ordered_json_paths(self.pending)

    def queue_transcript(
        self, *, agent: str, path: Path, session_id: str | None, source_device: str | None = None
    ) -> Path:
        """Queue a tiny transcript reference. The background daemon reads/chunks it later."""
        key = f"{agent}:{session_id or ''}:{path.resolve()}"
        safe_id = hashlib.sha256(key.encode()).hexdigest()
        target = self.transcript_jobs / f"{safe_id}.json"
        payload = {
            "agent": agent,
            "path": str(path),
            "session_id": session_id,
            "source_device": source_device,
        }
        tmp = self.transcript_jobs / f".{safe_id}.{uuid.uuid4().hex}.tmp"
        try:
            with tmp.open("x", encoding="utf-8") as fh:
                os.fchmod(fh.fileno(), 0o600)
                json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
                fh.flush()
                os.fsync(fh.fileno())
            # Only the final replace needs serialization with guarded consumption.
            with self.transcript_job_lock():
                os.replace(tmp, target)
                _fsync_dir(self.transcript_jobs)
        finally:
            tmp.unlink(missing_ok=True)
        return target

    def transcript_job_lock(self):
        return _file_lock(self.root / ".transcript-jobs.lock")

    def transcript_job_batch(self, limit: int) -> list[Path]:
        """A bounded, persistent round-robin batch, including unavailable sources.

        Scanning costs O(queue size), but selection uses O(limit) memory. Retained
        jobs cannot monopolize every pass, even across daemon restarts.
        """
        cursor_path = self.root / ".transcript-cursor"
        try:
            with cursor_path.open(encoding="utf-8") as fh:
                cursor = json.loads(fh.read(4096))
            if not isinstance(cursor, str):
                cursor = ""
        except (FileNotFoundError, ValueError):
            cursor = ""  # A lost/corrupt cursor may repeat work, never discard jobs.
        with os.scandir(self.transcript_jobs) as entries:
            paths = (Path(entry.path) for entry in entries if entry.name.endswith(".json"))
            return heapq.nsmallest(limit, paths, key=lambda p: (p.name <= cursor, p.name))

    def advance_transcript_cursor(self, name: str) -> None:
        target = self.root / ".transcript-cursor"
        tmp = self.root / f".transcript-cursor.{uuid.uuid4().hex}.tmp"
        try:
            with tmp.open("x", encoding="utf-8") as fh:
                os.fchmod(fh.fileno(), 0o600)
                json.dump(name, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
            _fsync_dir(self.root)
        finally:
            tmp.unlink(missing_ok=True)

    def transcript_job_paths(self) -> list[Path]:
        return _ordered_json_paths(self.transcript_jobs)

    def finish_transcript_job(self, path: Path) -> None:
        try:
            path.unlink()
        finally:
            _fsync_dir(self.transcript_jobs)

    def quarantine(self, path: Path, *, prefix: str = "memory") -> Path:
        """Move malformed local data aside without deleting it or blocking later writes."""
        target = self.failed / f"{prefix}-{path.name}"
        if target.exists():
            target = self.failed / f"{prefix}-{uuid.uuid4().hex}-{path.name}"
        os.replace(path, target)
        os.chmod(target, 0o600)
        _fsync_dir(path.parent)
        _fsync_dir(self.failed)
        return target

    def mark_sent(self, path: Path) -> None:
        target = self.sent / path.name
        os.replace(path, target)
        os.chmod(target, 0o600)
        _fsync_dir(self.pending)
        _fsync_dir(self.sent)
        # Sent receipts are useful for short-term diagnosis but bounded automatically.
        sent = _ordered_json_paths(self.sent, reverse=True)
        for old in sent[1000:]:
            try:
                old.unlink()
            except OSError:
                pass


def _tool_args(memory: MemoryPut) -> dict[str, Any]:
    return memory.model_dump(exclude_none=True, mode="json")


async def push_memory(settings: Settings, memory: MemoryPut) -> None:
    headers = {"Authorization": f"Bearer {settings.mcp_token}"} if settings.mcp_token else {}
    async with httpx2.AsyncClient(
        headers=headers,
        timeout=httpx2.Timeout(30.0, read=120.0),
        follow_redirects=True,
    ) as http_client:
        transport = streamable_http_client(settings.mcp_url, http_client=http_client)
        async with Client(transport) as client:
            result = await client.call_tool("memory_put", _tool_args(memory))
            if getattr(result, "is_error", False):
                raise RuntimeError(str(result))


def materialize_transcript_jobs(
    settings: Settings, *, max_jobs: int = 8, max_scan: int = 256
) -> tuple[int, int]:
    """Inspect at most max_scan references and spool at most max_jobs sources per pass."""
    for name, value in (("max_jobs", max_jobs), ("max_scan", max_scan)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} must be a nonnegative integer")
    if not max_jobs or not max_scan:
        return 0, 0
    spool = LocalSpool(settings.spool_dir)
    # Do not let concurrent sync workers process or advance the same batch.
    with _file_lock(spool.root / ".transcript-materialize.lock", blocking=False) as acquired:
        if not acquired:
            return 0, 0
        return _materialize_transcript_jobs(settings, spool, max_jobs=max_jobs, max_scan=max_scan)


def _materialize_transcript_jobs(
    settings: Settings, spool: LocalSpool, *, max_jobs: int, max_scan: int
) -> tuple[int, int]:
    materialized = quarantined = attempted = 0
    for job_path in spool.transcript_job_batch(max_scan):
        if attempted >= max_jobs:
            break
        # Advance before work: a crash on one source must not pin later passes to it.
        spool.advance_transcript_cursor(job_path.name)
        job_version = None
        try:
            with job_path.open("rb") as fh:
                job_version = _file_version(os.fstat(fh.fileno()))
                raw = fh.read(64 * 1024 + 1)
            if len(raw) > 64 * 1024:
                raise ValueError("transcript reference exceeds 64 KiB")
            job = json.loads(raw)
            source_value = job.get("path") if isinstance(job, dict) else None
            if not isinstance(source_value, str) or not source_value or "\x00" in source_value:
                raise ValueError("transcript job has no source path")
            for field, max_length in (("agent", 80), ("session_id", 256), ("source_device", 160)):
                value = job.get(field)
                if value is not None and (not isinstance(value, str) or len(value) > max_length):
                    raise ValueError(f"transcript job has invalid {field}")
        except (ValueError, TypeError, RecursionError):
            with spool.transcript_job_lock():
                if job_version is not None and _same_file(job_path, job_version):
                    spool.quarantine(job_path, prefix="transcript")
                    quarantined += 1
            continue
        except OSError:
            # A transient local filesystem error is retryable; keep the job intact.
            continue

        source = Path(source_value)
        try:
            source_info = source.stat()
            if not stat.S_ISREG(source_info.st_mode):
                continue
            source_version = _file_version(source_info)
            attempted += 1
            spool_transcript(
                settings,
                agent=str(job.get("agent") or "unknown"),
                path=source,
                session_id=job.get("session_id"),
                source_device=job.get("source_device"),
            )
            # A producer refresh and this compare/delete are serialized. Source
            # growth/replacement during spooling keeps the reference for retry.
            with spool.transcript_job_lock():
                if _same_file(job_path, job_version) and _same_file(source, source_version):
                    spool.finish_transcript_job(job_path)
                    materialized += 1
        except (OSError, ValueError):
            # Transient source/serialization failures are retryable. Preserve the
            # reference and let later sources proceed; unknown exceptions surface.
            continue
    return materialized, quarantined


async def sync_once(settings: Settings, *, max_items: int = 100) -> dict[str, int]:
    spool = LocalSpool(settings.spool_dir)
    materialized, transcript_quarantined = materialize_transcript_jobs(settings)
    sent = failed = quarantined = 0
    for path in spool.pending_paths()[:max_items]:
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            failed += 1
            break
        try:
            memory = MemoryPut.model_validate_json(raw)
        except ValueError:
            # A malformed local item is not a network outage. Preserve it in dead-letter
            # storage and continue so one bad file can never brick the durable queue.
            spool.quarantine(path)
            quarantined += 1
            continue
        try:
            await push_memory(settings, memory)
            spool.mark_sent(path)
            sent += 1
        except Exception:
            failed += 1
            break  # preserve order and avoid hammering an unavailable server
    return {
        "sent": sent,
        "failed": failed,
        "quarantined": quarantined,
        "pending": len(spool.pending_paths()),
        "transcripts_materialized": materialized,
        "transcripts_quarantined": transcript_quarantined,
        "transcript_jobs": len(spool.transcript_job_paths()),
    }


async def sync_daemon(settings: Settings) -> None:
    backoff = 1.0
    while True:
        result = await sync_once(settings)
        if result["failed"]:
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)
        else:
            backoff = 1.0
            await asyncio.sleep(2.0 if result["pending"] else 10.0)


def spool_transcript(
    settings: Settings,
    *,
    agent: str,
    path: Path,
    session_id: str | None,
    source_device: str | None = None,
    chunk_bytes: int = 32 * 1024,
    max_source_bytes: int = 128 * 1024 * 1024,
) -> int:
    if isinstance(max_source_bytes, bool) or not isinstance(max_source_bytes, int) or max_source_bytes < 1:
        raise ValueError("max_source_bytes must be a positive integer")
    spool = LocalSpool(settings.spool_dir)
    with path.open("rb") as fh:
        source_info = os.fstat(fh.fileno())
        source_version = _file_version(source_info)
        if source_info.st_size > max_source_bytes:
            raise OSError(errno.EFBIG, "transcript exceeds source byte limit", str(path))
        raw = fh.read(max_source_bytes + 1)
        if len(raw) > max_source_bytes:
            raise OSError(errno.EFBIG, "transcript exceeds source byte limit", str(path))
        if _file_version(os.fstat(fh.fileno())) != source_version or not _same_file(path, source_version):
            raise OSError(errno.EAGAIN, "transcript changed while reading", str(path))
    # Match read_text's historical universal-newline behavior and idempotency keys.
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    del raw
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.splitlines(keepends=True):
        b = len(line.encode("utf-8", errors="replace"))
        if current and size + b > chunk_bytes:
            chunks.append("".join(current))
            current, size = [], 0
        current.append(line)
        size += b
    if current:
        chunks.append("".join(current))
    for idx, chunk in enumerate(chunks):
        digest = hashlib.sha256(chunk.encode("utf-8", errors="replace")).hexdigest()
        key = f"transcript:{agent}:{session_id or ''}:{path.name}:{idx}:{digest}"
        if len(key) > 512:
            # Preserve all previously valid keys. Maximum-length valid metadata
            # and filenames can otherwise exceed MemoryPut's key constraint.
            key = "transcript:sha256:" + hashlib.sha256(key.encode("utf-8")).hexdigest()
        spool.put(
            MemoryPut(
                content=chunk,
                source_agent=agent,
                source_device=source_device,
                session_id=session_id,
                role="transcript",
                metadata={"source_file": path.name, "chunk_index": idx, "chunk_count": len(chunks)},
                idempotency_key=key,
            )
        )
    return len(chunks)
