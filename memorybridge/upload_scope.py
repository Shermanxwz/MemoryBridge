"""Local upload authorization scope. Never emits source text or grants new scope."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

SHA256 = re.compile(r"[0-9a-f]{64}\Z")
MAX_POLICY_BYTES = 2 * 1024 * 1024
MAX_POINTS = 100_000


class UploadScopeBlocked(RuntimeError):
    pass


def _absolute_path(value: object) -> bool:
    return (isinstance(value, str) and value.startswith("/") and value != "/"
            and str(Path(value)) == value and ".." not in Path(value).parts)


def read_policy_document(path: Path, expected_sha256: str) -> dict:
    if not SHA256.fullmatch(expected_sha256):
        raise UploadScopeBlocked("upload_scope_policy_digest_required")
    try:
        if path.is_symlink() or path.stat().st_size > MAX_POLICY_BYTES:
            raise ValueError
        with path.open("rb") as source:
            data = source.read(MAX_POLICY_BYTES + 1)
        if len(data) > MAX_POLICY_BYTES or hashlib.sha256(data).hexdigest() != expected_sha256:
            raise ValueError
        value = json.loads(data)
        allowed = value["allowed_transcript_points"]
        if type(value.get("schema")) is not int or value["schema"] not in (1, 2) or value.get("collection") != "memorybridge_raw":
            raise ValueError
        if not isinstance(allowed, dict) or len(allowed) > 20_000:
            raise ValueError
        if any(not isinstance(k, str) or not k or len(k) > 128
               or not isinstance(v, str) or not SHA256.fullmatch(v) for k, v in allowed.items()):
            raise ValueError
        rules = value.get("persistent_transcript_rules", [])
        if not isinstance(rules, list) or len(rules) > 16 or (value["schema"] == 1 and rules):
            raise ValueError
        if value["schema"] == 2 and not rules:
            raise ValueError
        for rule in rules:
            if (not isinstance(rule, dict) or set(rule) != {
                    "source_agent", "source_device", "projects_root", "workspace_root", "owner_uids"}
                    or rule["source_agent"] != "claude-code"
                    or not isinstance(rule["source_device"], str) or not rule["source_device"]
                    or len(rule["source_device"]) > 160
                    or not _absolute_path(rule["projects_root"])
                    or not _absolute_path(rule["workspace_root"])
                    or not isinstance(rule["owner_uids"], list) or not rule["owner_uids"]
                    or len(rule["owner_uids"]) > 8
                    or any(type(uid) is not int or uid < 0 for uid in rule["owner_uids"])):
                raise ValueError
        return value
    except (OSError, ValueError, KeyError, TypeError):
        raise UploadScopeBlocked("upload_scope_policy_missing_invalid_or_changed") from None


def read_policy(path: Path, expected_sha256: str) -> dict[str, str]:
    """Compatibility API for historical exact point/hash grants."""
    return read_policy_document(path, expected_sha256)["allowed_transcript_points"]


def _safe_directory(path: Path, owner_uids: list[int]) -> bool:
    """Do not follow symlink ancestors or writable-by-other-user provenance."""
    for directory in (path, *path.parents):
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in owner_uids
                or info.st_mode & 0o022):
            return False
    return True


def _persistent_session(payload: dict, rules: list[dict], cache: dict) -> bool:
    """Standing consent is for persisted normal workspaces, not arbitrary data.

    Inspect only a bounded source header, never return or log its text. Historical
    exact grants remain valid even when their original source is unavailable.
    """
    session = payload.get("session_id")
    metadata = payload.get("metadata") or {}
    try:
        if (not isinstance(session, str) or str(uuid.UUID(session)) != session
                or payload.get("role") != "transcript"
                or metadata.get("source_file") != session + ".jsonl"
                or type(metadata.get("chunk_index")) is not int
                or type(metadata.get("chunk_count")) is not int
                or not 0 <= metadata["chunk_index"] < metadata["chunk_count"] <= 100_000):
            return False
        key = (session, payload.get("source_agent"), payload.get("source_device"))
        if key in cache:
            return cache[key]
        cache[key] = False
        for rule in rules:
            if any(payload.get(k) != rule[k] for k in ("source_agent", "source_device")):
                continue
            projects = Path(rule["projects_root"])
            if not _safe_directory(projects, rule["owner_uids"]):
                continue
            prefix = re.sub(r"[^a-zA-Z0-9]", "-", rule["workspace_root"])
            with os.scandir(projects) as entries:
                candidates = []
                for entry in entries:
                    if entry.name == prefix or entry.name.startswith(prefix + "-"):
                        candidates.append(Path(entry.path))
                        if len(candidates) > 512:
                            raise ValueError
            for directory in candidates:
                if not _safe_directory(directory, rule["owner_uids"]):
                    continue
                source = directory / (session + ".jsonl")
                try:
                    descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                except FileNotFoundError:
                    continue
                with os.fdopen(descriptor, "rb") as handle:
                    info = os.fstat(handle.fileno())
                    if (not stat.S_ISREG(info.st_mode) or info.st_uid not in rule["owner_uids"]
                            or info.st_mode & 0o022 or info.st_size <= 0):
                        continue
                    remaining = 1024 * 1024
                    for _ in range(256):
                        line = handle.readline(min(remaining, 256 * 1024) + 1)
                        remaining -= len(line)
                        if not line or remaining < 0 or not line.endswith(b"\n"):
                            break
                        row = json.loads(line)
                        cwd = row.get("cwd")
                        if not _absolute_path(cwd) or row.get("sessionId") != session:
                            continue
                        if (Path(cwd).is_relative_to(rule["workspace_root"])
                                and re.sub(r"[^a-zA-Z0-9]", "-", cwd) == directory.name):
                            cache[key] = True
                            return True
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    return False


def observe_scope(qdrant_json: Callable, collection: str, policy_path: Path,
                  expected_sha256: str) -> dict:
    """Return bounded metadata only; errors become explicit upload blocks.

    Caller should still preserve a local snapshot before enforcing this result.
    A raw record is a transcript when either its declared role or the canonical
    transcript chunk metadata says so. Scope is never learned from new data.
    """
    try:
        if collection != "memorybridge_raw":
            raise UploadScopeBlocked("upload_scope_collection_mismatch")
        document = read_policy_document(policy_path, expected_sha256)
        allowed = document["allowed_transcript_points"]
        rules = document.get("persistent_transcript_rules", [])
        provenance = {}
        rows = {}
        visited = set()
        offset = None
        unauthorized = transcripts = 0
        while True:
            body = {"limit": 128, "with_vector": False,
                    "with_payload": {"include": ["seq", "content_hash", "role", "session_id", "metadata",
                                                 "source_agent", "source_device"]}}
            if offset is not None:
                body["offset"] = offset
            response = qdrant_json("POST", f"/collections/{quote(collection, safe='')}/points/scroll", body)
            result = response["result"]
            points = result["points"]
            if not isinstance(points, list) or len(points) > 128:
                raise UploadScopeBlocked("upload_scope_invalid_scan")
            for point in points:
                key = str(point["id"])
                payload = point["payload"]
                digest = payload.get("content_hash")
                metadata = payload.get("metadata") or {}
                if (key in rows or not isinstance(digest, str) or not SHA256.fullmatch(digest)
                        or type(payload.get("seq")) is not int):
                    raise UploadScopeBlocked("upload_scope_invalid_or_duplicate_source")
                if not isinstance(metadata, dict):
                    raise UploadScopeBlocked("upload_scope_invalid_source_metadata")
                is_transcript = payload.get("role") == "transcript" or any(
                    name in metadata for name in ("source_file", "chunk_index", "chunk_count"))
                if is_transcript:
                    transcripts += 1
                    unauthorized += not (allowed.get(key) == digest or (
                        key not in allowed and _persistent_session(payload, rules, provenance)))
                elif key in allowed and allowed[key] != digest:
                    unauthorized += 1
                rows[key] = [digest, payload.get("role"), payload.get("session_id"),
                             is_transcript, payload["seq"], payload.get("source_agent"),
                             payload.get("source_device"), metadata]
                if len(rows) > MAX_POINTS:
                    raise UploadScopeBlocked("upload_scope_scan_limit")
            offset = result.get("next_page_offset")
            if offset is None:
                break
            cursor = json.dumps(offset, sort_keys=True)
            if not points or cursor in visited:
                raise UploadScopeBlocked("upload_scope_pagination_invalid")
            visited.add(cursor)
        fingerprint = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {"check_passed": unauthorized == 0, "reason": "approved_scope" if not unauthorized
                else "unapproved_full_transcript", "source_count": len(rows),
                "transcript_count": transcripts, "unapproved_count": unauthorized,
                "source_content_fingerprint": fingerprint, "policy_sha256": expected_sha256,
                "scope": ("approved_transcript_point_id_and_content_hash; "
                          "explicit_persistent_workspace_rules; existing_nontranscript_capture"
                          if rules else "approved_transcript_point_id_and_content_hash; existing_nontranscript_capture")}
    except UploadScopeBlocked as exc:
        return {"check_passed": False, "reason": str(exc)}
    except Exception:
        return {"check_passed": False, "reason": "upload_scope_observation_failed"}


def enforce_scope_window(before: dict, after: dict) -> None:
    for observation in (before, after):
        if observation.get("check_passed") is not True:
            raise UploadScopeBlocked(observation.get("reason", "upload_scope_unverified"))
    if (before.get("policy_sha256") != after.get("policy_sha256")
            or before.get("source_content_fingerprint") != after.get("source_content_fingerprint")):
        raise UploadScopeBlocked("upload_scope_changed_during_snapshot")
