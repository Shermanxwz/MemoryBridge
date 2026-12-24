"""A small, separate encrypted credential vault for MemoryBridge.

The vault deliberately does not use Qdrant, the memory spool, or the archive
pipeline.  It stores one encrypted value per alias and can hand that value only
to an operator-configured connector process.  The MCP surface never exposes a
raw secret-read operation.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shlex
import signal
import sqlite3
import stat
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .device_ssh import CONNECTOR_HELP, builtin_connectors


class VaultError(RuntimeError):
    """A safe, non-secret vault error."""


class VaultAuthorizationError(VaultError):
    """The caller is not allowed to access the requested alias."""


_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_KEY_BYTES = 32
_NONCE_BYTES = 12
_MAX_CONNECTOR_OUTPUT = 64 * 1024
_MAX_CONNECTOR_INPUT = 256 * 1024


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _ensure_private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        path.chmod(0o700)
    except OSError as exc:
        raise VaultError(f"unable to protect vault directory: {path}") from exc


def _ensure_private_file(path: Path) -> None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) & 0o077:
        raise VaultError(f"vault file must be a regular owner-only file: {path}")


def initialize_key(path: Path, *, force: bool = False) -> dict[str, Any]:
    """Create an owner-only 256-bit vault key without printing its value."""

    _ensure_private_directory(path.parent)
    if path.exists() and not force:
        _ensure_private_file(path)
        raw = path.read_bytes()
        if len(raw) != _KEY_BYTES:
            raise VaultError(f"existing vault key has an invalid length: {path}")
        return {"created": False, "path": str(path), "bytes": len(raw)}

    if path.exists():
        _ensure_private_file(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(secrets.token_bytes(_KEY_BYTES))
        fd = -1
    finally:
        if fd != -1:
            os.close(fd)
    return {"created": True, "path": str(path), "bytes": _KEY_BYTES}


def parse_acl(raw: str) -> dict[str, frozenset[str]]:
    """Parse ``principal=alias1,alias2;other=*`` ACL configuration."""

    result: dict[str, frozenset[str]] = {}
    for item in raw.split(";"):
        item = item.strip()
        if not item or "=" not in item:
            continue
        principal, aliases = item.split("=", 1)
        principal = principal.strip()
        values = frozenset(value.strip() for value in aliases.split(",") if value.strip())
        if principal and values:
            result[principal] = values
    return result


def parse_connectors(raw: str) -> dict[str, tuple[str, ...]]:
    """Parse ``name=/absolute/helper --fixed-arg`` connector configuration."""

    result: dict[str, tuple[str, ...]] = {}
    for item in raw.split(";"):
        item = item.strip()
        if not item or "=" not in item:
            continue
        name, command = item.split("=", 1)
        name = name.strip()
        try:
            argv = tuple(shlex.split(command))
        except ValueError as exc:
            raise VaultError(f"invalid vault connector {name!r}") from exc
        if not name or not argv or not argv[0].startswith("/"):
            raise VaultError(f"vault connector {name!r} must use an absolute executable path")
        result[name] = argv
    return result


class SecretVault:
    """Encrypted SQLite storage kept outside the MemoryBridge memory pipeline."""

    def __init__(
        self,
        *,
        db_path: Path,
        key_path: Path,
        acl: Mapping[str, frozenset[str]],
        connectors: Mapping[str, tuple[str, ...]],
        connector_timeout: int = 30,
        audit_retention_days: int = 365,
    ) -> None:
        self.db_path = db_path
        self.key_path = key_path
        self.acl = dict(acl)
        self.connectors = {**builtin_connectors(), **connectors}
        self.connector_timeout = max(1, min(connector_timeout, 300))
        self.audit_retention_days = max(1, min(audit_retention_days, 3650))
        _ensure_private_directory(db_path.parent)
        _ensure_private_directory(key_path.parent)
        _ensure_private_file(db_path)
        _ensure_private_file(key_path)
        try:
            key = key_path.read_bytes()
        except OSError as exc:
            raise VaultError("unable to read vault key file") from exc
        if len(key) != _KEY_BYTES:
            raise VaultError("vault key must contain exactly 32 bytes")
        self._cipher = AESGCM(key)
        if not db_path.exists():
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(db_path, flags, 0o600)
            os.close(fd)
        self._connection = sqlite3.connect(db_path)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=FULL")
        self._connection.execute("PRAGMA foreign_keys=ON")
        self._connection.execute("PRAGMA busy_timeout=5000")
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS secrets (
                alias TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                connectors TEXT NOT NULL,
                ciphertext BLOB NOT NULL,
                nonce BLOB NOT NULL,
                version INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                expires_at TEXT
            );
            CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                occurred_at TEXT NOT NULL,
                principal TEXT NOT NULL,
                action TEXT NOT NULL,
                alias TEXT NOT NULL,
                outcome TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS audit_occurred_at_idx ON audit(occurred_at);
            """
        )
        self._connection.commit()
        try:
            db_path.chmod(0o600)
        except OSError as exc:
            self.close()
            raise VaultError("unable to protect vault database") from exc

    def close(self) -> None:
        connection = getattr(self, "_connection", None)
        if connection is not None:
            connection.close()

    @staticmethod
    def _validate_alias(alias: str) -> str:
        alias = alias.strip()
        if not _ALIAS_RE.fullmatch(alias):
            raise VaultError("invalid credential alias")
        return alias

    @staticmethod
    def _validate_kind(kind: str) -> str:
        kind = kind.strip()
        if not kind or len(kind) > 64 or not re.fullmatch(r"[A-Za-z0-9._:-]+", kind):
            raise VaultError("invalid credential kind")
        return kind

    @staticmethod
    def _validate_connectors(connectors: tuple[str, ...]) -> tuple[str, ...]:
        unique = tuple(dict.fromkeys(item.strip() for item in connectors if item.strip()))
        if any(not re.fullmatch(r"[A-Za-z0-9._:-]+", item) for item in unique):
            raise VaultError("invalid connector name")
        return unique

    def _aad(self, alias: str, version: int) -> bytes:
        return f"memorybridge-vault:v1:{alias}:{version}".encode()

    def _encrypt(self, alias: str, version: int, payload: dict[str, Any]) -> tuple[bytes, bytes]:
        nonce = secrets.token_bytes(_NONCE_BYTES)
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return nonce, self._cipher.encrypt(nonce, raw, self._aad(alias, version))

    def _decrypt(self, alias: str, version: int, nonce: bytes, ciphertext: bytes) -> dict[str, Any]:
        try:
            raw = self._cipher.decrypt(nonce, ciphertext, self._aad(alias, version))
            value = json.loads(raw.decode("utf-8"))
        except (InvalidTag, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise VaultError("vault record failed integrity verification") from exc
        if not isinstance(value, dict) or not isinstance(value.get("value"), str):
            raise VaultError("vault record has an invalid payload")
        return value

    def _prune_audit(self) -> None:
        cutoff = (datetime.now(UTC) - timedelta(days=self.audit_retention_days)).isoformat().replace(
            "+00:00", "Z"
        )
        self._connection.execute("DELETE FROM audit WHERE occurred_at < ?", (cutoff,))

    def _audit(self, principal: str, action: str, alias: str, outcome: str) -> None:
        self._connection.execute(
            "INSERT INTO audit(occurred_at, principal, action, alias, outcome) VALUES (?, ?, ?, ?, ?)",
            (_utc_now(), principal[:160], action[:64], alias[:128], outcome[:64]),
        )
        self._prune_audit()
        self._connection.commit()

    def _allowed(self, principals: tuple[str, ...], alias: str) -> bool:
        return any(
            alias in self.acl.get(principal, ()) or "*" in self.acl.get(principal, ())
            for principal in principals
        )

    def _authorize(self, principals: tuple[str, ...], alias: str) -> str:
        alias = self._validate_alias(alias)
        normalized = tuple(item.strip() for item in principals if item and item.strip())
        if not normalized or not self._allowed(normalized, alias):
            raise VaultAuthorizationError("credential access denied")
        return normalized[0]

    def put(
        self,
        *,
        alias: str,
        value: str,
        kind: str,
        username: str | None,
        connectors: tuple[str, ...],
        expires_at: str | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        alias = self._validate_alias(alias)
        kind = self._validate_kind(kind)
        if not value:
            raise VaultError("credential value cannot be empty")
        connectors = self._validate_connectors(connectors)
        unknown = [name for name in connectors if name not in self.connectors]
        if unknown:
            raise VaultError("credential references an unconfigured connector")
        row = self._connection.execute("SELECT version, created_at FROM secrets WHERE alias = ?", (alias,)).fetchone()
        if row and not replace:
            raise VaultError("credential alias already exists; use replace explicitly")
        version = int(row["version"]) + 1 if row else 1
        created_at = str(row["created_at"]) if row else _utc_now()
        updated_at = _utc_now()
        nonce, ciphertext = self._encrypt(
            alias,
            version,
            {"value": value, "username": username or None},
        )
        self._connection.execute(
            """
            INSERT INTO secrets(alias, kind, connectors, ciphertext, nonce, version, created_at, updated_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(alias) DO UPDATE SET
                kind=excluded.kind,
                connectors=excluded.connectors,
                ciphertext=excluded.ciphertext,
                nonce=excluded.nonce,
                version=excluded.version,
                updated_at=excluded.updated_at,
                expires_at=excluded.expires_at
            """,
            (alias, kind, json.dumps(connectors), ciphertext, nonce, version, created_at, updated_at, expires_at),
        )
        self._connection.commit()
        return {
            "stored": True,
            "alias": alias,
            "kind": kind,
            "connectors": list(connectors),
            "version": version,
            "created_at": created_at,
            "updated_at": updated_at,
            "expires_at": expires_at,
        }

    def remove(self, alias: str) -> dict[str, Any]:
        alias = self._validate_alias(alias)
        cursor = self._connection.execute("DELETE FROM secrets WHERE alias = ?", (alias,))
        self._connection.commit()
        return {"removed": cursor.rowcount == 1, "alias": alias}

    def list_metadata(self, principals: tuple[str, ...]) -> list[dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT alias, kind, connectors, version, created_at, updated_at, expires_at FROM secrets ORDER BY alias"
        ).fetchall()
        output: list[dict[str, Any]] = []
        for row in rows:
            alias = str(row["alias"])
            if not self._allowed(principals, alias):
                continue
            connectors = json.loads(str(row["connectors"]))
            available = [name for name in connectors if name in self.connectors]
            output.append(
                {
                    "alias": alias,
                    "kind": str(row["kind"]),
                    "connectors": connectors,
                    "usable": bool(available),
                    "operations": {name: CONNECTOR_HELP.get(name, {"parameters": "Operator-defined"}) for name in available},
                    "version": int(row["version"]),
                    "created_at": str(row["created_at"]),
                    "updated_at": str(row["updated_at"]),
                    "expires_at": row["expires_at"],
                }
            )
        return output

    def _read(self, alias: str) -> tuple[sqlite3.Row, dict[str, Any]]:
        alias = self._validate_alias(alias)
        row = self._connection.execute("SELECT * FROM secrets WHERE alias = ?", (alias,)).fetchone()
        if row is None:
            raise VaultError("credential alias not found")
        payload = self._decrypt(alias, int(row["version"]), bytes(row["nonce"]), bytes(row["ciphertext"]))
        return row, payload

    def local_read(self, alias: str) -> dict[str, Any]:
        """Read one secret for a local operator CLI; never exposed as MCP."""

        row, payload = self._read(alias)
        return {
            "alias": str(row["alias"]),
            "kind": str(row["kind"]),
            "username": payload.get("username"),
            "value": payload["value"],
            "connectors": json.loads(str(row["connectors"])),
            "version": int(row["version"]),
            "expires_at": row["expires_at"],
        }

    async def use(
        self,
        *,
        principals: tuple[str, ...],
        alias: str,
        connector: str = "",
        parameters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            principal = self._authorize(principals, alias)
        except VaultAuthorizationError:
            self._audit(principals[0] if principals else "anonymous", "use", alias, "access_denied")
            raise
        row, payload = self._read(alias)
        connector = connector.strip()
        allowed_connectors = tuple(json.loads(str(row["connectors"])))
        if not connector and len(allowed_connectors) == 1:
            connector = allowed_connectors[0]
        configured = self.connectors.get(connector)
        if configured is None or connector not in allowed_connectors:
            self._audit(principal, "use", alias, "connector_denied")
            raise VaultAuthorizationError("credential connector denied")
        expires_at = row["expires_at"]
        if expires_at:
            try:
                expired = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00")) <= datetime.now(UTC)
            except (ValueError, TypeError) as exc:
                self._audit(principal, "use", alias, "invalid_expiry")
                raise VaultError("credential expiry is invalid") from exc
            if expired:
                self._audit(principal, "use", alias, "expired")
                raise VaultError("credential has expired")

        request = {
            "alias": str(row["alias"]),
            "kind": str(row["kind"]),
            "username": payload.get("username"),
            "value": payload["value"],
            "parameters": parameters or {},
        }
        encoded = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > _MAX_CONNECTOR_INPUT:
            self._audit(principal, "use", alias, "input_too_large")
            raise VaultError("connector input is too large")
        process = None
        tasks = []
        try:
            process = await asyncio.create_subprocess_exec(
                *configured,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"},
                start_new_session=True,
            )

            async def write_input():
                try:
                    process.stdin.write(encoded)
                    await process.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    process.stdin.close()

            async def read_output():
                chunks = []
                length = 0
                while chunk := await process.stdout.read(4096):
                    length += len(chunk)
                    if length > _MAX_CONNECTOR_OUTPUT:
                        raise VaultError("credential connector output is too large")
                    chunks.append(chunk)
                return b"".join(chunks)

            tasks = [asyncio.create_task(coro) for coro in (write_input(), read_output(), process.wait())]
            _, stdout, _ = await asyncio.wait_for(asyncio.gather(*tasks), timeout=self.connector_timeout)
        except TimeoutError as exc:
            self._audit(principal, "use", alias, "timeout")
            raise VaultError("credential connector timed out") from exc
        except VaultError:
            self._audit(principal, "use", alias, "output_too_large")
            raise
        except (OSError, ValueError) as exc:
            self._audit(principal, "use", alias, "start_failed")
            raise VaultError("credential connector could not start") from exc
        finally:
            if process is not None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if process is not None:
                # Drain/discard after killing, otherwise a full pipe can prevent
                # asyncio's process.wait() from completing on an output-limit error.
                while await process.stdout.read(4096):
                    pass
                await process.wait()
        if process.returncode != 0:
            self._audit(principal, "use", alias, "failed")
            raise VaultError("credential connector failed")
        result = stdout.decode("utf-8", errors="replace")
        secrets_to_redact = {payload["value"]}
        if payload.get("username"):
            secrets_to_redact.add(payload["username"])
        # Structured credentials must redact each password/token/API-key field too.
        try:
            structured = json.loads(payload["value"])
        except (ValueError, TypeError):
            structured = None
        if isinstance(structured, dict):
            for name in ("password", "private_key", "passphrase", "token", "secret",
                         "application_key", "application_secret", "consumer_key"):
                if isinstance(structured.get(name), str) and structured[name]:
                    secrets_to_redact.add(structured[name])
        else:
            secrets_to_redact.update(line.strip() for line in payload["value"].splitlines() if len(line.strip()) >= 6)
        variants = set(secrets_to_redact)
        for secret in secrets_to_redact:
            variants.add(json.dumps(secret, ensure_ascii=True)[1:-1])
            variants.add(json.dumps(secret, ensure_ascii=False)[1:-1])
        for secret in sorted(variants, key=len, reverse=True):
            result = result.replace(secret, "[REDACTED]")
        self._audit(principal, "use", alias, "ok")
        return {
            "used": True,
            "alias": str(row["alias"]),
            "connector": connector,
            "result": result,
        }


def vault_key_fingerprint(path: Path) -> str:
    """Return a non-secret diagnostic fingerprint for a local key file."""

    import hashlib

    raw = path.read_bytes()
    return hashlib.sha256(raw).hexdigest()[:12]
